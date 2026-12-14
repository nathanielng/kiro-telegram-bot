#!/usr/bin/env python3
"""Register the Function URL with Telegram, using names from config.local.json.

  python scripts/deploy.py set-webhook

The stack itself is deployed by CodePipeline (infra/pipeline.yaml, buildspec.yml).

Secrets are read from SSM and never printed.
"""
import json
import secrets
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build import ROOT  # noqa: E402

CFG = json.loads((ROOT / "config.local.json").read_text())
AWS = ["aws", "--profile", CFG["aws_profile"], "--region", CFG["aws_region"]]


def aws(*args: str) -> str:
    return subprocess.run(
        [*AWS, *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def set_webhook() -> None:
    prefix = CFG["ssm_prefix"]
    token = aws("ssm", "get-parameter", "--name", f"{prefix}/TELEGRAM_TOKEN",
                "--with-decryption", "--query", "Parameter.Value", "--output", "text")
    try:
        aws("ssm", "get-parameter", "--name", f"{prefix}/WEBHOOK_SECRET")
        print("reusing existing WEBHOOK_SECRET")
        secret = aws("ssm", "get-parameter", "--name", f"{prefix}/WEBHOOK_SECRET",
                     "--with-decryption", "--query", "Parameter.Value", "--output", "text")
    except subprocess.CalledProcessError:
        secret = secrets.token_urlsafe(32)
        aws("ssm", "put-parameter", "--name", f"{prefix}/WEBHOOK_SECRET",
            "--type", "SecureString", "--value", secret)
        print("created WEBHOOK_SECRET")
    url = aws("cloudformation", "describe-stacks", "--stack-name", CFG["stack_name"],
              "--query", "Stacks[0].Outputs[?OutputKey=='FunctionUrl'].OutputValue",
              "--output", "text")
    data = urllib.parse.urlencode({"url": url, "secret_token": secret}).encode()
    resp = urllib.request.urlopen(
        f"https://api.telegram.org/bot{token}/setWebhook", data, timeout=15)
    print(json.loads(resp.read()).get("description"))
    menu = [("save", "Save text or a URL, with #tags"), ("list", "Show the newest items"),
            ("search", "Find items containing all words"), ("delete", "Delete an item by id"),
            ("web", "One-time link to browse items"),
            ("code", "Run a coding task with Kiro (reply to continue)"),
            ("model", "Show or change the chat model"), ("usage", "Tokens and cost per model"),
            ("help", "Show the commands")]
    data = json.dumps({"commands": [{"command": c, "description": d} for c, d in menu]}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/setMyCommands", data,
                                 {"Content-Type": "application/json"})
    print("command menu:", json.loads(urllib.request.urlopen(req, timeout=15).read()).get("ok"))


if __name__ == "__main__":
    cmds = {"set-webhook": set_webhook}
    if len(sys.argv) != 2 or sys.argv[1] not in cmds:
        sys.exit(__doc__)
    cmds[sys.argv[1]]()
