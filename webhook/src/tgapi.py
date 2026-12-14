"""Telegram Bot API helpers shared by the webhook and the /code worker."""
import json
import threading
import urllib.request

import store

CHUNK, MAX_PARTS = 4000, 8  # Telegram allows 4096 characters per message


def tg(method, payload):
    """Call a Bot API method. Returns the `result` field of the response."""
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{store.param('TELEGRAM_TOKEN')}/{method}",
        json.dumps(payload).encode(), {"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=10).read()).get("result")


def split_text(text, size=CHUNK):
    """Cut at a newline (or space) near the limit so words stay whole."""
    parts = []
    while len(text) > size:
        cut = max(text.rfind("\n", 0, size), text.rfind(" ", 0, size))
        cut = cut if cut > size // 2 else size
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    return parts + [text]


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
