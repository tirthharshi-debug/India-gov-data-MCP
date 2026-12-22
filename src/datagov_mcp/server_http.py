"""
Remote Streamable HTTP ASGI server for ``india-gov-data-mcp``.

Exposes the FastMCP server at ``/mcp`` with:
* Per-request API key extraction (``Authorization: Bearer <key>``,
  ``X-Data-Gov-Api-Key``, or ``X-API-Key``) falling back to ``DATA_GOV_API_KEY``.
* Remote HTTP mode flag so ``export_dataset`` returns inline CSV/JSON instead
  of writing tenant-shared files to disk.
* CORS / OPTIONS preflight handling for browser-based MCP inspectors.
* Lightweight per-IP sliding-window rate limiting (``/health`` exempted).

Usage
-----
    python -m datagov_mcp.server_http
    # or:
    uvicorn datagov_mcp.server_http:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections import deque
from collections.abc import Iterable
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from datagov_mcp.client import _in_http_request, _request_api_key
from datagov_mcp.server import mcp

logger = logging.getLogger(__name__)

_REPO_URL = "https://github.com/tirthharshi-debug/India-gov-data-MCP"
_CORS_ALLOW_METHODS = "GET, POST, DELETE, OPTIONS"
_CORS_ALLOW_HEADERS = "Content-Type, Authorization, X-API-Key, X-Data-Gov-Api-Key, Mcp-Session-Id"
_CORS_EXPOSE_HEADERS = "Mcp-Session-Id"


def _cors_origin() -> str:
    return os.getenv("DATA_GOV_CORS_ORIGINS", "*").strip() or "*"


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


def _extract_client_ip(scope: Scope) -> str:
    """Extract client IP from ``X-Forwarded-For`` (first hop) or socket peer."""
    for raw_name, raw_value in scope.get("headers", []):
        if raw_name.decode("latin-1").lower() == "x-forwarded-for":
            first = raw_value.decode("latin-1").split(",")[0].strip()
            if first:
                return first
    client = scope.get("client")
    if isinstance(client, (list, tuple)) and client:
        return str(client[0])
    return "unknown"


class RateLimiter:
    """Lightweight bounded in-memory sliding-window per-IP rate limiter."""

    def __init__(
        self,
        max_requests: int = 60,
        window_seconds: float = 60.0,
        max_clients: int = 4096,
    ) -> None:
        self.max_requests = max(1, max_requests)
        self.window_seconds = max(1.0, window_seconds)
        self.max_clients = max(16, max_clients)
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}

    def allow(self, client_id: str) -> tuple[bool, int]:
        """Return ``(allowed, retry_after_seconds)``."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            if len(self._buckets) >= self.max_clients and client_id not in self._buckets:
                stale = [
                    cid for cid, q in self._buckets.items() if not q or q[-1] <= cutoff
                ]
                for cid in stale:
                    del self._buckets[cid]
                if len(self._buckets) >= self.max_clients:
                    oldest_key = next(iter(self._buckets))
                    del self._buckets[oldest_key]

            bucket = self._buckets.setdefault(client_id, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self.max_requests:
                retry_after = max(1, math.ceil(bucket[0] + self.window_seconds - now))
                return False, retry_after

            bucket.append(now)
            return True, 0


class HttpGatewayMiddleware:
    """ASGI middleware for per-request API keys, CORS/OPTIONS, and rate limiting."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        rate_limiter: RateLimiter | None = None,
    ) -> None:
        self.app = app
        self.rate_limiter = rate_limiter

    def _cors_headers(self) -> list[tuple[bytes, bytes]]:
        origin = _cors_origin().encode("latin-1")
        return [
            (b"access-control-allow-origin", origin),
            (b"access-control-allow-methods", _CORS_ALLOW_METHODS.encode("latin-1")),
            (b"access-control-allow-headers", _CORS_ALLOW_HEADERS.encode("latin-1")),
            (b"access-control-expose-headers", _CORS_EXPOSE_HEADERS.encode("latin-1")),
        ]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET").upper()
        path = scope.get("path", "/")
        cors_headers = self._cors_headers()

        if method == "OPTIONS":
            resp = Response(status_code=204)
            for name, val in cors_headers:
                resp.raw_headers.append((name, val))
            await resp(scope, receive, send)
            return

        if self.rate_limiter is not None and path != "/health":
            client_ip = _extract_client_ip(scope)
            allowed, retry_after = self.rate_limiter.allow(client_ip)
            if not allowed:
                resp = JSONResponse(
                    {
                        "error": "rate_limit_exceeded",
                        "message": "Too many requests. Please slow down and retry shortly.",
                        "retry_after_seconds": retry_after,
                    },
                    status_code=429,
                    headers={"Retry-After": str(retry_after)},
                )
                for name, val in cors_headers:
                    resp.raw_headers.append((name, val))
                await resp(scope, receive, send)
                return

        async def send_with_cors(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {k.lower() for k, _ in headers}
                for name, val in cors_headers:
                    if name not in existing:
                        headers.append((name, val))
                message = {**message, "headers": headers}
            await send(message)

        api_key = _extract_api_key(scope.get("headers", []))
        key_token = _request_api_key.set(api_key)
        mode_token = _in_http_request.set(True)
        try:
            await self.app(scope, receive, send_with_cors)
        finally:
            _in_http_request.reset(mode_token)
            _request_api_key.reset(key_token)


# Backwards-compatible alias for earlier imports/tests
ApiKeyMiddleware = HttpGatewayMiddleware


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


def create_app(*, rate_limiter: RateLimiter | None = None) -> ASGIApp:
    """Build the Streamable HTTP ASGI application with health/info routes."""
    mcp_app: Any = mcp.http_app(
        path="/mcp",
        transport="streamable-http",
        stateless_http=True,
    )
    mcp_app.add_route("/health", health, methods=["GET"])
    mcp_app.add_route("/", index, methods=["GET"])

    if rate_limiter is None:
        max_req = int(os.getenv("DATA_GOV_RATE_LIMIT", "60"))
        window = float(os.getenv("DATA_GOV_RATE_WINDOW", "60"))
        rate_limiter = RateLimiter(max_requests=max_req, window_seconds=window)

    return HttpGatewayMiddleware(mcp_app, rate_limiter=rate_limiter)


app = create_app()


def main() -> None:
    """Run the remote HTTP MCP server with uvicorn."""
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(name)s | %(message)s")
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)  # nosec B104


if __name__ == "__main__":
    main()
