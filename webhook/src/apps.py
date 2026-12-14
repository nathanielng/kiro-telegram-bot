"""Serves /code output files privately, behind the bookmarks app's Cognito sign-in.

Route: GET /kiro/{job id}/{path} on the bookmarks HTTP API (same address, so the browser sends the
bookmarks session cookie, which holds Cognito's ID token). The token is verified here the same way
travel-korea/cloud/handler.py does it: signature against the pool's JWKS, issuer, audience, expiry, and
that it belongs to the one allowed user. Files come from the private results bucket.

Generated pages share an origin with the bookmarks app, so every response carries a CSP with `sandbox`:
the page runs in an opaque origin and cannot call the bookmarks API with the session cookie, read its
pages, or use browser storage. connect-src and form-action are 'none', so it cannot send data anywhere.
"""
import base64
import logging
import os
import re

import boto3
import jwt

log = logging.getLogger()
log.setLevel(logging.INFO)

COOKIE = "__Host-bmk_session="  # set by the bookmarks sign-in
BUCKET = os.environ.get("RESULTS_BUCKET", "")
POOL = os.environ.get("USER_POOL_ID", "")
ISSUER = f"https://cognito-idp.{POOL.partition('_')[0]}.amazonaws.com/{POOL}"
PREFIX = "/kiro/"
# Keys are written by runtime/server.py: <16 hex>/<segments of [A-Za-z0-9._-]>, no segment starting with "."
PATH_RE = re.compile(r"^([0-9a-f]{16})/((?:[A-Za-z0-9_-][A-Za-z0-9._-]*/)*[A-Za-z0-9_-][A-Za-z0-9._-]*)$")
MAX_BYTES = 4_500_000  # Lambda responses are limited to 6 MB, and base64 adds a third

PAGE_CSP = ("sandbox allow-scripts allow-popups allow-modals allow-downloads; default-src 'none'; "
            "script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; "
            "media-src data: blob:; connect-src 'none'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
FILE_CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'none'"
BASE_HEADERS = {
    "cache-control": "private, no-cache",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "strict-transport-security": "max-age=31536000",
}
_s3 = None
_keys = None


def s3():
    global _s3
    if _s3 is None:
        _s3 = boto3.client("s3")
    return _s3


def signing_key(token):
    global _keys
    if _keys is None:
        _keys = jwt.PyJWKClient(f"{ISSUER}/.well-known/jwks.json", cache_keys=True, timeout=5)
    return _keys.get_signing_key_from_jwt(token).key


def permitted(token):
    try:
        claims = jwt.decode(
            token, signing_key(token), algorithms=["RS256"], audience=os.environ["CLIENT_ID"], issuer=ISSUER,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]}, leeway=30)
    except jwt.PyJWTError as exc:
        log.info("session refused: %s", exc)
        return False
    if claims.get("token_use") != "id":
        return False
    user = os.environ["AUTH_USER"].strip()
    if claims["sub"] == user:
        return True
    verified = claims.get("email_verified") in (True, "true")
    return verified and str(claims.get("email", "")).casefold() == user.casefold()


def respond(status, body=b"", headers=None):
    return {"statusCode": status, "headers": {**BASE_HEADERS, **(headers or {})},
            "isBase64Encoded": True, "body": base64.b64encode(body).decode()}


def text(status, message):
    return respond(status, message.encode(), {"content-type": "text/plain; charset=utf-8", "content-security-policy": FILE_CSP})


def headers_for(ctype, disposition):
    h = {"content-type": ctype}
    if disposition:
        h["content-disposition"] = disposition
    if ctype.startswith("application/pdf"):
        h["content-security-policy"] = "frame-ancestors 'none'"  # a sandbox CSP stops the browser's PDF viewer
    elif ctype.startswith("text/html"):
        h["content-security-policy"] = PAGE_CSP
    else:
        h["content-security-policy"] = FILE_CSP
    return h


def handler(event, context):
    token = next((c[len(COOKIE):] for c in event.get("cookies") or [] if c.startswith(COOKIE)), "")
    if not token or not permitted(token):
        return {"statusCode": 302, "headers": {**BASE_HEADERS, "location": "/auth/login"}}
    path = event.get("rawPath", "")
    m = PATH_RE.match(path[len(PREFIX):]) if path.startswith(PREFIX) else None
    if not m:
        return text(404, "Not found.")
    key = f"{m.group(1)}/{m.group(2)}"
    try:
        obj = s3().get_object(Bucket=BUCKET, Key=key)
    except s3().exceptions.NoSuchKey:
        return text(404, "Not found. Files are kept for 90 days.")
    if obj["ContentLength"] > MAX_BYTES:
        return text(413, "This file is too large to show here.")
    return respond(200, obj["Body"].read(),
                   headers_for(obj.get("ContentType") or "application/octet-stream", obj.get("ContentDisposition")))
