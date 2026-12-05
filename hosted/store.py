"""Job queue. Postgres (Neon) in production, SQLite for local runs and tests.

Times are stored as UTC ISO strings ('2026-12-05T03:30:00Z') so they compare correctly as text in both databases.
"""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator

from hosted.settings import env

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    account TEXT NOT NULL,
    run_at TEXT NOT NULL,
    status TEXT NOT NULL,
    drive_link TEXT NOT NULL,
    caption TEXT,
    share_to_feed INTEGER NOT NULL DEFAULT 1,
    thumb_offset INTEGER,
    first_comment TEXT,
    error TEXT,
    result TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT
)
"""

ACCOUNTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS ig_accounts (
    alias TEXT PRIMARY KEY,
    ig_user_id TEXT NOT NULL,
    username TEXT NOT NULL,
    token_enc TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    refreshed_at TEXT NOT NULL,
    created_at TEXT NOT NULL
)
"""

ACCOUNT_COLUMNS = ("alias", "ig_user_id", "username", "token_enc", "expires_at", "refreshed_at", "created_at")

COLUMNS = ("id", "account", "run_at", "status", "drive_link", "caption", "share_to_feed", "thumb_offset",
           "first_comment", "error", "result", "created_at", "started_at")


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso() -> str:
    return iso(datetime.now(timezone.utc))


def parse_iso(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


@dataclass
class Job:
    id: str
    account: str
    run_at: str
    status: str
    drive_link: str
    caption: str | None
    share_to_feed: bool
    thumb_offset: int | None
    first_comment: str | None
    error: str | None
    result: dict[str, Any] | None
    created_at: str
    started_at: str | None

    def public(self) -> dict[str, Any]:
        d = dict(self.__dict__)
        # keep the Drive file id out of casual listings; the link is only needed by the runner
        d["drive_link"] = "…" + self.drive_link[-8:]
        return d


def _row_to_job(row: tuple) -> Job:
    d = dict(zip(COLUMNS, row))
    d["share_to_feed"] = bool(d["share_to_feed"])
    d["result"] = json.loads(d["result"]) if d["result"] else None
    return Job(**d)


class JobStore:
    def __init__(self, database_url: str | None = None) -> None:
        self.url = database_url or env("DATABASE_URL")
        self.pg = bool(self.url and self.url.startswith(("postgres://", "postgresql://")))
        self.sqlite_path = env("HOSTED_SQLITE", os.path.join(os.environ.get("TMPDIR", "/tmp"), "insta_hosted.sqlite"))
        self._init()

    # -- connection plumbing -------------------------------------------------
    @contextmanager
    def _conn(self) -> Iterator[Any]:
        if self.pg:
            import psycopg

            with psycopg.connect(self.url, autocommit=True, connect_timeout=10) as conn:
                yield conn
        else:
            conn = sqlite3.connect(self.sqlite_path, isolation_level=None)
            try:
                yield conn
            finally:
                conn.close()

    def _q(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.pg else sql

    def _exec(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._conn() as conn:
            cur = conn.execute(self._q(sql), args)
            try:
                rows = cur.fetchall()
            except Exception:
                rows = []
            self._last_rowcount = cur.rowcount
            return rows

    def _init(self) -> None:
        self._exec(SCHEMA)
        self._exec(ACCOUNTS_SCHEMA)

    # -- operations ----------------------------------------------------------
    def add(self, *, account: str, run_at: datetime, drive_link: str, caption: str | None, share_to_feed: bool = True,
            thumb_offset: int | None = None, first_comment: str | None = None) -> Job:
        jid = uuid.uuid4().hex[:12]
        self._exec(
            "INSERT INTO jobs (id, account, run_at, status, drive_link, caption, share_to_feed, thumb_offset, first_comment, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (jid, account, iso(run_at), "pending", drive_link, caption, 1 if share_to_feed else 0, thumb_offset, first_comment, now_iso()),
        )
        return self.get(jid)  # type: ignore[return-value]

    def get(self, job_id: str) -> Job | None:
        rows = self._exec(f"SELECT {', '.join(COLUMNS)} FROM jobs WHERE id = ?", (job_id,))
        return _row_to_job(rows[0]) if rows else None

    def list(self, *, status: str | None = None, account: str | None = None) -> list[Job]:
        sql, args = f"SELECT {', '.join(COLUMNS)} FROM jobs WHERE 1=1", []
        if status:
            sql += " AND status = ?"
            args.append(status)
        if account:
            sql += " AND account = ?"
            args.append(account)
        sql += " ORDER BY run_at ASC"
        return [_row_to_job(r) for r in self._exec(sql, tuple(args))]

    def due(self, now: datetime) -> list[Job]:
        rows = self._exec(
            f"SELECT {', '.join(COLUMNS)} FROM jobs WHERE status = 'pending' AND run_at <= ? ORDER BY run_at ASC", (iso(now),)
        )
        return [_row_to_job(r) for r in rows]

    def claim(self, job_id: str) -> bool:
        """Atomically move pending -> running. Only one runner can win, so a job never posts twice."""
        self._exec("UPDATE jobs SET status = 'running', started_at = ? WHERE id = ? AND status = 'pending'", (now_iso(), job_id))
        return self._last_rowcount == 1

    def cancel(self, job_id: str) -> bool:
        self._exec("UPDATE jobs SET status = 'cancelled' WHERE id = ? AND status = 'pending'", (job_id,))
        return self._last_rowcount == 1

    def finish(self, job_id: str, status: str, *, error: str | None = None, result: dict[str, Any] | None = None) -> None:
        self._exec("UPDATE jobs SET status = ?, error = ?, result = ? WHERE id = ?",
                   (status, error, json.dumps(result) if result else None, job_id))

    # -- connected Instagram accounts (tokens arrive already encrypted) -------
    def upsert_account(self, *, alias: str, ig_user_id: str, username: str, token_enc: str, expires_at: str, refreshed_at: str) -> None:
        if self._exec("SELECT alias FROM ig_accounts WHERE alias = ?", (alias,)):
            self._exec("UPDATE ig_accounts SET ig_user_id = ?, username = ?, token_enc = ?, expires_at = ?, refreshed_at = ? WHERE alias = ?",
                       (ig_user_id, username, token_enc, expires_at, refreshed_at, alias))
        else:
            self._exec("INSERT INTO ig_accounts (alias, ig_user_id, username, token_enc, expires_at, refreshed_at, created_at) VALUES (?,?,?,?,?,?,?)",
                       (alias, ig_user_id, username, token_enc, expires_at, refreshed_at, now_iso()))

    def account_rows(self) -> list[dict[str, Any]]:
        rows = self._exec(f"SELECT {', '.join(ACCOUNT_COLUMNS)} FROM ig_accounts ORDER BY alias")
        return [dict(zip(ACCOUNT_COLUMNS, r)) for r in rows]

    def delete_account(self, alias: str) -> bool:
        self._exec("DELETE FROM ig_accounts WHERE alias = ?", (alias,))
        return self._last_rowcount == 1
