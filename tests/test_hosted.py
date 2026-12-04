import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

pytest.importorskip("mcp")

from starlette.testclient import TestClient  # noqa: E402

from hosted import drive, runner, tools  # noqa: E402
from hosted.asgi import HostedApp  # noqa: E402
from hosted.store import JobStore, iso  # noqa: E402

SECRET = "s3cr3t-path-key-123456"
CRON = "cron-secret-abcdef123456"
TOKEN = "EAAabcdefghijklmnop12345"
FID = "1AbCdEfGhIjKlMnOpQrStUvWxYz012345"
LINK = f"https://drive.google.com/file/d/{FID}/view?usp=sharing"


@pytest.fixture
def env(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("INSTA_ACCOUNTS", json.dumps([{"alias": "demo", "ig_user_id": "1", "page_id": "2", "access_token": TOKEN}]))
    monkeypatch.setenv("MCP_SECRET", SECRET)
    monkeypatch.setenv("CRON_SECRET", CRON)
    monkeypatch.setenv("HOSTED_SQLITE", str(tmp_path / "jobs.sqlite"))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    tools.reset_store()
    monkeypatch.setattr(drive, "check_link", lambda link, **k: {"file_id": FID, "ok": True, "size_bytes": 2_000_000})
    yield
    tools.reset_store()


@pytest.fixture
def client(env):
    with TestClient(HostedApp()) as c:
        yield c


def rpc(client, method, params=None, *, path=None, headers=None):
    h = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json", **(headers or {})}
    r = client.post(path or f"/s/{SECRET}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, headers=h)
    return r


def call(client, name, args=None):
    r = rpc(client, "tools/call", {"name": name, "arguments": args or {}})
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    text = result["content"][0]["text"]
    return result.get("isError", result.get("is_error", False)), text


def future(hours=2) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat()


# ------------------------------------------------------------------ HTTP surface
def test_health_and_unknown_paths(client) -> None:
    assert client.get("/health").json() == {"ok": True}
    assert client.get("/nope").status_code == 404


def test_mcp_requires_secret(client, monkeypatch) -> None:
    assert rpc(client, "tools/list", path="/s/wrong/mcp").status_code == 404
    assert rpc(client, "tools/list", path="/mcp").status_code == 404  # no bearer
    assert rpc(client, "tools/list", path="/mcp", headers={"Authorization": f"Bearer {SECRET}"}).status_code == 200
    monkeypatch.delenv("MCP_SECRET")
    assert rpc(client, "tools/list").status_code == 503


def test_cron_endpoint_requires_bearer(client) -> None:
    assert client.get("/api/run-due").status_code == 401
    assert client.get("/api/run-due", headers={"Authorization": "Bearer nope"}).status_code == 401
    ok = client.get("/api/run-due", headers={"Authorization": f"Bearer {CRON}"})
    assert ok.status_code == 200 and ok.json()["ran"] == 0


def test_tool_list(client) -> None:
    names = {t["name"] for t in rpc(client, "tools/list").json()["result"]["tools"]}
    assert {"list_accounts", "schedule_reel", "schedule_list", "schedule_cancel", "publish_reel_now", "run_due_now", "check_drive_link"} <= names
    assert not names & {"add_account", "exchange_token", "set_token"}


# ------------------------------------------------------------------ scheduling tools
def test_list_accounts_hides_tokens(client) -> None:
    err, text = call(client, "list_accounts")
    assert not err and "demo" in text and TOKEN not in text


def test_schedule_dry_run_then_confirm(client) -> None:
    args = {"account": "demo", "drive_link": LINK, "caption": "hello #tag", "run_at": future()}
    err, text = call(client, "schedule_reel", args)
    assert not err and json.loads(text)["dry_run"] is True
    assert json.loads(call(client, "schedule_list")[1])["jobs"] == []  # nothing queued yet
    err, text = call(client, "schedule_reel", {**args, "confirm": True})
    job = json.loads(text)["job"]
    assert job["status"] == "pending" and job["account"] == "demo"
    assert FID not in text  # the Drive file id is not echoed back in listings
    assert len(json.loads(call(client, "schedule_list")[1])["jobs"]) == 1


def test_schedule_rejects_bad_times_and_accounts(client) -> None:
    base = {"account": "demo", "drive_link": LINK, "caption": "x"}
    err, text = call(client, "schedule_reel", {**base, "run_at": "2026-12-05T09:00:00"})
    assert err and "timezone" in text
    err, text = call(client, "schedule_reel", {**base, "run_at": "2020-01-01T09:00:00+05:30"})
    assert err and "past" in text
    err, text = call(client, "schedule_reel", {**base, "account": "nobody", "run_at": future()})
    assert err and "Unknown account" in text


def test_cancel_flow(client) -> None:
    _, text = call(client, "schedule_reel", {"account": "demo", "drive_link": LINK, "caption": "x", "run_at": future(), "confirm": True})
    jid = json.loads(text)["job"]["id"]
    assert json.loads(call(client, "schedule_cancel", {"job_id": jid})[1])["dry_run"] is True
    assert json.loads(call(client, "schedule_cancel", {"job_id": jid, "confirm": True})[1])["ok"] is True
    err, text = call(client, "schedule_cancel", {"job_id": jid, "confirm": True})
    assert err and "cancelled" in text


def test_publish_now_is_dry_run_by_default(client, monkeypatch) -> None:
    monkeypatch.setattr(runner, "post_reel", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not post")))
    err, text = call(client, "publish_reel_now", {"account": "demo", "drive_link": LINK, "caption": "x"})
    assert not err and json.loads(text)["dry_run"] is True


# ------------------------------------------------------------------ runner
def make_job(store: JobStore, minutes_ago: int = 1):
    return store.add(account="demo", run_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago), drive_link=LINK, caption="c")


def test_run_due_posts_once(env) -> None:
    store = JobStore()
    job = make_job(store)
    calls = []

    def poster(account, link, caption, feed, thumb, first):
        calls.append((account, caption))
        return {"media_id": "m1"}

    first = runner.run_due(store, poster=poster)
    assert first == [{"id": job.id, "status": "done", "media_id": "m1"}]
    assert runner.run_due(store, poster=poster) == []  # already done: never posts twice
    assert len(calls) == 1
    assert store.get(job.id).result == {"media_id": "m1"}


def test_job_cannot_be_claimed_twice(env) -> None:
    store = JobStore()
    job = make_job(store)
    assert store.claim(job.id) is True
    assert store.claim(job.id) is False


def test_future_jobs_wait(env) -> None:
    store = JobStore()
    store.add(account="demo", run_at=datetime.now(timezone.utc) + timedelta(hours=1), drive_link=LINK, caption="c")
    assert runner.run_due(store, poster=lambda *a: (_ for _ in ()).throw(AssertionError("too early"))) == []


def test_very_late_jobs_are_missed_not_posted(env) -> None:
    store = JobStore()
    job = make_job(store, minutes_ago=60 * 7)  # past the 6 hour limit
    out = runner.run_due(store, poster=lambda *a: (_ for _ in ()).throw(AssertionError("must not post")))
    assert out == [{"id": job.id, "status": "missed"}]
    assert store.get(job.id).status == "missed"


def test_failures_are_recorded_and_scrubbed(env) -> None:
    store = JobStore()
    bad, good = make_job(store, 2), make_job(store, 1)

    def poster(account, link, caption, feed, thumb, first):
        if not poster.n:
            poster.n = 1
            raise ValueError(f"Graph said bad token {TOKEN}")
        return {"media_id": "ok"}

    poster.n = 0
    out = runner.run_due(store, poster=poster)
    assert [o["status"] for o in out] == ["failed", "done"]  # one bad job does not stop the next
    err = store.get(bad.id).error
    assert TOKEN not in err and "redacted" in err
    assert store.get(good.id).status == "done"


# ------------------------------------------------------------------ Drive links
@pytest.mark.parametrize("link", [
    LINK,
    f"https://drive.google.com/open?id={FID}",
    f"https://drive.google.com/uc?export=download&id={FID}",
    FID,
])
def test_drive_file_id_formats(link) -> None:
    assert drive.file_id(link) == FID


def test_drive_rejects_non_file_links() -> None:
    with pytest.raises(drive.DriveError):
        drive.file_id("https://drive.google.com/drive/folders/short")
    with pytest.raises(drive.DriveError):
        drive.file_id("hello")


MP4_HEAD = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 100


def mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def test_check_link_accepts_video(monkeypatch) -> None:
    monkeypatch.undo()  # use the real check_link here
    c = mock_client(lambda req: httpx.Response(206, content=MP4_HEAD, headers={"content-type": "video/mp4", "content-range": "bytes 0-117/2500000"}))
    assert drive.check_link(LINK, client=c) == {"file_id": FID, "ok": True, "size_bytes": 2500000}


def test_check_link_explains_private_files() -> None:
    c = mock_client(lambda req: httpx.Response(200, content=b"<html>Sign in</html>", headers={"content-type": "text/html"}))
    with pytest.raises(drive.DriveError, match="Anyone with the link"):
        drive.check_link(LINK, client=c)


def test_check_link_rejects_non_video() -> None:
    c = mock_client(lambda req: httpx.Response(200, content=b"%PDF-1.4 not a video", headers={"content-type": "application/pdf"}))
    with pytest.raises(drive.DriveError, match="MP4/MOV"):
        drive.check_link(LINK, client=c)


def test_download_writes_file_and_enforces_limit(tmp_path: Path) -> None:
    body = MP4_HEAD + b"x" * 5000
    c = mock_client(lambda req: httpx.Response(200, content=body, headers={"content-type": "video/mp4"}))
    dest = tmp_path / "v.mp4"
    assert drive.download(LINK, dest, max_bytes=10_000, client=c) == len(body)
    assert dest.read_bytes() == body
    with pytest.raises(drive.DriveError, match="larger than"):
        drive.download(LINK, tmp_path / "big.mp4", max_bytes=1000, client=c)


def test_store_times_are_utc_text(env) -> None:
    store = JobStore()
    ist = datetime(2026, 12, 5, 9, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    job = store.add(account="demo", run_at=ist, drive_link=LINK, caption="c")
    assert job.run_at == "2026-12-05T03:30:00Z" == iso(ist)
