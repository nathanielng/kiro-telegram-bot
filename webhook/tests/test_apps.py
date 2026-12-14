"""Private /code file server: sign-in check, paths, headers. Real RS256 tokens, signed with a local test key."""
import base64
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src")]
os.environ.update({"AWS_DEFAULT_REGION": "ap-southeast-1", "AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x",
                   "RESULTS_BUCKET": "results", "USER_POOL_ID": "ap-southeast-1_TEST", "CLIENT_ID": "client-1",
                   "AUTH_USER": "me@example.com"})

import jwt  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402

import apps  # noqa: E402

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
JOB = "0123456789abcdef"


def token(key=KEY, **over):
    now = int(time.time())
    claims = {"iss": apps.ISSUER, "aud": "client-1", "sub": "sub-1", "iat": now, "exp": now + 3600,
              "token_use": "id", "email": "me@example.com", "email_verified": True, **over}
    return jwt.encode(claims, key, algorithm="RS256")


def event(path, tok=None):
    return {"rawPath": path, "cookies": [f"{apps.COOKIE}{tok}"] if tok else ["other=1"]}


class FakeBody:
    def __init__(self, data):
        self.data = data

    def read(self):
        return self.data


class FakeS3:
    class exceptions:
        class NoSuchKey(Exception):
            pass

    def __init__(self, objects):
        self.objects, self.keys = objects, []

    def get_object(self, Bucket, Key):
        self.keys.append((Bucket, Key))
        if Key not in self.objects:
            raise self.exceptions.NoSuchKey()
        data, extra = self.objects[Key]
        return {"Body": FakeBody(data), "ContentLength": len(data), **extra}


class AppsTests(unittest.TestCase):
    def setUp(self):
        self.s3 = FakeS3({
            f"{JOB}/index.html": (b"<h1>hi</h1>", {"ContentType": "text/html"}),
            f"{JOB}/todo-app/style.css": (b"h1{}", {"ContentType": "text/css"}),
            f"{JOB}/report.pdf": (b"%PDF", {"ContentType": "application/pdf"}),
            f"{JOB}/tool.exe": (b"MZ", {"ContentType": "application/octet-stream", "ContentDisposition": "attachment"}),
            f"{JOB}/big.bin": (b"x" * (apps.MAX_BYTES + 1), {"ContentType": "application/octet-stream"}),
        })
        for target, name, value in ((apps, "s3", lambda: self.s3), (apps, "signing_key", lambda t: KEY.public_key())):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def get(self, path, tok=None):
        return apps.handler(event(path, token() if tok is None else tok), None)

    def test_no_or_bad_session_redirects_to_sign_in_and_reads_nothing(self):
        bad = [token(key=OTHER_KEY), token(aud="other-client"), token(iss="https://evil"),
               token(exp=int(time.time()) - 3600), token(token_use="access"),
               token(email="someone@else.com", sub="sub-2"), token(email_verified=False, sub="sub-2"), "not.a.jwt"]
        r = apps.handler(event(f"/kiro/{JOB}/index.html"), None)
        self.assertEqual((r["statusCode"], r["headers"]["location"]), (302, "/auth/login"))
        for t in bad:
            with self.subTest(t[:20]):
                self.assertEqual(self.get(f"/kiro/{JOB}/index.html", t)["statusCode"], 302)
        self.assertEqual(self.s3.keys, [])

    def test_allowed_by_sub_or_by_verified_email(self):
        with mock.patch.dict(os.environ, {"AUTH_USER": "sub-1"}):
            self.assertEqual(self.get(f"/kiro/{JOB}/index.html", token(email="x@y.z"))["statusCode"], 200)
        self.assertEqual(self.get(f"/kiro/{JOB}/index.html", token(email="ME@example.com"))["statusCode"], 200)

    def test_html_is_served_sandboxed_with_no_network(self):
        r = self.get(f"/kiro/{JOB}/index.html")
        self.assertEqual(r["statusCode"], 200)
        self.assertEqual(base64.b64decode(r["body"]), b"<h1>hi</h1>")
        csp = r["headers"]["content-security-policy"]
        for part in ("sandbox allow-scripts", "connect-src 'none'", "form-action 'none'", "frame-ancestors 'none'"):
            self.assertIn(part, csp)
        self.assertNotIn("allow-same-origin", csp)
        self.assertEqual(r["headers"]["cache-control"], "private, no-cache")

    def test_other_types_keep_type_and_download_flag(self):
        css = self.get(f"/kiro/{JOB}/todo-app/style.css")
        self.assertEqual(css["headers"]["content-type"], "text/css")
        self.assertTrue(css["headers"]["content-security-policy"].startswith("sandbox;"))
        exe = self.get(f"/kiro/{JOB}/tool.exe")
        self.assertEqual(exe["headers"]["content-disposition"], "attachment")
        pdf = self.get(f"/kiro/{JOB}/report.pdf")
        self.assertNotIn("sandbox", pdf["headers"]["content-security-policy"])

    def test_bad_paths_are_404_without_touching_s3(self):
        for path in ("/kiro/", f"/kiro/{JOB}", f"/kiro/{JOB}/", "/kiro/NOTHEX0123456789/a.html", f"/kiro/{JOB}/../x",
                     f"/kiro/{JOB}/.hidden", f"/kiro/{JOB}/a//b", f"/kiro/{JOB}/a b.html", "/other/x"):
            with self.subTest(path):
                self.assertEqual(self.get(path)["statusCode"], 404)
        self.assertEqual(self.s3.keys, [])

    def test_missing_and_oversized_files(self):
        self.assertEqual(self.get(f"/kiro/{JOB}/nope.html")["statusCode"], 404)
        self.assertEqual(self.get(f"/kiro/{JOB}/big.bin")["statusCode"], 413)
        self.assertEqual(self.s3.keys[0], ("results", f"{JOB}/nope.html"))


if __name__ == "__main__":
    unittest.main()
