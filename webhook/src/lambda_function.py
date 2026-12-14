"""Telegram webhook -> DynamoDB commands or Bedrock chat. Also serves the web UI."""
import hmac
import json
import os
import threading
import urllib.request

import boto3

import store
import web

CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
bedrock = boto3.client("bedrock-runtime", region_name=os.environ.get("BEDROCK_REGION") or None)
CHUNK, MAX_PARTS = 4000, 8  # Telegram allows 4096 characters per message
HELP = (
    "Commands\n"
    "/save <text or url> #tags - save an item\n"
    "/list [n] - newest items (default 10, max 30)\n"
    "/search <words> - items that contain every word\n"
    "/delete <id> - delete an item by its id\n"
    "/web - one-time link to browse your items on the web\n"
    "/help - show this message\n\n"
    "Any other text is sent to the AI model."
)


def tg(method, payload):
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{store.param('TELEGRAM_TOKEN')}/{method}",
        json.dumps(payload).encode(), {"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=10).read()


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
    parts = split_text(text)
    if len(parts) > MAX_PARTS:
        parts = parts[:MAX_PARTS - 1] + ["(output cut: too long)"]
    for n, part in enumerate(parts, 1):
        if len(parts) > 1:
            part = f"[{n}/{len(parts)}]\n{part}"
        tg("sendMessage", {"chat_id": chat_id, "text": part,
                           "link_preview_options": {"is_disabled": True}})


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


def line(i):
    return f"{i['id']}  {i['text'][:200]}"


def command(chat, cmd, arg, host):
    if cmd == "/save":
        return f"Saved {store.save(chat, arg)['id']}" if arg else "Usage: /save <text or url> #tags"
    if cmd == "/list":
        n = min(int(arg), 30) if arg.isdigit() else 10
        return "\n".join(map(line, store.find(chat, [], n))) or "Nothing saved yet."
    if cmd == "/search":
        words = arg.lower().split()
        if not words:
            return "Usage: /search <words>"
        return "\n".join(map(line, store.find(chat, words, 10))) or "No matches."
    if cmd == "/delete":
        if not store.ID_RE.fullmatch(arg):
            return "Usage: /delete <id>"
        return "Deleted." if store.remove(chat, arg) else "No such id."
    if cmd == "/web":
        return f"Sign-in link (works once, expires in 10 minutes):\nhttps://{host}/web?t={web.login_token()}"
    return HELP


def chat_reply(text):
    r = bedrock.converse(
        modelId=store.param("MODEL_ID"),
        messages=[{"role": "user", "content": [{"text": text}]}],
        inferenceConfig={"maxTokens": 4096})
    parts = r["output"]["message"]["content"]
    return "".join(p.get("text", "") for p in parts) or "(empty reply)"


def webhook(event):
    hdr = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    got = hdr.get("x-telegram-bot-api-secret-token", "")
    if not hmac.compare_digest(got, store.param("WEBHOOK_SECRET")):
        return {"statusCode": 403, "body": "forbidden"}
    try:
        msg = json.loads(event.get("body") or "{}").get("message") or {}
        chat, text = str(msg.get("chat", {}).get("id", "")), msg.get("text")
        # Fail closed: no configured chat ID means nobody gets a reply.
        if not text or not CHAT_ID or chat != CHAT_ID:
            return {"statusCode": 200, "body": "ignored"}
        if text.startswith("/"):
            p = text.split(None, 1)
            reply = command(chat, p[0].split("@")[0].lower(),
                            p[1].strip() if len(p) > 1 else "", event["requestContext"]["domainName"])
        else:
            reply = while_typing(chat, chat_reply, text)
        send(chat, reply)
    except Exception as e:  # always 200 so Telegram does not retry
        print(f"error: {type(e).__name__}: {e}")
        try:
            send(chat, f"Error: {type(e).__name__}")
        except Exception:
            pass
    return {"statusCode": 200, "body": "ok"}


def handler(event, context):
    if event.get("rawPath", "/").startswith("/web"):
        if not CHAT_ID:  # fail closed
            return {"statusCode": 404, "body": "not found"}
        try:
            return web.handle(event, CHAT_ID)
        except Exception as e:
            print(f"web error: {type(e).__name__}: {e}")
            return {"statusCode": 500, "body": "error"}
    return webhook(event)
