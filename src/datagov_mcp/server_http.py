"""
Remote Streamable HTTP ASGI server for ``india-gov-data-mcp``.

Exposes the FastMCP server at ``/mcp`` with per-request API key extraction via
headers (``Authorization: Bearer <key>``, ``X-Data-Gov-Api-Key``, or
``X-API-Key``), falling back to ``DATA_GOV_API_KEY`` from the environment when
no header is provided.

Usage
-----
    python -m datagov_mcp.server_http
    # or:
    uvicorn datagov_mcp.server_http:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from datagov_mcp.client import _request_api_key
from datagov_mcp.server import mcp

logger = logging.getLogger(__name__)

_REPO_URL = "https://github.com/tirthharshi-debug/India-gov-data-MCP"


def _extract_api_key(headers: Iterable[tuple[bytes, bytes]]) -> str:
    """Extract a ``data.gov.in`` API key from raw ASGI headers."""
    header_map: dict[str, str] = {}
    for raw_name, raw_value in headers:
        name = raw_name.decode("latin-1").lower()
        if name not in header_map:
            header_map[name] = raw_value.decode("latin-1").strip()

    auth = header_map.get("authorization", "")
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if token:
            return token

    for header in ("x-data-gov-api-key", "x-api-key"):
        val = header_map.get(header, "")
        if val:
            return val

    return ""


class ApiKeyMiddleware:
    """ASGI middleware setting ``_request_api_key`` for each HTTP request."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        api_key = _extract_api_key(scope.get("headers", []))
        token = _request_api_key.set(api_key)
        try:
            await self.app(scope, receive, send)
        finally:
            _request_api_key.reset(token)


async def health(_request: Request) -> JSONResponse:
    """Lightweight health check endpoint for container platforms."""
    return JSONResponse({"status": "ok", "service": "india-gov-data-mcp"})


async def index(_request: Request) -> JSONResponse:
    """Root endpoint pointing clients to the MCP endpoint and repository."""
    return JSONResponse(
        {
            "service": "india-gov-data-mcp",
            "message": "india-gov-data-mcp Streamable HTTP server is running.",
            "mcp_endpoint": "/mcp",
            "health": "/health",
            "repository": _REPO_URL,
        }
    )


def create_app() -> ASGIApp:
    """Build the Streamable HTTP ASGI application with health/info routes."""
    mcp_app: Any = mcp.http_app(
        path="/mcp",
        transport="streamable-http",
        stateless_http=True,
    )
    mcp_app.add_route("/health", health, methods=["GET"])
    mcp_app.add_route("/", index, methods=["GET"])
    return ApiKeyMiddleware(mcp_app)


app = create_app()


def main() -> None:
    """Run the remote HTTP MCP server with uvicorn."""
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(name)s | %(message)s")
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)  # nosec B104


if __name__ == "__main__":
    main()
