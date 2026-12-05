"""The MCP tools exposed by the hosted server (what Claude sees)."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from insta_manager.api import comments, insights, publishing
from insta_manager.api.client import GraphAPIError
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from hosted import connect, drive, runner
from hosted.settings import ConfigError, fail, load_accounts, make_client, max_video_bytes
from hosted.store import JobStore, iso

mcp = MCPServer(
    "insta-manager-hosted",
    version="0.1.0",
    instructions=(
        "Schedule and publish Reels to the user's own Instagram Business accounts. The video must be a Google Drive "
        "file link shared as 'Anyone with the link'. Use list_accounts first. schedule_reel and publish_reel_now are "
        "dry runs unless confirm=true: show the user the account, time and caption and get their go-ahead before "
        "confirming. Times need a timezone offset (India is +05:30). Posts go out within the cron window after their "
        "time, so do not promise exact-second posting. Never ask the user to paste tokens or secrets into the chat."
    ),
)

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

_store: JobStore | None = None


def store() -> JobStore:
    global _store
    if _store is None:
        _store = JobStore()
    return _store


def reset_store() -> None:  # used by tests
    global _store
    _store = None


def _account(alias: str):
    try:
        accounts = load_accounts()
    except ConfigError as e:
        fail(str(e))
    acct = accounts.get(alias)
    if not acct:
        fail(f"Unknown account '{alias}'. Call list_accounts to see the aliases: {', '.join(accounts) or 'none configured'}.")
    return acct


def _client(alias: str) -> tuple[Any, Any]:
    acct = _account(alias)
    return acct, make_client(acct)


def _graph(e: GraphAPIError):
    detail = f" | detail: {e.body}" if e.body else ""
    fail(f"Instagram API error: {e}{detail}")


def _check_drive(link: str) -> dict[str, Any]:
    try:
        info = drive.check_link(link)
    except drive.DriveError as e:
        fail(str(e))
    if info.get("size_bytes") and info["size_bytes"] > max_video_bytes():
        fail(f"The video is larger than the {max_video_bytes() // (1024 * 1024)} MB limit.")
    return info


def _parse_when(run_at: str) -> datetime:
    try:
        when = datetime.fromisoformat(run_at.strip().replace("Z", "+00:00"))
    except ValueError:
        fail("run_at must be an ISO 8601 time with a timezone offset, for example 2026-12-05T09:00:00+05:30.")
    if when.tzinfo is None:
        fail("run_at needs a timezone offset, for example 2026-12-05T09:00:00+05:30 (India time is +05:30).")
    return when


# ----------------------------------------------------------------------------- read tools
@mcp.tool(annotations=READ)
def list_accounts() -> dict[str, Any]:
    """The Instagram accounts this server can post to (alias, ig_user_id). Tokens are never shown."""
    try:
        accounts = load_accounts()
    except ConfigError as e:
        fail(str(e))
    return {"accounts": [{"alias": a.alias, "ig_user_id": a.ig_user_id, "page_id": a.page_id, "login": a.host, "source": a.source}
                         for a in accounts.values()]}


@mcp.tool(annotations=READ)
def connect_instagram_link() -> dict[str, Any]:
    """A link the account owner opens to connect their Instagram account (Instagram Login, no Facebook Page).
    The link contains a secret, so only share it with the person connecting. The account must be Business or Creator."""
    try:
        return {"url": connect.connect_url(), "note": "Open this link, approve on Instagram, then call list_accounts."}
    except ConfigError as e:
        fail(str(e))


@mcp.tool(annotations=DESTRUCTIVE)
def disconnect_account(alias: str, confirm: bool = False) -> dict[str, Any]:
    """Remove an account that was connected through the connect link (its stored token is deleted).
    Accounts configured in the server environment cannot be removed here. Dry run unless confirm=true."""
    acct = _account(alias)
    if acct.source != "connected":
        fail("That account comes from the server configuration, not the connect link, so it cannot be removed here.")
    if not confirm:
        return {"dry_run": True, "account": alias, "note": "Not removed. Call again with confirm=true."}
    return {"ok": store().delete_account(alias), "account": alias}


@mcp.tool(annotations=READ)
def publishing_limit(account: str) -> dict[str, Any]:
    """Posts used in the rolling 24 hours versus the daily cap."""
    acct, client = _client(account)
    try:
        return publishing.get_content_publishing_limit(client, acct.ig_user_id)
    except GraphAPIError as e:
        _graph(e)


@mcp.tool(annotations=READ)
def check_drive_link(drive_link: str) -> dict[str, Any]:
    """Check that a Google Drive link is a public MP4/MOV video this server can download."""
    info = _check_drive(drive_link)
    return {**info, "message": "This video can be downloaded."}


@mcp.tool(annotations=READ)
def account_insights(account: str, metrics: list[str] | None = None, period: str = "day") -> dict[str, Any]:
    """Account-level insights. Leave metrics empty for the defaults."""
    acct, client = _client(account)
    try:
        return insights.account_insights(client, acct.ig_user_id, metrics=metrics, period=period)
    except GraphAPIError as e:
        _graph(e)


@mcp.tool(annotations=READ)
def media_insights(account: str, media_id: str, metrics: list[str] | None = None) -> dict[str, Any]:
    """Insights for one post or Reel."""
    _, client = _client(account)
    try:
        return insights.media_insights(client, media_id, metrics=metrics)
    except GraphAPIError as e:
        _graph(e)


@mcp.tool(annotations=READ)
def list_comments(account: str, media_id: str, limit: int = 50) -> dict[str, Any]:
    """Comments on a post."""
    _, client = _client(account)
    try:
        return comments.list_comments(client, media_id, limit=limit)
    except GraphAPIError as e:
        _graph(e)


# ----------------------------------------------------------------------------- scheduling
@mcp.tool(annotations=WRITE)
def schedule_reel(
    account: str,
    drive_link: str,
    caption: str,
    run_at: str,
    share_to_feed: bool = True,
    thumb_offset: int | None = 4000,
    first_comment: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Queue a Reel to be posted at run_at (ISO 8601 with offset, e.g. 2026-12-05T09:00:00+05:30). The video is a Google
    Drive link shared as 'Anyone with the link'. thumb_offset is the cover frame in ms. Dry run unless confirm=true."""
    _account(account)
    when = _parse_when(run_at)
    if when <= datetime.now(timezone.utc):
        fail("That time is in the past. Pick a future time.")
    info = _check_drive(drive_link)
    preview = {"account": account, "run_at_utc": iso(when), "caption": caption, "share_to_feed": share_to_feed,
               "thumb_offset": thumb_offset, "video": {"ok": True, "size_bytes": info.get("size_bytes")}}
    if not confirm:
        return {"dry_run": True, **preview, "note": "Nothing was queued. Call again with confirm=true to schedule it."}
    job = store().add(account=account, run_at=when, drive_link=drive_link, caption=caption, share_to_feed=share_to_feed,
                      thumb_offset=thumb_offset, first_comment=first_comment)
    return {"ok": True, "job": job.public(), "note": "Queued. It posts when the next cron run after run_at fires."}


