"""MCP server for insta-manager.

Exposes the CLI's capabilities (accounts, publishing, comments, insights, local scheduler) as MCP tools
so an AI client can use them without shelling out.

Run it (stdio, for Claude Code / Claude Desktop):
    insta-manager-mcp

Safety model
- Tokens, the App Secret and short-lived user tokens never pass through a tool. `account add`,
  `auth exchange` and `auth login` are deliberately not exposed: run those in your own terminal.
- Anything that changes Instagram (publish, delete, comment, hide) runs as a dry run unless the call
  sets `confirm=true`. The client's own tool-approval prompt is the second gate.
- Local files can only be read from folders listed in INSTA_MANAGER_MCP_ALLOWED_DIRS (os.pathsep
  separated). If it is unset, file uploads are refused.
- Error text is scrubbed of access tokens and the App Secret before it is returned.
"""
from __future__ import annotations

import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NoReturn

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from insta_manager import __version__
from insta_manager.api import comments, insights, publishing
from insta_manager.api.client import GraphAPIError, GraphClient
from insta_manager.auth import check_and_refresh_accounts
from insta_manager.config import Settings, get_settings
from insta_manager.registry import AccountRecord, AccountRegistry
from insta_manager.scheduler.db import SchedulerStore
from insta_manager.scheduler.runner import run_due
from insta_manager.uploaders import get_uploader

# httpx logs full request URLs at INFO, and Graph API calls carry access tokens in the query string.
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

mcp = MCPServer(
    "insta-manager",
    version=__version__,
    instructions=(
        "Manage and publish to the user's own Instagram Business accounts through the official Graph API. "
        "Start with list_accounts to learn the account aliases. Publishing and other changes are dry runs "
        "unless confirm=true, so show the user what will happen and get their go-ahead first. The Graph API "
        "has no native scheduling, so posts go live immediately when confirmed. Never ask the user to paste "
        "tokens or secrets into the chat."
    ),
)

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)
LOCAL = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)

_TOKEN_RE = re.compile(r"EAA[A-Za-z0-9_\-]{8,}")
_VIDEO_EXT = {".mp4", ".mov", ".m4v"}
_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}


# ---------------------------------------------------------------------------------- helpers
def _settings() -> Settings:
    s = get_settings()
    s.ensure_home()
    return s


def _registry() -> AccountRegistry:
    return AccountRegistry(_settings().registry_path())


def _redact(text: str) -> str:
    out = _TOKEN_RE.sub("EAA…[redacted]", text)
    secret = _settings().meta_app_secret
    if secret:
        out = out.replace(secret, "[redacted]")
    return out


def _fail(message: str) -> NoReturn:
    raise ToolError(_redact(message))


def _graph_error(e: GraphAPIError) -> NoReturn:
    detail = f" | detail: {e.body}" if e.body else ""
    _fail(f"Instagram API error: {e}{detail}")


def _client_for(alias: str) -> tuple[AccountRecord, GraphClient, Settings]:
    s = _settings()
    acct = AccountRegistry(s.registry_path()).get(alias)
    if not acct:
        _fail(f"Unknown account '{alias}'. Call list_accounts to see the available aliases.")
    client = GraphClient(api_version=s.insta_manager_api_version, access_token=acct.access_token)
    return acct, client, s


def _allowed_dirs() -> list[Path]:
    raw = os.environ.get("INSTA_MANAGER_MCP_ALLOWED_DIRS", "")
    return [Path(p).expanduser().resolve() for p in raw.split(os.pathsep) if p.strip()]


def _safe_file(path: str) -> Path:
    """Resolve a local media path and require it to sit inside an allowed folder."""
    dirs = _allowed_dirs()
    if not dirs:
        _fail("Local file access is off. Set INSTA_MANAGER_MCP_ALLOWED_DIRS to the folder(s) that hold your media.")
    p = Path(path).expanduser().resolve()
    if not any(p == d or d in p.parents for d in dirs):
        _fail(f"'{p.name}' is outside the allowed folders. Allowed: {', '.join(str(d) for d in dirs)}")
    if not p.is_file():
        _fail(f"File not found: {p.name}")
    return p


def _preflight(client: GraphClient, ig_user_id: str) -> None:
    limit = publishing.get_content_publishing_limit(client, ig_user_id)
    try:
        publishing.assert_can_publish(limit)
    except GraphAPIError as e:
        _graph_error(e)


def _preview(kind: str, **fields: Any) -> dict[str, Any]:
    return {"dry_run": True, "type": kind, **fields, "note": "Nothing was posted. Call again with confirm=true to go ahead."}


