"""Kiro wrapper for AgentCore Runtime, used by the Telegram /code command.

HTTP contract: GET /ping and POST /invocations on :8080. One AgentCore session is one microVM, so this
process serves one workspace. Kiro runs headless with the `code` agent (file read/write and web search;
shell denied). After each run, files that were created or changed in the workspace are copied to the
results bucket under <jobId>/ and listed in the reply. The bucket is private; src/apps.py serves it
to the signed-in bookmarks user.

The 0.0.0.0 bind is required by the AgentCore Runtime contract. The container publishes no port; the
only way in is InvokeAgentRuntime, which needs SigV4 (IAM) auth.
"""
from __future__ import annotations

import json
import mimetypes
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import boto3

APP_DIR = Path(os.environ.get("APP_DIR", "/app"))
WORK = Path(os.environ.get("WORKSPACE", "/home/agent/work"))
KEY_PARAM = os.environ.get("KIRO_API_KEY_PARAM", "")
REGION = os.environ.get("APP_REGION") or os.environ.get("AWS_REGION", "ap-southeast-1")
RESULTS_BUCKET = os.environ.get("RESULTS_BUCKET", "")
KIRO_TIMEOUT_S = int(os.environ.get("KIRO_TIMEOUT_S", "600"))
AGENT = "code"
MAX_PROMPT_CHARS = 4000
MAX_REPLY_CHARS = 8000
MAX_FILES, MAX_FILE_BYTES, MAX_TOTAL_BYTES = 30, 4_000_000, 20_000_000  # apps.py serves at most 4.5 MB
JOB_RE = re.compile(r"^[0-9a-f]{16}$")

# Types the browser may render. Anything else is served as a download.
INLINE_TYPES = {
    "text/html", "text/css", "text/plain", "text/markdown", "text/csv", "application/json",
    "application/javascript", "text/javascript", "image/png", "image/jpeg", "image/gif",
    "image/webp", "image/svg+xml", "application/pdf",
}

_lock = threading.Lock()
_busy = threading.Event()
_key_cache: dict = {}


def kiro_key() -> str:
    """Read the Kiro API key (SSM SecureString) once per microVM; memory only, never on disk."""
    if "v" not in _key_cache:
        if not KEY_PARAM:
            raise RuntimeError("KIRO_API_KEY_PARAM is not set")
        r = boto3.client("ssm", region_name=REGION).get_parameter(Name=KEY_PARAM, WithDecryption=True)
        _key_cache["v"] = r["Parameter"]["Value"].strip()
    return _key_cache["v"]


def prepare_workspace() -> None:
    agent_file = WORK / ".kiro" / "agents" / f"{AGENT}.json"
    if agent_file.exists():
        return
    (WORK / ".kiro" / "agents").mkdir(parents=True, exist_ok=True)
    (WORK / ".kiro" / "steering").mkdir(parents=True, exist_ok=True)
    shutil.copy(APP_DIR / "agent" / f"{AGENT}.json", WORK / ".kiro" / "agents")
    shutil.copy(APP_DIR / "steering" / f"{AGENT}.md", WORK / ".kiro" / "steering")


# ---------------------------------------------------------------- publishing

