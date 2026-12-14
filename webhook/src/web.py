"""Read-only web UI. The bot issues a one-time sign-in link; the browser trades it
for a signed session cookie. Nothing here can change or delete saved items."""
import base64
import csv
import hashlib
import hmac
import html
import io
import re
import secrets
import time
import urllib.parse

import store

LOGIN_TTL, SESSION_TTL = 600, 8 * 3600
MAX_ROWS = 1000
CSS = (
    "body{font:16px/1.5 system-ui,sans-serif;margin:0;color:#1a1a1a;background:#fff}"
    "main{max-width:72rem;margin:0 auto;padding:1rem}"
    "a{color:#0b57d0}"
    "table{border-collapse:collapse;width:100%}"
    "caption{text-align:left;padding:.4rem 0}"
    "td,th{border:1px solid #bbb;padding:.4rem .6rem;text-align:left;vertical-align:top}"
    "th{background:#eee}.id{font-family:monospace}"
    ".scroll{overflow-x:auto}"
    "input[type=search]{padding:.4rem;min-width:14rem;font:inherit}"
    "button,.btn{padding:.4rem .8rem;font:inherit}"
    "nav{display:flex;gap:1rem;align-items:center;flex-wrap:wrap;margin:.5rem 0 1rem}"
    "@media(prefers-color-scheme:dark){body{color:#e8e8e8;background:#161616}"
    "a{color:#8ab4ff}th{background:#2a2a2a}td,th{border-color:#555}}"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                               "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def _sign(purpose, msg):
    key = hmac.new(store.param("WEBHOOK_SECRET").encode(), purpose.encode(), hashlib.sha256).digest()
    return hmac.new(key, msg.encode(), hashlib.sha256).hexdigest()


def _valid(purpose, token):
    """Return the signed message if the token is genuine and unexpired, else None."""
    msg, _, sig = token.rpartition(".")
    try:
        expires = int(msg.split(".")[0])
    except ValueError:
        return None
    if expires < time.time() or not hmac.compare_digest(sig, _sign(purpose, msg)):
        return None
    return msg


def login_token():
    msg = f"{int(time.time()) + LOGIN_TTL}.{secrets.token_hex(8)}"
    return f"{msg}.{_sign('login', msg)}"


def _response(status, body, ctype="text/html; charset=utf-8", headers=None, cookies=None):
    r = {"statusCode": status, "body": body,
         "headers": {**SECURITY_HEADERS, "Content-Type": ctype, **(headers or {})}}
    if cookies:
        r["cookies"] = cookies
    return r


def _page(title, body, status=200):
    doc = ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
           '<meta name="viewport" content="width=device-width,initial-scale=1">'
           f"<title>{title}</title><style>{CSS}</style></head>"
           f"<body><main><h1>{title}</h1>{body}</main></body></html>")
    return _response(status, doc)


def _cell(text):
    """Escape first, then turn http(s) URLs into links."""
    esc = html.escape(text)
    return re.sub(r"https?://[^\s<]+",
                  lambda m: f'<a href="{m.group(0)}" rel="noopener noreferrer">{m.group(0)}</a>', esc)


def _words(qs):
    q = (qs.get("q") or [""])[0][:200]
    return q, q.lower().split()


def _home(chat, qs):
    q, words = _words(qs)
    items = store.find(chat, words, MAX_ROWS)
    rows = "".join(
        f"<tr><td>{html.escape(i.get('created', '')[:10])}</td><td>{html.escape(i.get('kind', ''))}</td>"
        f"<td>{_cell(i['text'])}</td><td>{html.escape(' '.join(i.get('tags', [])))}</td>"
        f"<td class=\"id\">{html.escape(i['id'])}</td></tr>" for i in items)
    note = f" (newest {MAX_ROWS} shown)" if len(items) == MAX_ROWS else ""
    csv_href = "/web/export.csv" + ("?" + urllib.parse.urlencode({"q": q}) if q else "")
    body = (
        '<nav><form method="get" action="/web" role="search">'
        '<label for="q">Search</label> '
        f'<input id="q" type="search" name="q" value="{html.escape(q)}"> <button>Search</button></form>'
        f'<a href="{html.escape(csv_href)}">Download CSV</a>'
        '<form method="post" action="/web/logout"><button>Sign out</button></form></nav>'
        '<div class="scroll" tabindex="0" role="region" aria-label="Saved items">'
        f"<table><caption>{len(items)} item(s){note}</caption>"
        '<thead><tr><th scope="col">Date</th><th scope="col">Kind</th><th scope="col">Text</th>'
        '<th scope="col">Tags</th><th scope="col">ID</th></tr></thead>'
        f"<tbody>{rows}</tbody></table></div>")
    return _page("Saved items", body)


def _confirm(token):
    """Landing page for the link. Signing in needs a click, so link previews and
    scanners that only fetch the URL cannot use up the one-time token."""
    return _page("Sign in", (
        '<form method="post" action="/web/login">'
        f'<input type="hidden" name="t" value="{html.escape(token)}">'
        "<p>This link works once.</p><button>Sign in</button></form>"))


def _safe_cell(v):
    """Stop spreadsheet apps from running a saved value as a formula."""
    v = str(v)
    return "'" + v if v and v[0] in "=+-@\t\r" else v


def _csv(chat, qs):
    _, words = _words(qs)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "created", "kind", "text", "url", "tags"])
    for i in store.find(chat, words, 5000):
        w.writerow([_safe_cell(x) for x in (i["id"], i.get("created", ""), i.get("kind", ""),
                                            i["text"], i.get("url", ""), " ".join(i.get("tags", [])))])
    return _response(200, buf.getvalue(), "text/csv; charset=utf-8",
                     {"Content-Disposition": 'attachment; filename="items.csv"'})


def _login(event):
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode()
    msg = _valid("login", (urllib.parse.parse_qs(body).get("t") or [""])[0])
    if not msg:
        return _page("Link expired", "<p>Send /web to the bot for a new link.</p>", 400)
    expires, nonce = msg.split(".")[:2]
    if not store.claim_nonce(nonce, int(expires) + 3600):
        return _page("Link already used", "<p>Send /web to the bot for a new link.</p>", 400)
    exp = int(time.time()) + SESSION_TTL
    cookie = (f"session={exp}.{_sign('session', str(exp))}; Max-Age={SESSION_TTL}; "
              "Path=/web; Secure; HttpOnly; SameSite=Strict")
    return _response(303, "", headers={"Location": "/web"}, cookies=[cookie])


def _session_ok(event):
    for c in event.get("cookies") or []:
        k, _, v = c.partition("=")
        if k.strip() == "session":
            return _valid("session", v) is not None
    return False


def handle(event, chat):
    method = event["requestContext"]["http"]["method"]
    path = event.get("rawPath", "")
    qs = urllib.parse.parse_qs(event.get("rawQueryString") or "")
    authed = _session_ok(event)
    denied = lambda: _page("Sign in required", "<p>Send /web to the bot to get a sign-in link.</p>", 401)
    if method == "GET" and path in ("/web", "/web/"):
        if authed:
            return _home(chat, qs)
        t = (qs.get("t") or [""])[0]
        return _confirm(t) if _valid("login", t) else denied()
    if method == "GET" and path == "/web/export.csv":
        return _csv(chat, qs) if authed else denied()
    if method == "POST" and path == "/web/login":
        return _login(event)
    if method == "POST" and path == "/web/logout":
        return _response(303, "", headers={"Location": "/web"},
                         cookies=["session=; Max-Age=0; Path=/web; Secure; HttpOnly; SameSite=Strict"])
    return _page("Not found", "", 404)
