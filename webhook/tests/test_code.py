"""Offline tests for /code: runtime publishing, worker result handling, webhook routing.

No AWS, Telegram or Kiro calls are made. Run: python -m unittest discover -s webhook/tests
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "runtime")]
os.environ.update({"AWS_DEFAULT_REGION": "ap-southeast-1", "AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x",
                   "SSM_PREFIX": "/test", "TABLE_NAME": "t", "TELEGRAM_CHAT_ID": "42",
                   "WORKER_FUNCTION": "worker-fn", "RUNTIME_ARN": "arn:aws:bedrock-agentcore:r:1:runtime/x",
                   "RESULTS_BUCKET": "results-bucket"})

import lambda_function  # noqa: E402
import server  # noqa: E402
import worker  # noqa: E402


class FakeS3:
    def __init__(self):
        self.puts = []

    def put_object(self, **kw):
        self.puts.append(kw)


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        server.WORK = Path(self.tmp.name)

    def write(self, rel, data="x"):
        p = server.WORK / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(data)

    def test_only_new_or_changed_files_are_published(self):
        self.write("old.txt", "old")
        before = server.snapshot(server.WORK)
        self.write("new.md", "new")
        self.write("old.txt", "old, edited")
        s3 = FakeS3()
        out = server.publish("a" * 16, before, server.snapshot(server.WORK), s3)
        self.assertEqual(sorted(f["path"] for f in out["files"]), ["new.md", "old.txt"])
        self.assertEqual({p["Key"] for p in s3.puts}, {"a" * 16 + "/new.md", "a" * 16 + "/old.txt"})

    def test_hidden_files_and_dirs_are_ignored(self):
        self.write(".kiro/agents/code.json")
        self.write(".started")
        self.write("src/.secret")
        self.assertEqual(server.snapshot(server.WORK), {})

    def test_symlinks_are_ignored(self):
        self.write("real.txt")
        (server.WORK / "link.txt").symlink_to("/etc/hosts")
        self.assertEqual(list(server.snapshot(server.WORK)), ["real.txt"])

    def test_key_is_sanitised(self):
        self.assertEqual(server.safe_key_part("my app/in dex.html"), "my_app/in_dex.html")
        self.assertEqual(server.safe_key_part("a/../b"), "a/_/b")
        self.assertEqual(server.safe_key_part("é.txt"), "_.txt")

    def test_html_is_inline_and_unknown_types_download(self):
        self.write("page.html")
        self.write("tool.exe")
        s3 = FakeS3()
        server.publish("b" * 16, {}, server.snapshot(server.WORK), s3)
        by_key = {p["Key"].split("/")[1]: p for p in s3.puts}
        self.assertEqual(by_key["page.html"]["ContentType"], "text/html")
        self.assertNotIn("ContentDisposition", by_key["page.html"])
        self.assertEqual(by_key["tool.exe"]["ContentDisposition"], "attachment")

    def test_limits_skip_files_with_a_reason(self):
        self.write("big.bin", "x" * (server.MAX_FILE_BYTES + 1))
        for i in range(server.MAX_FILES + 2):
            self.write(f"f{i:02d}.txt")
        s3 = FakeS3()
        out = server.publish("c" * 16, {}, server.snapshot(server.WORK), s3)
        self.assertEqual(len(out["files"]), server.MAX_FILES)
        reasons = {s["path"]: s["why"] for s in out["skipped"]}
        self.assertEqual(reasons["big.bin"], "file over 4 MB")
        self.assertEqual(len(out["skipped"]), 3)

    def test_no_bucket_publishes_nothing(self):
        self.write("a.txt")
        with mock.patch.object(server, "RESULTS_BUCKET", ""):
            out = server.publish("d" * 16, {}, server.snapshot(server.WORK), FakeS3())
        self.assertEqual(out["files"], [])
        self.assertEqual(len(out["skipped"]), 1)

    def test_request_validation(self):
        self.assertEqual(server.validate_request({"jobId": "a" * 16, "prompt": " hi "}), ("a" * 16, "hi"))
        for bad in ({}, {"jobId": "../x", "prompt": "hi"}, {"jobId": "a" * 16, "prompt": ""},
                    {"jobId": "a" * 16, "prompt": "x" * 4001}, [], {"jobId": "A" * 16, "prompt": "hi"}):
            self.assertIsInstance(server.validate_request(bad), str, bad)


class FakeStream:
    def __init__(self, lines):
        self.lines = lines

    def iter_lines(self):
        return iter(self.lines)

    def read(self):
        return b"".join(self.lines)

    def close(self):
        pass


class FakeAgentCore:
    def __init__(self, lines, content_type="text/event-stream"):
        self.resp = {"response": FakeStream(lines), "contentType": content_type}
        self.calls = []

    def invoke_agent_runtime(self, **kw):
        self.calls.append(kw)
        return self.resp


def sse(*events):
    return [f"data: {json.dumps(e)}".encode() for e in events]


class WorkerTests(unittest.TestCase):
    def test_result_event_is_returned_and_request_is_well_formed(self):
        ac = FakeAgentCore(sse({"type": "progress", "stage": "Working…"},
                               {"type": "result", "ok": True, "reply": "done", "files": []}))
        res = worker.run_job("s" * 40, "e" * 16, "make it", ac)
        self.assertEqual(res["reply"], "done")
        call = ac.calls[0]
        self.assertEqual(call["runtimeSessionId"], "s" * 40)
        self.assertEqual(json.loads(call["payload"]), {"jobId": "e" * 16, "prompt": "make it", "stream": True})

    def test_error_event_raises(self):
        ac = FakeAgentCore(sse({"type": "error", "error": "TimeoutExpired", "message": "slow"}))
        with self.assertRaisesRegex(worker.JobError, "TimeoutExpired"):
            worker.run_job("s" * 40, "e" * 16, "x", ac)

    def test_failed_kiro_run_raises(self):
        ac = FakeAgentCore(sse({"type": "result", "ok": False, "exitCode": 1, "errorTail": "boom"}))
        with self.assertRaisesRegex(worker.JobError, "boom"):
            worker.run_job("s" * 40, "e" * 16, "x", ac)

    def test_plain_json_error_from_wrapper_raises(self):
        ac = FakeAgentCore([b'{"error": "a request is already running in this session"}'], "application/json")
        with self.assertRaisesRegex(worker.JobError, "already running"):
            worker.run_job("s" * 40, "e" * 16, "x", ac)

    def test_stream_without_result_raises(self):
        ac = FakeAgentCore(sse({"type": "progress", "stage": "Working…"}))
        with self.assertRaisesRegex(worker.JobError, "without a result"):
            worker.run_job("s" * 40, "e" * 16, "x", ac)

    def test_reply_lists_links_and_skipped_files(self):
        text = worker.format_reply(
            {"reply": "Built it.", "files": [{"path": "a b.html", "key": "j/a_b.html"}],
             "skipped": [{"path": "huge.bin", "why": "file over 4 MB"}]}, "https://api.example/kiro")
        self.assertEqual(text, "Built it.\nFiles (sign in to your bookmarks app to open them):\n"
                               "https://api.example/kiro/j/a_b.html\nNot published: huge.bin (file over 4 MB)")

    def test_long_reply_is_cut(self):
        text = worker.format_reply({"reply": "x" * 5000, "files": []}, "d")
        self.assertLessEqual(len(text), worker.MAX_REPLY + 1)


class CodeCommandTests(unittest.TestCase):
    def setUp(self):
        self.lam = mock.Mock()
        p = mock.patch.object(lambda_function, "_lambda", self.lam)
        p.start()
        self.addCleanup(p.stop)

    def test_new_session_starts_worker_asynchronously(self):
        with mock.patch.object(lambda_function.store, "code_session") as cs:
            reply = lambda_function.code_command("42", "build a todo app", {})
        cs.assert_not_called()
        kw = self.lam.invoke.call_args.kwargs
        self.assertEqual((kw["FunctionName"], kw["InvocationType"]), ("worker-fn", "Event"))
        payload = json.loads(kw["Payload"])
        self.assertEqual((payload["chat"], payload["prompt"]), ("42", "build a todo app"))
        self.assertGreaterEqual(len(payload["session"]), 33)
        self.assertRegex(payload["job"], r"^[0-9a-f]{16}$")
        self.assertIn("new session", reply)

    def test_reply_to_a_result_continues_its_session(self):
        with mock.patch.object(lambda_function.store, "code_session", return_value="S" * 40) as cs:
            reply = lambda_function.code_command("42", "now add dark mode", {"reply_to_message": {"message_id": 7}})
        cs.assert_called_once_with("42", 7)
        self.assertEqual(json.loads(self.lam.invoke.call_args.kwargs["Payload"])["session"], "S" * 40)
        self.assertIn("Continuing", reply)

    def test_reply_to_an_unknown_message_starts_a_new_session(self):
        with mock.patch.object(lambda_function.store, "code_session", return_value=None):
            reply = lambda_function.code_command("42", "hi", {"reply_to_message": {"message_id": 7}})
        self.assertIn("new session", reply)

    def test_empty_and_oversized_tasks_are_rejected_without_starting_a_job(self):
        self.assertIn("Usage", lambda_function.code_command("42", "", {}))
        self.assertIn("too long", lambda_function.code_command("42", "x" * 4001, {}))
        self.lam.invoke.assert_not_called()

    def test_end_needs_a_reply_and_stops_the_session(self):
        with mock.patch.object(lambda_function.store, "code_session", return_value=None):
            self.assertIn("Reply to", lambda_function.code_command("42", "end", {}))
        client = mock.Mock()
        with mock.patch.object(lambda_function.store, "code_session", return_value="S" * 40), \
                mock.patch.object(lambda_function.boto3, "client", return_value=client):
            reply = lambda_function.code_command("42", "end", {"reply_to_message": {"message_id": 7}})
        self.assertEqual(reply, "Session closed.")
        self.assertEqual(client.stop_runtime_session.call_args.kwargs["runtimeSessionId"], "S" * 40)
        self.lam.invoke.assert_not_called()

    def test_webhook_only_accepts_the_configured_chat(self):
        def event(chat):
            body = {"message": {"chat": {"id": int(chat)}, "text": "/code hi"}}
            return {"headers": {"x-telegram-bot-api-secret-token": "s"}, "body": json.dumps(body),
                    "requestContext": {"domainName": "h"}}
        with mock.patch.object(lambda_function.store, "param", return_value="s"), \
                mock.patch.object(lambda_function.store, "code_session", return_value=None), \
                mock.patch.object(lambda_function, "send") as send:
            lambda_function.webhook(event("999"))
            self.lam.invoke.assert_not_called()
            send.assert_not_called()
            lambda_function.webhook(event("42"))
            self.lam.invoke.assert_called_once()
            send.assert_called_once()


if __name__ == "__main__":
    unittest.main()
