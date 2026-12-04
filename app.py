"""Vercel entrypoint: exposes the hosted MCP server + cron endpoint as the ASGI `app`."""
from hosted.asgi import app  # noqa: F401
