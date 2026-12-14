"""DynamoDB item store and SSM parameter access, shared by the bot and the web UI."""
import os
import re
import time

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

PREFIX = os.environ["SSM_PREFIX"]
_ssm = boto3.client("ssm")
_table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
_cache = {}
ID_RE = re.compile(r"[0-9a-z]{8}")


def param(name):
    """Read an SSM parameter once per warm container."""
    if name not in _cache:
        r = _ssm.get_parameter(Name=f"{PREFIX}/{name}", WithDecryption=True)
        _cache[name] = r["Parameter"]["Value"]
    return _cache[name]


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
