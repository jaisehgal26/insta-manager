"""Posts due jobs. Called by the cron endpoint (and by run_due_now)."""
from __future__ import annotations

import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from insta_manager.api import comments, publishing
from insta_manager.api.client import GraphAPIError, GraphClient

from hosted import drive
from hosted.settings import api_version, load_accounts, max_late_minutes, max_video_bytes, redact
from hosted.store import Job, JobStore, parse_iso


def post_reel(account_alias: str, drive_link: str, caption: str | None, share_to_feed: bool,
              thumb_offset: int | None, first_comment: str | None) -> dict[str, Any]:
    """Download the video from Drive and publish it as a Reel. Returns {'media_id': ...}."""
    accounts = load_accounts()
    acct = accounts.get(account_alias)
    if not acct:
        raise ValueError(f"Unknown account '{account_alias}'.")
    client = GraphClient(api_version=api_version(), access_token=acct.access_token)
    publishing.assert_can_publish(publishing.get_content_publishing_limit(client, acct.ig_user_id))
    tmp = Path(tempfile.gettempdir()) / f"reel-{uuid.uuid4().hex}.mp4"
    try:
        drive.download(drive_link, tmp, max_bytes=max_video_bytes())
        _, media_id = publishing.publish_reel(
            client, acct.ig_user_id, video_path=tmp, caption=caption, share_to_feed=share_to_feed, thumb_offset=thumb_offset
        )
        if first_comment:
            comments.post_comment(client, media_id, first_comment)
        return {"media_id": media_id}
    finally:
        tmp.unlink(missing_ok=True)


def run_job(job: Job, poster: Callable[..., dict[str, Any]] = post_reel) -> dict[str, Any]:
    return poster(job.account, job.drive_link, job.caption, job.share_to_feed, job.thumb_offset, job.first_comment)


def run_due(store: JobStore, now: datetime | None = None, poster: Callable[..., dict[str, Any]] = post_reel) -> list[dict[str, Any]]:
    now = now or datetime.now(timezone.utc)
    results: list[dict[str, Any]] = []
    limit = max_late_minutes()
    for job in store.due(now):
        late_min = (now - parse_iso(job.run_at)).total_seconds() / 60
        if late_min > limit:
            if store.claim(job.id):
                store.finish(job.id, "missed", error=f"Due {late_min:.0f} min ago, past the {limit} min limit, so it was not posted.")
                results.append({"id": job.id, "status": "missed"})
            continue
        if not store.claim(job.id):
            continue  # another runner already took it
        try:
            out = run_job(job, poster)
            store.finish(job.id, "done", result=out)
            results.append({"id": job.id, "status": "done", **out})
        except (GraphAPIError, drive.DriveError, ValueError, OSError) as e:
            msg = redact(f"{type(e).__name__}: {e}")
            store.finish(job.id, "failed", error=msg)
            results.append({"id": job.id, "status": "failed", "error": msg})
        except Exception as e:  # never let one bad job stop the others
            msg = redact(f"{type(e).__name__}: {e}")
            store.finish(job.id, "failed", error=msg)
            results.append({"id": job.id, "status": "failed", "error": msg})
    return results
