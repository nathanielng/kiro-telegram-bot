"""/code worker. The webhook starts it asynchronously; it runs one Kiro job on AgentCore and replies.

Event: {"chat": "<telegram chat id>", "job": "<16 hex>", "session": "<>=33 chars>", "prompt": "..."}
Flow: invoke the AgentCore runtime (server-sent events), wait for the result, then send the reply and
CloudFront links to the files Kiro published. The reply message ids are stored so that replying to one
of them continues the same AgentCore session.
"""
import json
import os
import time

import boto3
from botocore.config import Config

import store
import tgapi

RUNTIME_ARN = os.environ.get("RUNTIME_ARN", "")
BASE_URL = os.environ.get("APPS_BASE_URL", "").rstrip("/")  # https://<bookmarks API>/kiro
DEADLINE_S = int(os.environ.get("JOB_DEADLINE_S", "840"))  # Lambda timeout is 900
MAX_REPLY = 8000  # about two Telegram messages; tgapi.send splits
_agentcore = None


def agentcore():
    global _agentcore
    if _agentcore is None:
        _agentcore = boto3.client("bedrock-agentcore", config=Config(
            read_timeout=60, connect_timeout=10, retries={"max_attempts": 0}))
    return _agentcore


class JobError(Exception):
    pass


def run_job(session, job, prompt, client=None):
    """Invoke the runtime and return the final result event as a dict. Raises JobError."""
    deadline = time.monotonic() + DEADLINE_S
    body = None
    try:
        r = (client or agentcore()).invoke_agent_runtime(
            agentRuntimeArn=RUNTIME_ARN, runtimeSessionId=session, qualifier="DEFAULT",
            payload=json.dumps({"jobId": job, "prompt": prompt, "stream": True}).encode(),
            contentType="application/json", accept="text/event-stream")
        stream = r["response"]
        if "text/event-stream" not in (r.get("contentType") or ""):
            body = json.loads(stream.read())  # the wrapper answered with a plain JSON error
        else:
            for raw in stream.iter_lines():
                if time.monotonic() > deadline:
                    stream.close()
                    raise JobError(f"no result within {DEADLINE_S}s")
                line = raw.decode() if isinstance(raw, bytes) else raw
                if not line.startswith("data: "):
                    continue
                ev = json.loads(line[6:])
                if ev.get("type") in ("result", "error"):
                    body = ev
                    break
    except JobError:
        raise
    except Exception as e:
        raise JobError(f"{type(e).__name__}: {str(e)[:300]}") from e
    if body is None:
        raise JobError("the stream ended without a result")
    if body.get("type") == "error" or "error" in body and not body.get("ok"):
        raise JobError(f"{body.get('error')}: {(body.get('message') or '')[:300]}")
    if not body.get("ok"):
        raise JobError(f"Kiro failed (exit {body.get('exitCode')}): {(body.get('errorTail') or '')[-300:]}")
    return body


def format_reply(result, base_url):
    """Telegram text: Kiro's final message, then one link per published file (bookmarks sign-in needed)."""
    text = (result.get("reply") or "").strip() or "Done."
    if len(text) > MAX_REPLY or result.get("replyCut"):
        text = text[:MAX_REPLY].rstrip() + "\n(reply cut)"
    out = [text]
    files = result.get("files") or []
    if files:
        out.append("Files (sign in to your bookmarks app to open them):")
        for f in files:
            out.append(f"{base_url}/{f['key']}" if base_url else f["path"])
    for s in result.get("skipped") or []:
        out.append(f"Not published: {s['path']} ({s['why']})")
    return "\n".join(out)


def handler(event, context):
    chat, job, session, prompt = event["chat"], event["job"], event["session"], event["prompt"]
    try:
        result = tgapi.while_typing(chat, run_job, session, job, prompt)
        try:
            store.add_usage(chat, "kiro-cli", seconds=float(result.get("seconds") or 0))
        except Exception as e:  # metering must never stop the reply
            print(f"usage not recorded: {type(e).__name__}: {e}")
        ids = tgapi.send(chat, format_reply(result, BASE_URL))
    except JobError as e:
        print(f"job {job} failed: {e}")
        ids = tgapi.send(chat, f"/code failed: {str(e)[:500]}")
    except Exception as e:
        print(f"job {job} error: {type(e).__name__}: {e}")
        ids = tgapi.send(chat, f"/code error: {type(e).__name__}")
    store.put_code_messages(chat, ids, session)
    return {"job": job}