@mcp.tool(annotations=READ)
def schedule_list(status: str | None = None, account: str | None = None) -> dict[str, Any]:
    """Queued jobs (status: pending, running, done, failed, missed, cancelled), soonest first."""
    return {"jobs": [j.public() for j in store().list(status=status, account=account)]}


@mcp.tool(annotations=DESTRUCTIVE)
def schedule_cancel(job_id: str, confirm: bool = False) -> dict[str, Any]:
    """Cancel a pending job. Dry run unless confirm=true."""
    job = store().get(job_id)
    if not job:
        fail(f"No job with id '{job_id}'.")
    if job.status != "pending":
        fail(f"Only pending jobs can be cancelled. This one is '{job.status}'.")
    if not confirm:
        return {"dry_run": True, "job": job.public(), "note": "Not cancelled. Call again with confirm=true."}
    return {"ok": store().cancel(job_id), "job_id": job_id}


@mcp.tool(annotations=WRITE)
def publish_reel_now(
    account: str,
    drive_link: str,
    caption: str,
    share_to_feed: bool = True,
    thumb_offset: int | None = 4000,
    first_comment: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Post a Reel right now from a Google Drive link. Dry run unless confirm=true."""
    _account(account)
    info = _check_drive(drive_link)
    if not confirm:
        return {"dry_run": True, "account": account, "caption": caption, "video": {"ok": True, "size_bytes": info.get("size_bytes")},
                "note": "Nothing was posted. Call again with confirm=true to publish now."}
    try:
        return {"ok": True, **runner.post_reel(account, drive_link, caption, share_to_feed, thumb_offset, first_comment)}
    except (GraphAPIError, drive.DriveError, ValueError) as e:
        fail(f"{type(e).__name__}: {e}")


@mcp.tool(annotations=WRITE)
def run_due_now(confirm: bool = False) -> dict[str, Any]:
    """Post every job that is due right now (the cron does this automatically). Dry run unless confirm=true."""
    due = store().due(datetime.now(timezone.utc))
    if not confirm:
        return {"dry_run": True, "due": [j.public() for j in due], "note": "Nothing was posted. Call again with confirm=true."}
    return {"results": runner.run_due(store())}
