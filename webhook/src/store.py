"""DynamoDB item store and SSM parameter access, shared by the bot and the web UI."""
import os
import re
import time
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

PREFIX = os.environ["SSM_PREFIX"]
_ssm = boto3.client("ssm")
_table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
_cache = {}
ID_RE = re.compile(r"[0-9a-z]{8}")


def param(name, max_age=None):
    """Read an SSM parameter. Cached per warm container; max_age (seconds) re-reads it after that long."""
    hit = _cache.get(name)
    if hit is None or (max_age is not None and time.time() - hit[1] > max_age):
        r = _ssm.get_parameter(Name=f"{PREFIX}/{name}", WithDecryption=True)
        hit = _cache[name] = (r["Parameter"]["Value"], time.time())
    return hit[0]


def set_param(name, value):
    """Overwrite a String parameter and update this container's cache."""
    _ssm.put_parameter(Name=f"{PREFIX}/{name}", Value=value, Type="String", Overwrite=True)
    _cache[name] = (value, time.time())


def new_id():
    """8-char base36 millisecond timestamp: short, sortable, usable as a handle."""
    n, s = int(time.time() * 1000), ""
    while n:
        n, r = divmod(n, 36)
        s = "0123456789abcdefghijklmnopqrstuvwxyz"[r] + s
    return s.rjust(8, "0")


def save(chat, text):
    urls = re.findall(r"https?://\S+", text)
    item = {"chat": chat, "id": new_id(), "text": text, "search": text.lower(),
            "kind": "url" if urls else "note",
            "tags": [t.lower() for t in re.findall(r"#(\w+)", text)],
            "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if urls:
        item["url"] = urls[0]
    _table.put_item(Item=item)
    return item


def find(chat, words, limit):
    """Newest first. Every word must appear (case-insensitive). No words = all."""
    q = dict(KeyConditionExpression=Key("chat").eq(chat), ScanIndexForward=False)
    for w in words:
        cond = Attr("search").contains(w)
        q["FilterExpression"] = q["FilterExpression"] & cond if "FilterExpression" in q else cond
    items = []
    while len(items) < limit:
        r = _table.query(**q)
        items += r["Items"]
        if "LastEvaluatedKey" not in r:
            break
        q["ExclusiveStartKey"] = r["LastEvaluatedKey"]
    return items[:limit]


def remove(chat, item_id):
    r = _table.delete_item(Key={"chat": chat, "id": item_id}, ReturnValues="ALL_OLD")
    return "Attributes" in r


def claim_nonce(nonce, expires_at):
    """Record a login nonce. True the first time, False if it was already used."""
    try:
        _table.put_item(Item={"chat": "_auth", "id": nonce, "ttl": expires_at},
                        ConditionExpression=Attr("id").not_exists())
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


# /code sessions. Each Telegram message the worker sends maps to the AgentCore session that produced
# it, so replying to one continues that session. The partition key differs from a chat's items, so
# /list and /search never see these rows.
CODE_TTL_S = 14 * 86400


def _code_pk(chat):
    return f"_code#{chat}"


def put_code_messages(chat, message_ids, session):
    expires = int(time.time()) + CODE_TTL_S
    for mid in message_ids:
        _table.put_item(Item={"chat": _code_pk(chat), "id": str(mid), "session": session, "ttl": expires})


def code_session(chat, message_id):
    """The AgentCore session id for a Telegram message id, or None."""
    r = _table.get_item(Key={"chat": _code_pk(chat), "id": str(message_id)})
    return r.get("Item", {}).get("session")


# Usage counters, one item per chat, month and model: chat = "_usage#<chat>", id = "<YYYY-MM>#<model>".
# ADD is atomic, so concurrent replies never lose a count. usd is the cost at the price on the day.
def _usage_pk(chat):
    return f"_usage#{chat}"


def add_usage(chat, model, calls=1, tokens_in=0, tokens_out=0, usd=None, seconds=0):
    names, values, parts = {}, {}, []
    for k, v in (("calls", calls), ("inputTokens", tokens_in), ("outputTokens", tokens_out),
                 ("seconds", int(round(seconds))), ("usd", None if usd is None else Decimal(str(round(usd, 8))))):
        if v:
            names[f"#{k}"], values[f":{k}"] = k, v
            parts.append(f"#{k} :{k}")
    _table.update_item(Key={"chat": _usage_pk(chat), "id": f"{time.strftime('%Y-%m', time.gmtime())}#{model}"},
                       UpdateExpression="ADD " + ", ".join(parts),
                       ExpressionAttributeNames=names, ExpressionAttributeValues=values)


def usage(chat, month):
    """{model: {calls, inputTokens, outputTokens, usd, seconds}} for one month ("YYYY-MM")."""
    r = _table.query(KeyConditionExpression=Key("chat").eq(_usage_pk(chat)) & Key("id").begins_with(f"{month}#"))
    return {i["id"].split("#", 1)[1]: i for i in r["Items"]}
