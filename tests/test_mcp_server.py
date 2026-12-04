import asyncio
from pathlib import Path

import pytest

pytest.importorskip("mcp")

from insta_manager import mcp_server as srv  # noqa: E402
from insta_manager.api.client import GraphAPIError  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from insta_manager.registry import AccountRecord, AccountRegistry  # noqa: E402

TOKEN = "EAAabcdefghijklmnop12345"


@pytest.fixture
def env(monkeypatch, tmp_path: Path):
    home = tmp_path / "home"
    media = tmp_path / "media"
    home.mkdir()
    media.mkdir()
    monkeypatch.setenv("INSTA_MANAGER_HOME", str(home))
    monkeypatch.setenv("INSTA_MANAGER_MCP_ALLOWED_DIRS", str(media))
    monkeypatch.delenv("META_APP_SECRET", raising=False)
    AccountRegistry(home / "accounts.json").upsert(
        AccountRecord(alias="demo", ig_user_id="1", page_id="2", access_token=TOKEN)
    )
    video = media / "r.mp4"
    video.write_bytes(b"not really a video")
    return {"home": home, "media": media, "video": video}


def test_expected_tools_and_no_secret_tools() -> None:
    names = {t.name for t in asyncio.run(srv.mcp.list_tools())}
    for wanted in ("list_accounts", "publish_reel", "publish_image", "publish_story", "publish_carousel",
                   "delete_media", "add_comment", "account_insights", "schedule_add", "schedule_run_due"):
        assert wanted in names
    # token-handling commands must never be exposed
    assert not names & {"account_add", "auth_exchange", "auth_login", "add_account", "exchange_token"}


def test_list_accounts_redacts_token(env) -> None:
    out = srv.list_accounts()
    assert out["accounts"][0]["alias"] == "demo"
    assert TOKEN not in str(out)


def test_unknown_account(env) -> None:
    with pytest.raises(ToolError, match="Unknown account"):
        srv.publishing_limit("nope")


def test_publish_reel_is_dry_run_by_default(env, monkeypatch) -> None:
    def boom(*a, **k):
        raise AssertionError("must not call the Instagram API without confirm")

    monkeypatch.setattr(srv.publishing, "publish_reel", boom)
    monkeypatch.setattr(srv.publishing, "get_content_publishing_limit", boom)
    out = srv.publish_reel("demo", str(env["video"]), caption="hi")
    assert out["dry_run"] is True and out["type"] == "reel"


def test_publish_reel_confirm_posts_and_comments(env, monkeypatch) -> None:
    calls = {}
    monkeypatch.setattr(srv, "_preflight", lambda client, ig: None)
    monkeypatch.setattr(srv.publishing, "publish_reel", lambda client, ig, **kw: ("cid", "m1"))
    monkeypatch.setattr(srv.comments, "post_comment", lambda client, mid, text: calls.setdefault("c", (mid, text)))
    out = srv.publish_reel("demo", str(env["video"]), caption="hi", first_comment="link in bio", confirm=True)
    assert out == {"ok": True, "media_id": "m1"}
    assert calls["c"] == ("m1", "link in bio")


def test_files_refused_when_no_allowed_dirs(env, monkeypatch) -> None:
    monkeypatch.delenv("INSTA_MANAGER_MCP_ALLOWED_DIRS")
    with pytest.raises(ToolError, match="Local file access is off"):
        srv.publish_reel("demo", str(env["video"]))


def test_file_outside_allowed_dir_refused(env, tmp_path: Path) -> None:
    outside = tmp_path / "secret.mp4"
    outside.write_bytes(b"x")
    with pytest.raises(ToolError, match="outside the allowed folders"):
        srv.publish_reel("demo", str(outside))
    # path traversal out of the allowed folder
    with pytest.raises(ToolError, match="outside the allowed folders"):
        srv.publish_reel("demo", str(env["media"] / ".." / "secret.mp4"))


def test_reel_needs_video_extension(env) -> None:
    img = env["media"] / "p.png"
    img.write_bytes(b"x")
    with pytest.raises(ToolError, match="needs a video file"):
        srv.publish_reel("demo", str(img))


def test_api_errors_are_scrubbed_of_tokens(env, monkeypatch) -> None:
    monkeypatch.setattr(srv, "_preflight", lambda client, ig: None)

    def fail(*a, **k):
        raise GraphAPIError(f"Invalid OAuth access token {TOKEN}", status=400, body={"token": TOKEN})

    monkeypatch.setattr(srv.publishing, "publish_reel", fail)
    with pytest.raises(ToolError) as e:
        srv.publish_reel("demo", str(env["video"]), confirm=True)
    assert TOKEN not in str(e.value)
    assert "redacted" in str(e.value)


def test_destructive_tools_need_confirm(env, monkeypatch) -> None:
    def boom(*a, **k):
        raise AssertionError("must not run without confirm")

    monkeypatch.setattr(srv.publishing, "delete_media", boom)
    monkeypatch.setattr(srv.comments, "delete_comment", boom)
    assert srv.delete_media("demo", "123")["dry_run"] is True
    assert srv.delete_comment("demo", "456")["dry_run"] is True
    assert srv.remove_account("demo")["dry_run"] is True
    assert AccountRegistry(env["home"] / "accounts.json").get("demo") is not None


def test_carousel_item_count_and_dry_run(env) -> None:
    with pytest.raises(ToolError, match="2 to 10"):
        srv.publish_carousel("demo", [str(env["video"])])
    second = env["media"] / "b.mp4"
    second.write_bytes(b"x")
    out = srv.publish_carousel("demo", [str(env["video"]), str(second)])
    assert out["dry_run"] is True and len(out["items"]) == 2


def test_schedule_roundtrip_and_path_guard(env, tmp_path: Path) -> None:
    out = srv.schedule_add("demo", "2026-12-04T09:00:00+05:30", "reel", {"video_path": str(env["video"]), "caption": "x"})
    assert out["ok"] is True
    assert out["job"]["run_at"].startswith("2026-12-04T03:30:00")
    assert len(srv.schedule_list(account="demo")["jobs"]) == 1
    other = tmp_path / "other.mp4"
    other.write_bytes(b"x")
    with pytest.raises(ToolError, match="outside the allowed folders"):
        srv.schedule_add("demo", "2026-12-04T09:00:00Z", "reel", {"video_path": str(other)})
    with pytest.raises(ToolError, match="job_type"):
        srv.schedule_add("demo", "2026-12-04T09:00:00Z", "story", {})


def test_run_due_dry_run_lists_only(env, monkeypatch) -> None:
    srv.schedule_add("demo", "2020-01-01T00:00:00Z", "reel", {"video_path": str(env["video"])})
    monkeypatch.setattr(srv, "run_due", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not run")))
    out = srv.schedule_run_due()
    assert out["dry_run"] is True and len(out["due"]) == 1
