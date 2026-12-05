"""Instagram Login (no Facebook Page) OAuth connect flow for the hosted server."""
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

pytest.importorskip("mcp")
from cryptography.fernet import Fernet  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from hosted import connect, runner, settings, tools  # noqa: E402
from hosted.asgi import HostedApp  # noqa: E402
from hosted.store import JobStore  # noqa: E402

SECRET = "s3cr3t-path-key-123456"
CRON = "cron-secret-abcdef123456"
BASE = "https://example.test"
SHORT = "IGAAshorttokenvalue1234567890"
LONG = "IGAAlongtokenvalue1234567890"
REFRESHED = "IGAArefreshedtokenvalue123456"


def make_transport(calls: list):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        url = str(request.url)
        if url.startswith("https://api.instagram.com/oauth/access_token"):
            body = request.content.decode()
            assert "code=thecode" in body and "client_secret=appsecret" in body
            return httpx.Response(200, json={"access_token": SHORT, "user_id": 111, "permissions": ["instagram_business_basic"]})
        if "graph.instagram.com/access_token" in url:
            assert request.url.params["grant_type"] == "ig_exchange_token"
            return httpx.Response(200, json={"access_token": LONG, "token_type": "bearer", "expires_in": 5184000})
        if "graph.instagram.com/refresh_access_token" in url:
            assert request.url.params["grant_type"] == "ig_refresh_token"
            return httpx.Response(200, json={"access_token": REFRESHED, "token_type": "bearer", "expires_in": 5184000})
        if "graph.instagram.com" in url and url.split("?")[0].endswith("/me"):
            return httpx.Response(200, json={"user_id": "17841400000000001", "username": "Cool_Account", "account_type": "BUSINESS"})
        return httpx.Response(404, json={"error": {"message": "unexpected " + url}})

    return httpx.MockTransport(handler)


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.delenv("INSTA_ACCOUNTS", raising=False)
    monkeypatch.setenv("MCP_SECRET", SECRET)
    monkeypatch.setenv("CRON_SECRET", CRON)
    monkeypatch.setenv("IG_APP_ID", "appid")
    monkeypatch.setenv("IG_APP_SECRET", "appsecret")
    monkeypatch.setenv("PUBLIC_BASE_URL", BASE)
    monkeypatch.setenv("TOKEN_ENC_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("HOSTED_SQLITE", str(tmp_path / "jobs.sqlite"))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    tools.reset_store()
    calls: list = []
    connect.set_transport(make_transport(calls))
    yield calls
    connect.set_transport(None)
    tools.reset_store()


@pytest.fixture
def client(env):
    with TestClient(HostedApp(), follow_redirects=False) as c:
        yield c


# ------------------------------------------------------------------ state
def test_state_roundtrip_and_tamper(env) -> None:
    s = connect.make_state()
    assert connect.check_state(s)
    assert not connect.check_state(s + "x")
    assert not connect.check_state("garbage")
    assert not connect.check_state("")


def test_state_expires(env) -> None:
    old = connect.make_state(now=datetime.now(timezone.utc) - timedelta(minutes=30))
    assert not connect.check_state(old)


# ------------------------------------------------------------------ authorize url
def test_authorize_url_has_scopes_and_redirect(env) -> None:
    url = connect.authorize_url("STATE")
    u = urlparse(url)
    q = parse_qs(u.query)
    assert u.netloc == "www.instagram.com" and u.path == "/oauth/authorize"
    assert q["client_id"] == ["appid"] and q["state"] == ["STATE"] and q["response_type"] == ["code"]
    assert q["redirect_uri"] == [f"{BASE}/connect/callback"]
    assert "instagram_business_content_publish" in q["scope"][0]


# ------------------------------------------------------------------ route flow
def test_connect_requires_the_secret_and_redirects(client) -> None:
    assert client.get("/s/wrong/connect").status_code == 404
    assert client.get("/connect").status_code == 404
    r = client.get(f"/s/{SECRET}/connect")
    assert r.status_code == 302
    assert r.headers["location"].startswith("https://www.instagram.com/oauth/authorize?")
    assert SECRET not in r.headers["location"]


def test_callback_rejects_bad_state_and_errors(client, env) -> None:
    assert client.get("/connect/callback?code=thecode&state=bad").status_code == 400
    assert client.get("/connect/callback?error=access_denied&state=x").status_code == 400
    assert client.get("/connect/callback").status_code == 400
    assert not any("api.instagram.com" in str(c.url) for c in env)  # nothing was exchanged


def test_callback_connects_account_and_hides_token(client, env) -> None:
    state = connect.make_state()
    r = client.get(f"/connect/callback?code=thecode%23_&state={state}")
    assert r.status_code == 200 and "cool_account" in r.text
    assert LONG not in r.text and SHORT not in r.text
    accounts = settings.load_accounts()
    a = accounts["cool_account"]
    assert a.access_token == LONG and a.host == "instagram" and a.ig_user_id == "17841400000000001"


def test_token_is_encrypted_at_rest(client, env, tmp_path) -> None:
    client.get(f"/connect/callback?code=thecode&state={connect.make_state()}")
    import sqlite3

    raw = sqlite3.connect(tmp_path / "jobs.sqlite").execute("SELECT * FROM ig_accounts").fetchall()
    assert raw and LONG not in json.dumps(raw, default=str)


def test_reconnecting_updates_instead_of_duplicating(client, env) -> None:
    for _ in range(2):
        client.get(f"/connect/callback?code=thecode&state={connect.make_state()}")
    assert list(settings.load_accounts()) == ["cool_account"]


def test_env_and_connected_accounts_merge(client, env, monkeypatch) -> None:
    monkeypatch.setenv("INSTA_ACCOUNTS", json.dumps([{"alias": "old", "ig_user_id": "1", "page_id": "2", "access_token": "EAAabcdefghijk12345"}]))
    client.get(f"/connect/callback?code=thecode&state={connect.make_state()}")
    accts = settings.load_accounts()
    assert set(accts) == {"old", "cool_account"} and accts["old"].host == "facebook"


# ------------------------------------------------------------------ redaction
def test_redact_scrubs_instagram_tokens(client, env) -> None:
    client.get(f"/connect/callback?code=thecode&state={connect.make_state()}")
    assert LONG not in settings.redact(f"boom {LONG} and IGAAanotherunknowntoken99999")
    assert "anotherunknowntoken" not in settings.redact("IGAAanotherunknowntoken99999")


# ------------------------------------------------------------------ refresh
def test_refresh_only_tokens_close_to_expiry(env) -> None:
    store = JobStore()
    now = datetime.now(timezone.utc)
    connect.save_account(store, ig_user_id="1", username="soon", token="IGAAsoontoken1234567890", expires_in=60 * 86400,
                         now=now - timedelta(days=57))
    connect.save_account(store, ig_user_id="2", username="later", token="IGAAlatertoken1234567890", expires_in=60 * 86400,
                         now=now - timedelta(days=10))
    refreshed = connect.refresh_due(store, now=now)
    assert refreshed == ["soon"]
    assert settings.load_accounts()["soon"].access_token == REFRESHED
    assert settings.load_accounts()["later"].access_token == "IGAAlatertoken1234567890"


def test_refresh_failure_is_reported_not_raised(env) -> None:
    store = JobStore()
    now = datetime.now(timezone.utc)
    connect.save_account(store, ig_user_id="1", username="soon", token="IGAAsoontoken1234567890", expires_in=60 * 86400,
                         now=now - timedelta(days=57))
    connect.set_transport(httpx.MockTransport(lambda r: httpx.Response(400, json={"error": {"message": "bad"}})))
    assert connect.refresh_due(store, now=now) == []


def test_cron_endpoint_runs_refresh(client, env) -> None:
    store = tools.store()
    now = datetime.now(timezone.utc)
    connect.save_account(store, ig_user_id="1", username="soon", token="IGAAsoontoken1234567890", expires_in=60 * 86400,
                         now=now - timedelta(days=57))
    r = client.get("/api/run-due", headers={"Authorization": f"Bearer {CRON}"})
    assert r.status_code == 200 and r.json()["refreshed"] == ["soon"]


# ------------------------------------------------------------------ client host
def test_client_uses_instagram_host_for_connected_accounts(env) -> None:
    store = JobStore()
    connect.save_account(store, ig_user_id="1", username="x", token="IGAAxtoken1234567890abc", expires_in=5000000)
    acct = settings.load_accounts()["x"]
    client = tools.make_client(acct)
    assert client._graph_url("1/media").startswith("https://graph.instagram.com/")
    legacy = settings.Account("o", "1", "2", "EAAabcdefghijk12345")
    assert tools.make_client(legacy)._graph_url("1/media").startswith("https://graph.facebook.com/")


# ------------------------------------------------------------------ mcp tools
def test_connect_link_tool_and_disconnect(client, env) -> None:
    def rpc(name, args=None):
        r = client.post(f"/s/{SECRET}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args or {}}},
                        headers={"Accept": "application/json, text/event-stream", "Content-Type": "application/json"})
        res = r.json()["result"]
        return res.get("isError", res.get("is_error", False)), res["content"][0]["text"]

    err, text = rpc("connect_instagram_link")
    assert not err and f"{BASE}/s/{SECRET}/connect" in text
    client.get(f"/connect/callback?code=thecode&state={connect.make_state()}")
    err, text = rpc("list_accounts")
    assert "cool_account" in text and LONG not in text
    err, text = rpc("disconnect_account", {"alias": "cool_account"})
    assert "dry_run" in text and "cool_account" in settings.load_accounts()
    err, text = rpc("disconnect_account", {"alias": "cool_account", "confirm": True})
    assert not err
    with pytest.raises(settings.ConfigError):
        settings.load_accounts()
