"""Telegram webhook -> DynamoDB commands or Bedrock chat. Also serves the web UI."""
import hmac
import json
import os
import uuid

import boto3

import store
import web
from tgapi import send, while_typing

CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
bedrock = boto3.client("bedrock-runtime", region_name=os.environ.get("BEDROCK_REGION") or None)
WORKER = os.environ.get("WORKER_FUNCTION", "")
RUNTIME_ARN = os.environ.get("RUNTIME_ARN", "")
MAX_CODE_PROMPT = 4000
_lambda = boto3.client("lambda")
HELP = (
    "Commands\n"
    "/save <text or url> #tags - save an item\n"
    "/list [n] - newest items (default 10, max 30)\n"
    "/search <words> - items that contain every word\n"
    "/delete <id> - delete an item by its id\n"
    "/web - one-time link to browse your items on the web\n"
    "/code <task> - run a coding task with Kiro (reply to a result to continue it)\n"
    "/code end - reply to a result to close that session\n"
    "/help - show this message\n\n"
    "Any other text is sent to the AI model."
)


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


def code_command(chat, arg, msg):
    """Start or continue a Kiro job. The work runs in the worker Lambda, which replies when done."""
    if not WORKER:
        return "/code is not configured."
    replied = (msg.get("reply_to_message") or {}).get("message_id")
    session = store.code_session(chat, replied) if replied else None
    if arg.lower() == "end":
        if not session:
            return "Reply to a /code result to close its session."
        try:
            boto3.client("bedrock-agentcore").stop_runtime_session(
                agentRuntimeArn=RUNTIME_ARN, runtimeSessionId=session, qualifier="DEFAULT")
        except Exception as e:
            print(f"stop session failed: {type(e).__name__}: {e}")
            return "Could not close the session. It will expire on its own."
        return "Session closed."
    if not arg:
        return "Usage: /code <task>. Reply to a /code result to continue that session."
    if len(arg) > MAX_CODE_PROMPT:
        return f"Task too long ({len(arg)} characters). The limit is {MAX_CODE_PROMPT}."
    continuing = session is not None
    # AgentCore session ids must be at least 33 characters.
    session = session or uuid.uuid4().hex + uuid.uuid4().hex[:8]
    _lambda.invoke(FunctionName=WORKER, InvocationType="Event", Payload=json.dumps(
        {"chat": chat, "job": uuid.uuid4().hex[:16], "session": session, "prompt": arg}).encode())
    return ("Continuing your session. " if continuing else "Started a new session. ") + \
        "Working on it, I will message you when done."


def chat_reply(text):
    r = bedrock.converse(
        modelId=store.param("MODEL_ID"),
        messages=[{"role": "user", "content": [{"text": text}]}],
        inferenceConfig={"maxTokens": 4096})
    parts = r["output"]["message"]["content"]
    text = "".join(p.get("text", "") for p in parts) or "(empty reply)"
    if r.get("stopReason") == "max_tokens":
        text += "\n\n(reply cut: the model reached its length limit)"
    return text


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
            cmd, arg = p[0].split("@")[0].lower(), p[1].strip() if len(p) > 1 else ""
            reply = (code_command(chat, arg, msg) if cmd == "/code"
                     else command(chat, cmd, arg, event["requestContext"]["domainName"]))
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
