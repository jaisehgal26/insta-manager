"""Fetch videos from a Google Drive link that is shared as 'Anyone with the link can view'."""
from __future__ import annotations

import re
from pathlib import Path

import httpx

_ID_PATTERNS = (
    re.compile(r"/file/d/([A-Za-z0-9_-]{20,})"),
    re.compile(r"[?&]id=([A-Za-z0-9_-]{20,})"),
    re.compile(r"^([A-Za-z0-9_-]{25,60})$"),
)


class DriveError(Exception):
    """A problem with a Drive link or download (safe to show to the user)."""


def file_id(link: str) -> str:
    link = link.strip()
    for pat in _ID_PATTERNS:
        m = pat.search(link)
        if m:
            return m.group(1)
    raise DriveError("That doesn't look like a Google Drive file link. Share the video file (not a folder) and paste its link.")


def download_url(fid: str) -> str:
    return f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t"


_NOT_PUBLIC = (
    "Google Drive returned a web page instead of the video. Open the file in Drive, choose Share, and set "
    "'General access' to 'Anyone with the link' (Viewer), then try again."
)


def _looks_like_video(first_bytes: bytes) -> bool:
    # MP4/MOV/M4V files carry an 'ftyp' box right after the 4-byte size
    return b"ftyp" in first_bytes[:16]


def check_link(link: str, *, client: httpx.Client | None = None) -> dict:
    """Cheap pre-check: fetch only the first 64 KB and make sure it is a downloadable video."""
    fid = file_id(link)
    own = client is None
    client = client or httpx.Client(follow_redirects=True, timeout=30.0)
    try:
        r = client.get(download_url(fid), headers={"Range": "bytes=0-65535"})
    except httpx.HTTPError as e:
        raise DriveError(f"Could not reach Google Drive: {type(e).__name__}.") from None
    finally:
        if own:
            client.close()
    if r.status_code not in (200, 206):
        raise DriveError(f"Google Drive answered HTTP {r.status_code}. Check the link and that it is shared with 'Anyone with the link'.")
    if "text/html" in r.headers.get("content-type", ""):
        raise DriveError(_NOT_PUBLIC)
    if not _looks_like_video(r.content):
        raise DriveError("That file doesn't look like an MP4/MOV video.")
    total = r.headers.get("content-range", "").split("/")[-1]
    size = int(total) if total.isdigit() else (len(r.content) if r.status_code == 200 else None)
    return {"file_id": fid, "ok": True, "size_bytes": size}


def download(link: str, dest: Path, *, max_bytes: int, client: httpx.Client | None = None) -> int:
    """Download the video to `dest`. Refuses anything that is not a video or exceeds max_bytes."""
    fid = file_id(link)
    own = client is None
    client = client or httpx.Client(follow_redirects=True, timeout=120.0)
    written = 0
    try:
        with client.stream("GET", download_url(fid)) as r:
            if r.status_code != 200:
                raise DriveError(f"Google Drive answered HTTP {r.status_code} while downloading.")
            if "text/html" in r.headers.get("content-type", ""):
                raise DriveError(_NOT_PUBLIC)
            with dest.open("wb") as f:
                for chunk in r.iter_bytes(1024 * 256):
                    if written == 0 and not _looks_like_video(chunk):
                        raise DriveError("That file doesn't look like an MP4/MOV video.")
                    written += len(chunk)
                    if written > max_bytes:
                        raise DriveError(f"The video is larger than the {max_bytes // (1024 * 1024)} MB limit.")
                    f.write(chunk)
    except httpx.HTTPError as e:
        raise DriveError(f"Download from Google Drive failed: {type(e).__name__}.") from None
    finally:
        if own:
            client.close()
    if written == 0:
        raise DriveError("The downloaded file was empty.")
    return written
