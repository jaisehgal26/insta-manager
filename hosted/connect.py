"""Connect Instagram accounts with "Instagram API with Instagram Login" (no Facebook Page needed).

Flow:  GET /s/<MCP_SECRET>/connect  ->  Instagram consent screen  ->  GET /connect/callback?code=...&state=...
The callback swaps the code for a long-lived token (about 60 days), stores it encrypted in the database, and the
daily cron refreshes tokens that are close to expiry.

Required environment (Vercel): IG_APP_ID, IG_APP_SECRET (Meta app -> Instagram -> API setup with Instagram login),
TOKEN_ENC_KEY (a Fernet key), PUBLIC_BASE_URL (optional; defaults to the production URL).
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

import httpx
from cryptography.fernet import Fernet, InvalidToken

from hosted.settings import Account, ConfigError, api_version, env
from hosted.store import JobStore, iso, parse_iso

AUTHORIZE_URL = "https://www.instagram.com/oauth/authorize"
TOKEN_URL = "https://api.instagram.com/oauth/access_token"
GRAPH = "https://graph.instagram.com"
SCOPES = (
    "instagram_business_basic",
    "instagram_business_content_publish",
    "instagram_business_manage_insights",
    "instagram_business_manage_comments",
)
STATE_TTL = timedelta(minutes=10)
REFRESH_WINDOW = timedelta(days=7)
MIN_TOKEN_AGE = timedelta(hours=24)  # Instagram only refreshes tokens that are at least 24 hours old

_transport: httpx.BaseTransport | None = None


class ConnectError(Exception):
    """Something went wrong while connecting an account. The message is safe to show (no secrets)."""


def set_transport(transport: httpx.BaseTransport | None) -> None:  # used by tests
    global _transport
    _transport = transport


def _http() -> httpx.Client:
    return httpx.Client(timeout=30, transport=_transport)


def public_base_url() -> str:
    return (env("PUBLIC_BASE_URL", "https://insta-manager-omega.vercel.app") or "").rstrip("/")


def redirect_uri() -> str:
    return f"{public_base_url()}/connect/callback"


def connect_url() -> str:
    """The link a person opens to connect their account. It contains MCP_SECRET, so treat it like a password."""
    secret = env("MCP_SECRET")
    if not secret:
        raise ConfigError("MCP_SECRET is not set.")
    return f"{public_base_url()}/s/{secret}/connect"


def _app() -> tuple[str, str]:
    app_id, app_secret = env("IG_APP_ID"), env("IG_APP_SECRET")
    if not app_id or not app_secret:
        raise ConfigError("IG_APP_ID and IG_APP_SECRET are not set, so Instagram Login is not configured.")
    return app_id, app_secret


# ----------------------------------------------------------------------------- crypto
def _fernet() -> Fernet:
    key = env("TOKEN_ENC_KEY")
    if not key:
        raise ConfigError("TOKEN_ENC_KEY is not set, so connected tokens cannot be stored safely.")
    try:
        return Fernet(key.encode())
    except ValueError:
        raise ConfigError("TOKEN_ENC_KEY is not a valid Fernet key.") from None


def encrypt(token: str) -> str:
    return _fernet().encrypt(token.encode()).decode()


def decrypt(blob: str) -> str:
    try:
        return _fernet().decrypt(blob.encode()).decode()
    except InvalidToken:
        raise ConfigError("A stored token could not be decrypted (TOKEN_ENC_KEY changed?). Reconnect that account.") from None


# ----------------------------------------------------------------------------- state (CSRF protection)
def _state_key() -> bytes:
    secret = env("MCP_SECRET")
    if not secret:
        raise ConfigError("MCP_SECRET is not set.")
    return hashlib.sha256(b"connect-state:" + secret.encode()).digest()


def make_state(now: datetime | None = None) -> str:
    stamp = str(int((now or datetime.now(timezone.utc)).timestamp()))
    body = f"{stamp}.{secrets.token_urlsafe(12)}"
    sig = hmac.new(_state_key(), body.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{body}.{sig}"


def check_state(state: str, now: datetime | None = None) -> bool:
    try:
        stamp, nonce, sig = state.split(".")
        body = f"{stamp}.{nonce}"
        good = hmac.new(_state_key(), body.encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig, good):
            return False
        age = (now or datetime.now(timezone.utc)) - datetime.fromtimestamp(int(stamp), timezone.utc)
        return timedelta(0) <= age <= STATE_TTL
    except (ValueError, TypeError, ConfigError):
        return False


# ----------------------------------------------------------------------------- Instagram calls
def authorize_url(state: str) -> str:
    app_id, _ = _app()
    q = {"client_id": app_id, "redirect_uri": redirect_uri(), "response_type": "code", "scope": ",".join(SCOPES), "state": state}
    return f"{AUTHORIZE_URL}?{urlencode(q)}"


def _json(resp: httpx.Response, what: str) -> dict[str, Any]:
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code >= 400 or not isinstance(body, dict) or "error" in body:
        raise ConnectError(f"Instagram did not accept the {what} request (HTTP {resp.status_code}).")
    return body


def exchange_code(code: str) -> tuple[str, str]:
    """Authorization code -> (short-lived token, user id)."""
    app_id, app_secret = _app()
    code = code.split("#")[0]  # Instagram appends '#_' to the code
    with _http() as http:
        body = _json(http.post(TOKEN_URL, data={"client_id": app_id, "client_secret": app_secret, "grant_type": "authorization_code",
                                                "redirect_uri": redirect_uri(), "code": code}), "code exchange")
    if not body.get("access_token"):
        raise ConnectError("Instagram did not return a token.")
    return str(body["access_token"]), str(body.get("user_id", ""))


def to_long_lived(short_token: str) -> tuple[str, int]:
    _, app_secret = _app()
    with _http() as http:
        body = _json(http.get(f"{GRAPH}/access_token", params={"grant_type": "ig_exchange_token", "client_secret": app_secret,
                                                               "access_token": short_token}), "long-lived token")
    return str(body["access_token"]), int(body.get("expires_in", 5184000))


def fetch_profile(token: str) -> dict[str, Any]:
    with _http() as http:
        return _json(http.get(f"{GRAPH}/{api_version()}/me", params={"fields": "user_id,username,account_type", "access_token": token}), "profile")


def refresh_token(token: str) -> tuple[str, int]:
    with _http() as http:
        body = _json(http.get(f"{GRAPH}/refresh_access_token", params={"grant_type": "ig_refresh_token", "access_token": token}), "token refresh")
    return str(body["access_token"]), int(body.get("expires_in", 5184000))


# ----------------------------------------------------------------------------- storage
def _store() -> JobStore:
    from hosted import tools  # lazy: tools imports settings -> connect

    return tools.store()


def alias_for(username: str) -> str:
    return "".join(c for c in username.lower() if c.isalnum() or c in "._-") or "account"


def save_account(store: JobStore, *, ig_user_id: str, username: str, token: str, expires_in: int, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    alias = alias_for(username)
    store.upsert_account(alias=alias, ig_user_id=ig_user_id, username=username, token_enc=encrypt(token),
                         expires_at=iso(now + timedelta(seconds=expires_in)), refreshed_at=iso(now))
    return alias


def connected_accounts() -> list[Account]:
    rows = _store().account_rows()
    return [Account(r["alias"], r["ig_user_id"], "", decrypt(r["token_enc"]), host="instagram", source="connected") for r in rows]


def complete_connection(code: str) -> str:
    """Run the whole callback: code -> long-lived token -> profile -> encrypted row. Returns the alias."""
    short, user_id = exchange_code(code)
    token, expires_in = to_long_lived(short)
    profile = fetch_profile(token)
    username = str(profile.get("username") or "")
    if not username:
        raise ConnectError("Could not read the Instagram username.")
    return save_account(_store(), ig_user_id=str(profile.get("user_id") or user_id), username=username, token=token, expires_in=expires_in)


def refresh_due(store: JobStore, now: datetime | None = None) -> list[str]:
    """Refresh tokens that expire within a week. Failures are skipped (and retried on the next run)."""
    now = now or datetime.now(timezone.utc)
    done: list[str] = []
    for row in store.account_rows():
        expires = parse_iso(row["expires_at"])
        if expires - now > REFRESH_WINDOW or now - parse_iso(row["refreshed_at"]) < MIN_TOKEN_AGE:
            continue
        try:
            token, expires_in = refresh_token(decrypt(row["token_enc"]))
        except (ConnectError, ConfigError, httpx.HTTPError, KeyError, ValueError):
            continue
        store.upsert_account(alias=row["alias"], ig_user_id=row["ig_user_id"], username=row["username"], token_enc=encrypt(token),
                             expires_at=iso(now + timedelta(seconds=expires_in)), refreshed_at=iso(now))
        done.append(row["alias"])
    return done
