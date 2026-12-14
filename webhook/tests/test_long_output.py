"""Long replies to Telegram: splitting, labels, limits, rate limits, cut notes. No network calls."""
import io
import json
import os
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "runtime")]
os.environ.update({"AWS_DEFAULT_REGION": "ap-southeast-1", "AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x",
                   "SSM_PREFIX": "/test", "TABLE_NAME": "t", "TELEGRAM_CHAT_ID": "42"})

import lambda_function  # noqa: E402
import tgapi  # noqa: E402
import worker  # noqa: E402

LIMIT = 4096  # Telegram, in UTF-16 code units

CASES = {
    "prose": "word " * 3000,
    "one long line": "x" * 10000,
    "emoji": "😀" * 6000,
    "mixed emoji and text": ("hello 👋🏽 world " * 800),
    "code with newlines": "\n".join(f"    line {i} = compute(value_{i})" for i in range(600)),
    "trailing whitespace": "x" * 3000 + " " * 2000,
    "leading whitespace": " " * 4000 + "hello " * 200,
    "short": "hi",
}


def norm(s):
    return "".join(s.split())


class SendCapture:
    """Stands in for tgapi.tg and records what would be sent."""

    def __init__(self):
        self.texts = []

    def __call__(self, method, payload):
        assert method == "sendMessage"
        self.texts.append(payload["text"])
        return {"message_id": len(self.texts)}


class SplitTests(unittest.TestCase):
    def test_every_part_fits_and_is_not_empty(self):
        for name, text in CASES.items():
            with self.subTest(name):
                parts = tgapi.split_text(text)
                self.assertTrue(all(p.strip() for p in parts))
                self.assertTrue(all(tgapi.utf16_len(p) <= tgapi.CHUNK for p in parts))

    def test_nothing_is_lost_except_whitespace_at_cuts(self):
        for name, text in CASES.items():
            with self.subTest(name):
                self.assertEqual(norm("".join(tgapi.split_text(text))), norm(text))

    def test_words_are_not_cut_when_there_is_a_space(self):
        parts = tgapi.split_text("word " * 3000)
        self.assertTrue(all(p.strip().endswith("word") and p.startswith("word") for p in parts))

    def test_whitespace_only_becomes_a_placeholder(self):
        self.assertEqual(tgapi.split_text("   \n  "), ["(empty)"])

    def test_utf16_length(self):
        self.assertEqual(tgapi.utf16_len("a😀"), 3)


class SendTests(unittest.TestCase):
    def send(self, text):
        cap = SendCapture()
        with mock.patch.object(tgapi, "tg", cap):
            ids = tgapi.send("42", text)
        return cap.texts, ids

    def test_labelled_parts_fit_telegrams_limit(self):
        for name, text in CASES.items():
            with self.subTest(name):
                texts, ids = self.send(text)
                self.assertEqual(ids, list(range(1, len(texts) + 1)))
                self.assertTrue(all(tgapi.utf16_len(t) <= LIMIT for t in texts), [tgapi.utf16_len(t) for t in texts])
                if len(texts) > 1:
                    self.assertTrue(all(t.startswith(f"[{n}/{len(texts)}]\n") for n, t in enumerate(texts, 1)))
                else:
                    self.assertFalse(texts[0].startswith("[1/1]"))

    def test_too_long_is_cut_at_max_parts_with_a_note(self):
        texts, _ = self.send("word " * 20000)  # 100k characters
        self.assertEqual(len(texts), tgapi.MAX_PARTS)
        self.assertTrue(texts[-1].endswith("(output cut: too long)"))


def http_error(code, body):
    return urllib.error.HTTPError("u", code, "err", {}, io.BytesIO(json.dumps(body).encode()))


class RetryTests(unittest.TestCase):
    def setUp(self):
        for target, value in ((tgapi.store, "param"), (tgapi.time, "sleep")):
            p = mock.patch.object(target, value, return_value="token")
            setattr(self, value, p.start())
            self.addCleanup(p.stop)

    def test_429_waits_retry_after_then_succeeds(self):
        ok = mock.Mock(read=lambda: b'{"ok": true, "result": {"message_id": 5}}')
        with mock.patch.object(tgapi.urllib.request, "urlopen",
                               side_effect=[http_error(429, {"parameters": {"retry_after": 3}}), ok]):
            self.assertEqual(tgapi.tg("sendMessage", {}), {"message_id": 5})
        self.sleep.assert_called_once_with(3)

    def test_429_wait_is_capped_and_retries_are_limited(self):
        errors = [http_error(429, {"parameters": {"retry_after": 999}}) for _ in range(tgapi.MAX_RETRIES + 1)]
        with mock.patch.object(tgapi.urllib.request, "urlopen", side_effect=errors):
            with self.assertRaises(urllib.error.HTTPError):
                tgapi.tg("sendMessage", {})
        self.assertEqual(self.sleep.call_count, tgapi.MAX_RETRIES)
        self.sleep.assert_called_with(tgapi.MAX_RETRY_WAIT_S)

    def test_other_errors_are_not_retried(self):
        with mock.patch.object(tgapi.urllib.request, "urlopen", side_effect=[http_error(400, {})]):
            with self.assertRaises(urllib.error.HTTPError):
                tgapi.tg("sendMessage", {})
        self.sleep.assert_not_called()


class CutNoteTests(unittest.TestCase):
    def test_chat_reply_says_when_the_model_hit_its_limit(self):
        r = {"output": {"message": {"content": [{"text": "partial"}]}}, "stopReason": "max_tokens"}
        with mock.patch.object(lambda_function.store, "param", return_value="m"), \
                mock.patch.object(lambda_function.store, "add_usage"), \
                mock.patch.object(lambda_function.bedrock, "converse", return_value=r):
            self.assertIn("reply cut", lambda_function.chat_reply("42", "hi"))
        r["stopReason"] = "end_turn"
        with mock.patch.object(lambda_function.store, "param", return_value="m"), \
                mock.patch.object(lambda_function.store, "add_usage"), \
                mock.patch.object(lambda_function.bedrock, "converse", return_value=r):
            self.assertEqual(lambda_function.chat_reply("42", "hi"), "partial")

    def test_code_reply_keeps_up_to_8000_characters_and_marks_a_cut(self):
        text = worker.format_reply({"reply": "y" * 7000, "files": []}, "d")
        self.assertEqual(text, "y" * 7000)
        text = worker.format_reply({"reply": "y" * 9000, "files": []}, "d")
        self.assertTrue(text.endswith("\n(reply cut)"))
        text = worker.format_reply({"reply": "short", "replyCut": True, "files": []}, "d")
        self.assertTrue(text.endswith("(reply cut)"))


if __name__ == "__main__":
    unittest.main()
