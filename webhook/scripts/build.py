#!/usr/bin/env python3
"""Zip src/*.py into build/function.zip for `aws lambda update-function-code`."""
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def build() -> Path:
    dest = ROOT / "build" / "function.zip"
    dest.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted((ROOT / "src").glob("*.py")):
            z.write(f, f.name)
    print(f"wrote {dest} ({dest.stat().st_size} bytes)")
    return dest


if __name__ == "__main__":
    build()