def _first_comment(client: GraphClient, media_id: str, text: str | None) -> dict[str, Any] | None:
    return comments.post_comment(client, media_id, text) if text else None


# ---------------------------------------------------------------------------------- accounts
@mcp.tool(annotations=READ)
def list_accounts() -> dict[str, Any]:
    """List the linked Instagram accounts (alias, ig_user_id, page). Access tokens are redacted."""
    return {"accounts": _registry().redacted_list()}


@mcp.tool(annotations=WRITE)
def check_tokens() -> dict[str, Any]:
    """Check each stored Page token and refresh it where Meta allows. Needs META_APP_ID/META_APP_SECRET in .env."""
    s = _settings()
    if not s.meta_app_id or not s.meta_app_secret:
        _fail("META_APP_ID and META_APP_SECRET must be set in the insta-manager .env file.")
    report = check_and_refresh_accounts(
        _registry(), app_id=s.meta_app_id, app_secret=s.meta_app_secret, api_version=s.insta_manager_api_version
    )
    return {"accounts": report}


@mcp.tool(annotations=DESTRUCTIVE)
def remove_account(alias: str, confirm: bool = False) -> dict[str, Any]:
    """Remove a linked account from the local registry (does not touch Instagram)."""
    if not _registry().get(alias):
        _fail(f"Unknown account '{alias}'.")
    if not confirm:
        return _preview("remove_account", alias=alias)
    _registry().remove(alias)
    return {"ok": True, "removed": alias}


# ---------------------------------------------------------------------------------- publishing
@mcp.tool(annotations=READ)
def publishing_limit(account: str) -> dict[str, Any]:
    """How many posts the account has used in the rolling 24 hours, and the daily cap."""
    acct, client, _ = _client_for(account)
    try:
        return publishing.get_content_publishing_limit(client, acct.ig_user_id)
    except GraphAPIError as e:
        _graph_error(e)
    return {}


@mcp.tool(annotations=READ)
def container_status(account: str, container_id: str) -> dict[str, Any]:
    """Processing status of a media container (IN_PROGRESS, FINISHED, ERROR, EXPIRED)."""
    _, client, _ = _client_for(account)
    try:
        return publishing.get_container_status(client, container_id)
    except GraphAPIError as e:
        _graph_error(e)
    return {}


