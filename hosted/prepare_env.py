"""Prepare the environment variables to paste into Vercel, WITHOUT printing any secret.

Run on your own computer:
    python hosted/prepare_env.py

It reads your linked accounts from ~/.insta-manager/accounts.json (or $INSTA_MANAGER_HOME) and writes
  ~/.insta-manager/vercel-env.txt
containing INSTA_ACCOUNTS, MCP_SECRET and CRON_SECRET (mode 600). Open that file yourself, and copy each
value into Vercel -> Project -> Settings -> Environment Variables (mark them Sensitive). Do not share it.
Existing MCP_SECRET / CRON_SECRET in the file are kept unless you pass --new-secrets.
"""
from __future__ import annotations

import json
import os
import secrets
import sys
from pathlib import Path


def home() -> Path:
    return Path(os.environ.get("INSTA_MANAGER_HOME", Path.home() / ".insta-manager")).expanduser()


def main() -> int:
    src = home() / "accounts.json"
    if not src.exists():
        print(f"No linked accounts found at {src}. Run `insta-manager auth exchange` first.")
        return 1
    accounts = [
        {"alias": a["alias"], "ig_user_id": a["ig_user_id"], "page_id": a.get("page_id", ""), "access_token": a["access_token"]}
        for a in json.loads(src.read_text(encoding="utf-8")).get("accounts", [])
    ]
    if not accounts:
        print("accounts.json has no accounts.")
        return 1

    out = home() / "vercel-env.txt"
    old: dict[str, str] = {}
    if out.exists() and "--new-secrets" not in sys.argv:
        for line in out.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                old[k] = v
    values = {
        "INSTA_ACCOUNTS": json.dumps(accounts, separators=(",", ":")),
        "MCP_SECRET": old.get("MCP_SECRET") or secrets.token_urlsafe(32),
        "CRON_SECRET": old.get("CRON_SECRET") or secrets.token_urlsafe(32),
    }
    out.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    try:
        out.chmod(0o600)
    except OSError:
        pass
    print(f"Wrote {out}")
    print("Variables:", ", ".join(f"{k} ({len(v)} chars)" for k, v in values.items()))
    print(f"Accounts included: {', '.join(a['alias'] for a in accounts)}")
    print("Values were NOT printed. Open the file yourself and paste each value into Vercel.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