def snapshot(root: Path) -> dict[str, tuple[int, int]]:
    """{relative path: (mtime_ns, size)} for regular files outside hidden directories. Symlinks are ignored."""
    out: dict[str, tuple[int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in filenames:
            p = Path(dirpath) / name
            if name.startswith(".") or p.is_symlink() or not p.is_file():
                continue
            st = p.stat()
            out[str(p.relative_to(root))] = (st.st_mtime_ns, st.st_size)
    return out


def safe_key_part(rel: str) -> str:
    """Make a workspace-relative path safe as an S3 key and URL path."""
    parts = [re.sub(r"[^A-Za-z0-9._-]", "_", part) for part in Path(rel).parts]
    return "/".join(p.lstrip(".") or "_" for p in parts)


def content_type(path: str) -> tuple[str, bool]:
    """(content type, inline?). Unknown or risky types are downloads."""
    ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
    return ctype, ctype in INLINE_TYPES


def publish(job_id: str, before: dict, after: dict, s3=None) -> dict:
    """Copy new or changed files to s3://RESULTS_BUCKET/<job_id>/<path>. Returns {files, skipped}."""
    changed = sorted(rel for rel, meta in after.items() if before.get(rel) != meta)
    files, skipped, total = [], [], 0
    if not RESULTS_BUCKET:
        return {"files": [], "skipped": [{"path": r, "why": "no results bucket configured"} for r in changed]}
    s3 = s3 or boto3.client("s3", region_name=REGION)
    for rel in changed:
        size = after[rel][1]
        if len(files) >= MAX_FILES:
            skipped.append({"path": rel, "why": f"more than {MAX_FILES} files"})
        elif size > MAX_FILE_BYTES:
            skipped.append({"path": rel, "why": "file over 4 MB"})
        elif total + size > MAX_TOTAL_BYTES:
            skipped.append({"path": rel, "why": "total size over 20 MB"})
        else:
            key = f"{job_id}/{safe_key_part(rel)}"
            ctype, inline = content_type(rel)
            extra = {} if inline else {"ContentDisposition": "attachment"}
            with open(WORK / rel, "rb") as fh:
                s3.put_object(Bucket=RESULTS_BUCKET, Key=key, Body=fh.read(), ContentType=ctype, **extra)
            files.append({"path": rel, "key": key, "bytes": size})
            total += size
    return {"files": files, "skipped": skipped}


# ---------------------------------------------------------------- Kiro

STAGES = {"Write File": "Writing files…", "Replace in File": "Editing files…", "Edit File": "Editing files…",
          "Read File": "Reading files…"}


def run_kiro(job_id: str, prompt: str, on_event=None) -> dict:
    """Run Kiro headless. on_event(dict) receives progress and heartbeat events while it runs."""
    emit = on_event or (lambda ev: None)
    prepare_workspace()
    resume = (WORK / ".started").exists()
    cmd = ["kiro-cli", "chat", "--no-interactive", "--agent", AGENT,
           "--trust-tools=read,write,web_search", "--trust-workspace", "--output-format", "stream-json"]
    if resume:
        cmd.append("--resume")
    cmd.append(prompt)  # list argv, no shell: the prompt is never interpreted by a shell
    key = kiro_key()
    env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/home/agent"),
           "KIRO_API_KEY": key, "LANG": "C.UTF-8"}
    before = snapshot(WORK)
    start = time.monotonic()
    final, status, tools, last_stage = "", None, [], None
    segments = [""]   # assistant text split at tool calls; the last non-empty segment is the final message
    with tempfile.TemporaryFile(mode="w+") as err:
        proc = subprocess.Popen(cmd, cwd=WORK, env=env, stdout=subprocess.PIPE, stderr=err, text=True)
        lines: queue.Queue = queue.Queue()
        threading.Thread(target=lambda: ([lines.put(l) for l in proc.stdout], lines.put(None)), daemon=True).start()
        while True:
            if time.monotonic() - start > KIRO_TIMEOUT_S:
                proc.kill()
                raise subprocess.TimeoutExpired(cmd[0], KIRO_TIMEOUT_S)
            try:
                line = lines.get(timeout=10)
            except queue.Empty:
                emit({"type": "heartbeat", "seconds": round(time.monotonic() - start)})
                continue
            if line is None:
                break
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "runFinished":
                final, status = ev["data"].get("finalText", ""), ev["data"].get("status")
            elif ev.get("type") == "sessionUpdate":
                u = ev.get("data", {}).get("update", {})
                kind = u.get("sessionUpdate")
                stage = None
                if kind == "agent_message_chunk":
                    c = u.get("content")
                    segments[-1] += (c.get("text") or "") if isinstance(c, dict) else ""
                if kind == "tool_call":
                    tools.append(u.get("title"))
                    segments.append("")
                    stage = STAGES.get(u.get("title"), "Working…")
                elif kind == "agent_thought_chunk" and last_stage is None:
                    stage = "Thinking…"
                if stage and stage != last_stage:
                    last_stage = stage
                    emit({"type": "progress", "stage": stage})
        proc.wait()
        err.seek(0)
        err_tail = err.read()[-1500:]
    (WORK / ".started").touch()
    ok = proc.returncode == 0 and status == "success"
    published = publish(job_id, before, snapshot(WORK)) if ok else {"files": [], "skipped": []}
    last = next((x.strip() for x in reversed(segments) if x.strip()), "")
    reply = (last or final).strip()
    return {
        "ok": ok,
        "exitCode": proc.returncode,
        "resumed": resume,
        "seconds": round(time.monotonic() - start, 1),
        "reply": reply[:MAX_REPLY_CHARS],
        "replyCut": len(reply) > MAX_REPLY_CHARS,
        "files": published["files"],
        "skipped": published["skipped"],
        "toolEvents": tools[-50:],
        "errorTail": "" if ok else (f"status={status} " + err_tail).replace(key, "<redacted>"),
    }


def validate_request(body) -> tuple[str, str] | str:
    """Return (job_id, prompt) or an error message."""
    if not isinstance(body, dict):
        return "body must be a JSON object"
    job, prompt = body.get("jobId"), body.get("prompt")
    if not isinstance(job, str) or not JOB_RE.match(job):
        return "jobId must be 16 lowercase hex characters"
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT_CHARS:
        return f"prompt must be a non-empty string of at most {MAX_PROMPT_CHARS} characters"
    return job, prompt.strip()


class Handler(BaseHTTPRequestHandler):
    def _json(self, code: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/ping":
            self._json(200, {"status": "HealthyBusy" if _busy.is_set() else "Healthy",
                             "time_of_last_update": int(time.time())})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/invocations":
            return self._json(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 512_000:
                return self._json(413, {"error": "request too large"})
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            return self._json(400, {"error": "invalid JSON"})
        if isinstance(body, dict) and body.get("action") == "warm":
            prepare_workspace()
            return self._json(200, {"ok": True, "warm": True})
        parsed = validate_request(body)
        if isinstance(parsed, str):
            return self._json(400, {"error": parsed})
        job_id, prompt = parsed
        if not _lock.acquire(blocking=False):
            return self._json(409, {"error": "a request is already running in this session"})
        _busy.set()
        try:
            if body.get("stream"):
                self._stream(job_id, prompt)
            else:
                self._json(200, run_kiro(job_id, prompt))
        except subprocess.TimeoutExpired:
            self._json(504, {"error": f"Kiro did not finish within {KIRO_TIMEOUT_S}s"})
        except Exception as e:  # report, never leak the key
            msg = str(e).replace(_key_cache.get("v", "\0"), "<redacted>")
            self._json(500, {"error": type(e).__name__, "message": msg[:500]})
        finally:
            _busy.clear()
            _lock.release()

    def _stream(self, job_id: str, prompt: str) -> None:
        """Server-sent events: progress/heartbeat while Kiro runs, then one result (or error) event."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        def send(ev: dict) -> None:
            self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
            self.wfile.flush()

        try:
            send({"type": "result", **run_kiro(job_id, prompt, send)})
        except subprocess.TimeoutExpired:
            send({"type": "error", "error": f"Kiro did not finish within {KIRO_TIMEOUT_S}s"})
        except Exception as e:
            msg = str(e).replace(_key_cache.get("v", "\0"), "<redacted>")
            send({"type": "error", "error": type(e).__name__, "message": msg[:500]})

    def log_message(self, fmt, *args):
        print("%s %s" % (getattr(self, "command", "-"), getattr(self, "path", "-")), flush=True)


if __name__ == "__main__":
    WORK.mkdir(parents=True, exist_ok=True)
    print("kiro wrapper listening on :8080", flush=True)
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
