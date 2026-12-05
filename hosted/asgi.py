"""ASGI app for Vercel: the MCP endpoint (behind a secret), the cron endpoint, and a health check.

  /s/<MCP_SECRET>/mcp     MCP over streamable HTTP (stateless). Also /mcp with 'Authorization: Bearer <MCP_SECRET>'.
  /api/run-due            called by Vercel Cron with 'Authorization: Bearer <CRON_SECRET>'; posts due jobs.
  /s/<MCP_SECRET>/connect redirects to the Instagram consent screen; /connect/callback finishes it.
  /health                 liveness check (no secrets, no data).
"""
from __future__ import annotations

import asyncio
import hmac
import html
import json
from urllib.parse import parse_qs
from typing import Any

from mcp.server.transport_security import TransportSecuritySettings

from hosted import connect, runner, tools
from hosted.settings import ConfigError, env, redact


def _same(a: str, b: str | None) -> bool:
    return bool(b) and hmac.compare_digest(a.encode(), b.encode())  # type: ignore[arg-type]


async def _json(send, status: int, body: dict[str, Any]) -> None:
    data = json.dumps(body).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())]})
    await send({"type": "http.response.body", "body": data})


async def _html(send, status: int, title: str, message: str) -> None:
    page = (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{html.escape(title)}</title><body style='font-family:system-ui;max-width:32rem;margin:4rem auto;padding:0 1rem'>"
            f"<h1>{html.escape(title)}</h1><p>{html.escape(message)}</p>").encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"text/html; charset=utf-8"), (b"content-length", str(len(page)).encode()),
                            (b"cache-control", b"no-store"), (b"referrer-policy", b"no-referrer")]})
    await send({"type": "http.response.body", "body": page})


async def _redirect(send, url: str) -> None:
    await send({"type": "http.response.start", "status": 302,
                "headers": [(b"location", url.encode()), (b"content-length", b"0"), (b"cache-control", b"no-store")]})
    await send({"type": "http.response.body", "body": b""})


def _bearer(scope) -> str:
    for k, v in scope.get("headers", []):
        if k == b"authorization":
            val = v.decode("latin-1")
            return val[7:] if val.lower().startswith("bearer ") else ""
    return ""


class HostedApp:
    def __init__(self) -> None:
        # DNS-rebinding protection is for localhost servers; this one sits behind Vercel and a secret.
        self.mcp_app = tools.mcp.streamable_http_app(
            stateless_http=True,
            json_response=True,
            streamable_http_path="/mcp",
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        self._task: asyncio.Task | None = None
        self._ready = asyncio.Event()
        self._stop = asyncio.Event()
        self._lock = asyncio.Lock()

    async def _run_manager(self) -> None:
        """Own the MCP session manager's task group in one long-lived task (anyio scopes must exit where they started)."""
        async with self.mcp_app.router.lifespan_context(self.mcp_app):
            self._ready.set()
            await self._stop.wait()

    async def _ensure_started(self) -> None:
        """Some serverless runtimes never send ASGI lifespan events; start the MCP session manager lazily."""
        if self._ready.is_set():
            return
        async with self._lock:
            if self._task is None:
                self._task = asyncio.create_task(self._run_manager())
            await self._ready.wait()

    async def _shutdown(self) -> None:
        self._stop.set()
        if self._task is not None:
            await self._task

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    await self._shutdown()
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        path: str = scope["path"]

        if path == "/health":
            return await _json(send, 200, {"ok": True})

        if path == "/api/run-due":
            if not _same(_bearer(scope), env("CRON_SECRET")):
                return await _json(send, 401, {"error": "unauthorized"})
            try:
                results = await asyncio.to_thread(lambda: runner.run_due(tools.store()))
            except Exception as e:  # never leak details
                return await _json(send, 500, {"error": redact(f"{type(e).__name__}: {e}")})
            try:
                refreshed = await asyncio.to_thread(lambda: connect.refresh_due(tools.store()))
            except Exception:
                refreshed = []
            return await _json(send, 200, {"ran": len(results), "results": results, "refreshed": refreshed})

        if path == "/connect/callback":
            q = {k: v[0] for k, v in parse_qs(scope.get("query_string", b"").decode()).items()}
            if q.get("error") or not q.get("code") or not connect.check_state(q.get("state", "")):
                return await _html(send, 400, "Not connected", "The connection was cancelled or the link expired. Ask for a new connect link and try again.")
            try:
                alias = await asyncio.to_thread(lambda: connect.complete_connection(q["code"]))
            except (connect.ConnectError, ConfigError) as e:
                return await _html(send, 400, "Not connected", redact(str(e)))
            except Exception:
                return await _html(send, 500, "Not connected", "Something went wrong while connecting. Nothing was saved.")
            return await _html(send, 200, "Connected", f"The Instagram account '{alias}' is connected. You can close this page.")

        secret = env("MCP_SECRET")
        if not secret:
            return await _json(send, 503, {"error": "server is not configured"})
        prefix = f"/s/{secret}"
        authorised = False
        if path == f"{prefix}/connect":
            try:
                return await _redirect(send, connect.authorize_url(connect.make_state()))
            except ConfigError as e:
                return await _json(send, 503, {"error": str(e)})
        if path == f"{prefix}/mcp" or path == f"{prefix}/mcp/":
            authorised = True
        elif path in ("/mcp", "/mcp/") and _same(_bearer(scope), secret):
            authorised = True
        if not authorised:
            return await _json(send, 404, {"error": "not found"})
        await self._ensure_started()
        scope = dict(scope, path="/mcp", raw_path=b"/mcp")
        await self.mcp_app(scope, receive, send)


app = HostedApp()