@mcp.tool(annotations=WRITE)
def publish_reel(
    account: str,
    video_file: str,
    caption: str | None = None,
    share_to_feed: bool = True,
    cover_url: str | None = None,
    thumb_offset: int | None = None,
    first_comment: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Publish a Reel from a local video file (3 s to 15 min). thumb_offset is the cover frame in milliseconds.
    Dry run unless confirm=true."""
    acct, client, _ = _client_for(account)
    video = _safe_file(video_file)
    if video.suffix.lower() not in _VIDEO_EXT:
        _fail("A Reel needs a video file (.mp4, .mov or .m4v).")
    if not confirm:
        return _preview("reel", account=account, video_file=video.name, caption=caption, share_to_feed=share_to_feed, thumb_offset=thumb_offset)
    try:
        _preflight(client, acct.ig_user_id)
        _, mid = publishing.publish_reel(
            client, acct.ig_user_id, video_path=video, caption=caption, share_to_feed=share_to_feed,
            cover_url=cover_url, thumb_offset=thumb_offset,
        )
        _first_comment(client, mid, first_comment)
    except GraphAPIError as e:
        _graph_error(e)
    return {"ok": True, "media_id": mid}


@mcp.tool(annotations=WRITE)
def publish_image(
    account: str,
    image_url: str | None = None,
    image_file: str | None = None,
    caption: str | None = None,
    alt_text: str | None = None,
    location_id: str | None = None,
    first_comment: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Publish a feed photo from a public https image_url or a local image_file. Dry run unless confirm=true."""
    acct, client, s = _client_for(account)
    if not image_url and not image_file:
        _fail("Provide image_url or image_file.")
    local = _safe_file(image_file) if image_file else None
    if not confirm:
        return _preview("image", account=account, image_url=image_url, image_file=local.name if local else None, caption=caption)
    try:
        _preflight(client, acct.ig_user_id)
        url = image_url or get_uploader(s).upload(local)  # type: ignore[arg-type]
        _, mid = publishing.publish_single_image(
            client, acct.ig_user_id, image_url=url, caption=caption, alt_text=alt_text, location_id=location_id
        )
        _first_comment(client, mid, first_comment)
    except GraphAPIError as e:
        _graph_error(e)
    return {"ok": True, "media_id": mid}


@mcp.tool(annotations=WRITE)
def publish_story(
    account: str,
    image_url: str | None = None,
    image_file: str | None = None,
    video_file: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Publish a Story (image or video up to 60 s). Dry run unless confirm=true."""
    acct, client, s = _client_for(account)
    if not (image_url or image_file or video_file):
        _fail("Provide image_url, image_file or video_file.")
    image = _safe_file(image_file) if image_file else None
    video = _safe_file(video_file) if video_file else None
    if not confirm:
        return _preview("story", account=account, image_url=image_url,
                        image_file=image.name if image else None, video_file=video.name if video else None)
    try:
        _preflight(client, acct.ig_user_id)
        if video:
            _, mid = publishing.publish_story_video(client, acct.ig_user_id, video_path=video)
        else:
            url = image_url or get_uploader(s).upload(image)  # type: ignore[arg-type]
            _, mid = publishing.publish_story_image(client, acct.ig_user_id, image_url=url)
    except GraphAPIError as e:
        _graph_error(e)
    return {"ok": True, "media_id": mid}


@mcp.tool(annotations=WRITE)
def publish_carousel(
    account: str,
    items: list[str],
    caption: str | None = None,
    location_id: str | None = None,
    first_comment: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Publish a carousel of 2 to 10 local images/videos (Reels cannot be carousel items). Dry run unless confirm=true."""
    acct, client, s = _client_for(account)
    if not 2 <= len(items) <= 10:
        _fail("A carousel needs 2 to 10 items.")
    paths = [_safe_file(p) for p in items]
    for p in paths:
        if p.suffix.lower() not in _VIDEO_EXT | _IMAGE_EXT:
            _fail(f"Unsupported carousel item: {p.name}")
    if not confirm:
        return _preview("carousel", account=account, items=[p.name for p in paths], caption=caption)
    children: list[str] = []
    try:
        _preflight(client, acct.ig_user_id)
        for p in paths:
            if p.suffix.lower() in _VIDEO_EXT:
                children.append(publishing.create_carousel_child_video(client, acct.ig_user_id, video_path=p))
            else:
                url = get_uploader(s).upload(p)
                children.append(publishing.create_carousel_child_image(client, acct.ig_user_id, image_url=url))
        _, mid = publishing.publish_carousel(
            client, acct.ig_user_id, children_ids=children, caption=caption, location_id=location_id
        )
        _first_comment(client, mid, first_comment)
    except GraphAPIError as e:
        _graph_error(e)
    return {"ok": True, "media_id": mid, "children": children}


@mcp.tool(annotations=DESTRUCTIVE)
def delete_media(account: str, media_id: str, confirm: bool = False) -> dict[str, Any]:
    """Permanently delete a published post. Dry run unless confirm=true."""
    _, client, _ = _client_for(account)
    if not confirm:
        return _preview("delete_media", account=account, media_id=media_id)
    try:
        return publishing.delete_media(client, media_id)
    except GraphAPIError as e:
        _graph_error(e)
    return {}


# ---------------------------------------------------------------------------------- comments
@mcp.tool(annotations=READ)
def list_comments(account: str, media_id: str, limit: int = 50) -> dict[str, Any]:
    """List comments on a post."""
    _, client, _ = _client_for(account)
    try:
        return comments.list_comments(client, media_id, limit=limit)
    except GraphAPIError as e:
        _graph_error(e)
    return {}


@mcp.tool(annotations=WRITE)
def add_comment(account: str, media_id: str, message: str, confirm: bool = False) -> dict[str, Any]:
    """Post a comment on one of the account's posts. Dry run unless confirm=true."""
    _, client, _ = _client_for(account)
    if not confirm:
        return _preview("comment", account=account, media_id=media_id, message=message)
    try:
        return comments.post_comment(client, media_id, message)
    except GraphAPIError as e:
        _graph_error(e)
    return {}


@mcp.tool(annotations=WRITE)
def reply_to_comment(account: str, comment_id: str, message: str, confirm: bool = False) -> dict[str, Any]:
    """Reply to a comment. Dry run unless confirm=true."""
    _, client, _ = _client_for(account)
    if not confirm:
        return _preview("reply", account=account, comment_id=comment_id, message=message)
    try:
        return comments.reply_to_comment(client, comment_id, message)
    except GraphAPIError as e:
        _graph_error(e)
    return {}


@mcp.tool(annotations=WRITE)
def hide_comment(account: str, comment_id: str, hide: bool = True, confirm: bool = False) -> dict[str, Any]:
    """Hide (hide=true) or unhide (hide=false) a comment. Dry run unless confirm=true."""
    _, client, _ = _client_for(account)
    if not confirm:
        return _preview("hide_comment" if hide else "unhide_comment", account=account, comment_id=comment_id)
    try:
        return comments.hide_comment(client, comment_id, hide=hide)
    except GraphAPIError as e:
        _graph_error(e)
    return {}


@mcp.tool(annotations=DESTRUCTIVE)
def delete_comment(account: str, comment_id: str, confirm: bool = False) -> dict[str, Any]:
    """Delete a comment. Dry run unless confirm=true."""
    _, client, _ = _client_for(account)
    if not confirm:
        return _preview("delete_comment", account=account, comment_id=comment_id)
    try:
        return comments.delete_comment(client, comment_id)
    except GraphAPIError as e:
        _graph_error(e)
    return {}


@mcp.tool(annotations=WRITE)
def set_comments_enabled(account: str, media_id: str, enabled: bool, confirm: bool = False) -> dict[str, Any]:
    """Turn commenting on or off for a post. Dry run unless confirm=true."""
    _, client, _ = _client_for(account)
    if not confirm:
        return _preview("set_comments_enabled", account=account, media_id=media_id, enabled=enabled)
    try:
        return comments.set_comments_enabled(client, media_id, enabled=enabled)
    except GraphAPIError as e:
        _graph_error(e)
    return {}


# ---------------------------------------------------------------------------------- insights
@mcp.tool(annotations=READ)
def account_insights(account: str, metrics: list[str] | None = None, period: str = "day") -> dict[str, Any]:
    """Account-level insights (reach, views, etc.). Leave metrics empty for the defaults."""
    acct, client, _ = _client_for(account)
    try:
        return insights.account_insights(client, acct.ig_user_id, metrics=metrics, period=period)
    except GraphAPIError as e:
        _graph_error(e)
    return {}


@mcp.tool(annotations=READ)
def media_insights(account: str, media_id: str, metrics: list[str] | None = None) -> dict[str, Any]:
    """Insights for one post or Reel."""
    _, client, _ = _client_for(account)
    try:
        return insights.media_insights(client, media_id, metrics=metrics)
    except GraphAPIError as e:
        _graph_error(e)
    return {}


# ---------------------------------------------------------------------------------- scheduler (local queue)
@mcp.tool(annotations=LOCAL)
def schedule_add(account: str, run_at: str, job_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Queue a post in the LOCAL scheduler (it only posts while `insta-manager schedule daemon` or schedule_run_due
    runs; Instagram itself does not hold the post). job_type is 'image' or 'reel'. run_at is ISO 8601 (UTC
    recommended). Payload paths must be inside the allowed folders."""
    if not _registry().get(account):
        _fail(f"Unknown account '{account}'.")
    if job_type not in {"image", "reel"}:
        _fail("job_type must be 'image' or 'reel'.")
    try:
        when = datetime.fromisoformat(run_at.replace("Z", "+00:00"))
    except ValueError as e:
        _fail(f"Invalid run_at: {e}")
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    clean = dict(payload)
    for key in ("video_path", "image_path"):
        if clean.get(key):
            clean[key] = str(_safe_file(str(clean[key])))
    job = SchedulerStore(_settings().scheduler_db_path()).add_job(account_alias=account, run_at=when, job_type=job_type, payload=clean)
    return {"ok": True, "job": job.__dict__}


@mcp.tool(annotations=READ)
def schedule_list(account: str | None = None, status: str | None = None) -> dict[str, Any]:
    """List jobs in the local scheduler queue (status: pending, running, done, failed)."""
    jobs = SchedulerStore(_settings().scheduler_db_path()).list_jobs(status=status, account=account)
    return {"jobs": [j.__dict__ for j in jobs]}


@mcp.tool(annotations=WRITE)
def schedule_run_due(confirm: bool = False) -> dict[str, Any]:
    """Run every queued job that is due now. Without confirm=true it only shows what would run."""
    s = _settings()
    store = SchedulerStore(s.scheduler_db_path())
    if not confirm:
        return _preview("run_due", due=[{"id": j.id, "account": j.account_alias, "run_at": j.run_at, "type": j.job_type} for j in store.due_jobs()])
    return {"results": run_due(store, registry=_registry(), settings=s, dry_run=False)}


# ---------------------------------------------------------------------------------- entry point
def main() -> None:
    transport = "stdio"
    if "--transport" in sys.argv:
        transport = sys.argv[sys.argv.index("--transport") + 1]
    mcp.run(transport=transport)  # type: ignore[arg-type]


if __name__ == "__main__":
    main()
