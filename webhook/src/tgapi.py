"""Telegram Bot API helpers shared by the webhook and the /code worker."""
import json
import threading
import time
import urllib.error
import urllib.request

import store

# Telegram allows 4096 characters per message, counted in UTF-16 code units (an emoji counts 2).
# 4000 leaves room for the "[n/N]" label.
CHUNK, MAX_PARTS = 4000, 8
MAX_RETRIES, MAX_RETRY_WAIT_S = 3, 30


def tg(method, payload):
    """Call a Bot API method. Returns the `result` field of the response.

    On HTTP 429 (rate limited) it waits the `retry_after` Telegram asks for (at most 30s) and retries.
    """
    req_body = json.dumps(payload).encode()
    for attempt in range(MAX_RETRIES + 1):
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{store.param('TELEGRAM_TOKEN')}/{method}",
            req_body, {"Content-Type": "application/json"})
        try:
            return json.loads(urllib.request.urlopen(req, timeout=10).read()).get("result")
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == MAX_RETRIES:
                raise
            try:
                wait = json.loads(e.read()).get("parameters", {}).get("retry_after", 1)
            except (ValueError, AttributeError):
                wait = 1
            wait = min(max(int(wait), 1), MAX_RETRY_WAIT_S)
            print(f"telegram 429 on {method}, retrying in {wait}s")
            time.sleep(wait)


def utf16_len(text):
    return len(text.encode("utf-16-le")) // 2


def _fit(text, limit):
    """Largest i such that text[:i] is at most `limit` UTF-16 code units."""
    units = 0
    for i, ch in enumerate(text):
        units += 2 if ord(ch) > 0xFFFF else 1
        if units > limit:
            return i
    return len(text)


def split_text(text, size=CHUNK):
    """Cut at a newline (or space) near the limit so words stay whole. Never returns an empty part."""
    parts = []
    while utf16_len(text) > size:
        n = _fit(text, size)
        cut = max(text.rfind("\n", 0, n), text.rfind(" ", 0, n))
        cut = cut if cut > n // 2 else n
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    parts = [p for p in parts + [text] if p.strip()]
    return parts or ["(empty)"]


def send(chat_id, text):
    """Send text as one or more messages. Returns the Telegram message ids, in order."""
    parts = split_text(text)
    if len(parts) > MAX_PARTS:
        parts = parts[:MAX_PARTS - 1] + ["(output cut: too long)"]
    ids = []
    for n, part in enumerate(parts, 1):
        if len(parts) > 1:
            part = f"[{n}/{len(parts)}]\n{part}"
        sent = tg("sendMessage", {"chat_id": chat_id, "text": part,
                                  "link_preview_options": {"is_disabled": True}})
        if isinstance(sent, dict) and "message_id" in sent:
            ids.append(sent["message_id"])
    return ids


def while_typing(chat_id, fn, *args):
    """Show 'typing...' in Telegram until fn returns. The indicator lasts about 5s,
    so it is renewed every 4s. It shows no message and leaves nothing to clean up."""
    stop = threading.Event()

    def loop():
        while not stop.is_set():
            try:
                tg("sendChatAction", {"chat_id": chat_id, "action": "typing"})
            except Exception as e:
                print(f"typing indicator failed: {type(e).__name__}")
            stop.wait(4)

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    try:
        return fn(*args)
    finally:
        stop.set()
        t.join(timeout=5)
