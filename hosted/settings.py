"""Configuration for the hosted server. Everything comes from environment variables (set in Vercel)."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import NoReturn


@dataclass(frozen=True)
class Account:
    alias: str
    ig_user_id: str
    page_id: str
    access_token: str = field(repr=False)


class ConfigError(Exception):
    """A problem with how the server is configured (never contains secrets)."""


def env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def api_version() -> str:
    return env("INSTA_MANAGER_API_VERSION", "v21.0") or "v21.0"


def max_late_minutes() -> int:
    """Jobs due longer ago than this are marked 'missed' instead of posting late (and all at once)."""
    return int(env("HOSTED_MAX_LATE_MINUTES", "360") or "360")


def max_video_bytes() -> int:
    return int(float(env("HOSTED_MAX_VIDEO_MB", "100") or "100") * 1024 * 1024)


def load_accounts() -> dict[str, Account]:
    """INSTA_ACCOUNTS is a JSON list: [{"alias","ig_user_id","page_id","access_token"}, ...]."""
    raw = env("INSTA_ACCOUNTS")
    if not raw:
        raise ConfigError("INSTA_ACCOUNTS is not set in the server environment.")
    try:
        items = json.loads(raw)
        return {
            a["alias"]: Account(a["alias"], str(a["ig_user_id"]), str(a.get("page_id", "")), a["access_token"])
            for a in items
        }
    except (ValueError, KeyError, TypeError):
        raise ConfigError("INSTA_ACCOUNTS is not valid JSON of the expected shape.") from None


_TOKEN_RE = re.compile(r"EAA[A-Za-z0-9_\-]{8,}")


def redact(text: str) -> str:
    """Scrub Meta access tokens and configured secrets from text before it leaves the server."""
    out = _TOKEN_RE.sub("EAA…[redacted]", str(text))
    for name in ("META_APP_SECRET", "MCP_SECRET", "CRON_SECRET", "DATABASE_URL"):
        secret = env(name)
        if secret and len(secret) > 6:
            out = out.replace(secret, "[redacted]")
    try:
        for a in load_accounts().values():
            out = out.replace(a.access_token, "EAA…[redacted]")
    except ConfigError:
        pass
    return out


def fail(message: str) -> NoReturn:
    from mcp.server.mcpserver.exceptions import ToolError

    raise ToolError(redact(message))
