"""Telegram webhook -> DynamoDB commands or Bedrock chat. Also serves the web UI."""
import hmac
import json
import os
import time
import uuid

import boto3

import models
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
    f"/model [{'|'.join(models.MODELS)}] - show or change the chat model "
    f"({' and '.join(a for a, m in models.MODELS.items() if m.get('marketplace'))}: AWS Marketplace charges)\n"
    "/usage - tokens and cost per model, this month and last\n"
    "/help - show this message\n\n"
    "Any other text is sent to the AI model."
)


def line(i):
    return f"{i['id']}  {i['text'][:200]}"


def model_command(arg):
    current = store.param("MODEL_ID", max_age=60)
    if not arg:
        lines = [f"Current model: {current}", "", "Change it with /model <name>:"]
        for alias, m in models.MODELS.items():
            mark = " (current)" if m["id"] == current else ""
            extra = " [AWS Marketplace charges]" if m.get("marketplace") else ""
            lines.append(f"{alias}: {m['name']}{mark}, {models.price_line(m)}{extra}")
        return "\n".join(lines)
    alias, m = models.find(arg)
    if m is None:
        return f"Unknown model {arg!r}. Choose one of: {', '.join(models.MODELS)}"
    if m["id"] == current:
        return f"Already using {m['name']} ({m['id']})."
    store.set_param("MODEL_ID", m["id"])
    return (f"Model changed to {m['name']}.\nModel ID: {m['id']}\nPrice: {models.price_line(m)}"
            + ("" if m["source"] == "AWS Price List API" else f"\nPrice source: {m['source']}.")
            + (f"\nWarning: {models.MARKETPLACE_NOTE}" if m.get("marketplace") else ""))


def month_offset(months_back):
    y, mo = time.gmtime().tm_year, time.gmtime().tm_mon - months_back
    while mo < 1:
        y, mo = y - 1, mo + 12
    return f"{y:04d}-{mo:02d}"


def usage_command(chat):
    out = []
    for label, month in (("This month", month_offset(0)), ("Last month", month_offset(1))):
        rows = store.usage(chat, month)
        out.append(f"{label} ({month}):")
        if not rows:
            out.append("  nothing yet")
            continue
        total = 0.0
        for model, i in sorted(rows.items()):
            if model == "kiro-cli":
                out.append(f"  /code (Kiro): {int(i.get('calls', 0))} jobs, {int(i.get('seconds', 0)) // 60} min. "
                           "Kiro credits are billed by your Kiro plan")
                continue
            usd = float(i.get("usd", 0))
            total += usd
            name = (models.by_id(model) or {}).get("name", model)
            out.append(f"  {name}: {int(i.get('calls', 0))} replies, {int(i.get('inputTokens', 0)):,} in / "
                       f"{int(i.get('outputTokens', 0)):,} out tokens, ${usd:.4f}")
        out.append(f"  Chat total: ${total:.4f}")
    return "\n".join(out)


def command(chat, cmd, arg, host):
    if cmd == "/model":
        return model_command(arg)
    if cmd == "/usage":
        return usage_command(chat)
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


def chat_reply(chat, text):
    model = store.param("MODEL_ID", max_age=60)
    r = bedrock.converse(
        modelId=model,
        messages=[{"role": "user", "content": [{"text": text}]}],
        inferenceConfig={"maxTokens": 4096})
    record_usage(chat, model, r.get("usage") or {})
    parts = r["output"]["message"]["content"]
    text = "".join(p.get("text", "") for p in parts) or "(empty reply)"
    if r.get("stopReason") == "max_tokens":
        text += "\n\n(reply cut: the model reached its length limit)"
    return text


def record_usage(chat, model, u):
    """Count tokens and cost. Never lets a metering problem stop the reply."""
    try:
        t_in, t_out = int(u.get("inputTokens", 0)), int(u.get("outputTokens", 0))
        store.add_usage(chat, model, tokens_in=t_in, tokens_out=t_out, usd=models.cost(model, t_in, t_out))
    except Exception as e:
        print(f"usage not recorded: {type(e).__name__}: {e}")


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
            reply = while_typing(chat, chat_reply, chat, text)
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
