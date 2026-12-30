"""
Remote Streamable HTTP ASGI server for ``india-gov-data-mcp``.

Exposes the FastMCP server at ``/mcp`` with:
* Per-request API key extraction (``Authorization: Bearer <key>``,
  ``X-Data-Gov-Api-Key``, or ``X-API-Key``). Environment fallback requires
  explicit ``DATA_GOV_ALLOW_ENV_KEY_OVER_HTTP=1``.
* Remote HTTP mode flag so ``export_dataset`` returns inline CSV/JSON instead
  of writing tenant-shared files to disk.
* CORS / OPTIONS preflight handling for browser-based MCP inspectors.
* Lightweight per-IP sliding-window rate limiting (``/health`` exempted).

Set DATA_GOV_TRUSTED_PROXIES to the number of forwarding proxies between
the client and the socket (one on Render, zero elsewhere by default).
DATA_GOV_CORS_ORIGINS and DATA_GOV_ALLOWED_HOSTS take comma-separated lists.

Usage
-----
    python -m datagov_mcp.server_http
    # or:
    uvicorn datagov_mcp.server_http:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Iterable
from ipaddress import ip_address
from typing import Any

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from datagov_mcp.client import _in_http_request, _request_api_key, configure_http_logging
from datagov_mcp.server import mcp

logger = logging.getLogger(__name__)

_REPO_URL = "https://github.com/tirthharshi-debug/India-gov-data-MCP"
_CORS_ALLOW_METHODS = "GET, POST, DELETE, OPTIONS"
_CORS_ALLOW_HEADERS = "Content-Type, Authorization, X-API-Key, X-Data-Gov-Api-Key, Mcp-Session-Id, MCP-Protocol-Version"
_CORS_EXPOSE_HEADERS = "Mcp-Session-Id"


MAX_BODY_BYTES = 1024 * 1024
MAX_API_KEY_LENGTH = 512
_MCP_POST_SLOTS = asyncio.Semaphore(4)


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if minimum <= value <= maximum else default


def _env_list(name: str, default: str = "") -> list[str]:
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


class _HeaderTooLong(ValueError):
    pass


def _extract_api_key(headers: Iterable[tuple[bytes, bytes]]) -> str:
    """Extract a ``data.gov.in`` API key from raw ASGI headers."""
    credentials: set[str] = set()
    for raw_name, raw_value in headers:
        name = raw_name.decode("latin-1").lower()
        if name not in {"authorization", "x-data-gov-api-key", "x-api-key"}:
            continue
        prefix = 7 if name == "authorization" and raw_value[:7].lower() == b"bearer " else 0
        if len(raw_value) > MAX_API_KEY_LENGTH + prefix:
            raise _HeaderTooLong("API key header too long")
        token = raw_value.decode("latin-1").strip()
        if name == "authorization":
            if not (token.lower().startswith("bearer ") or token.lower() == "bearer"):
                if token.lower().startswith("bearer"):
                    raise ValueError("Malformed bearer token")
                continue
            while token.lower().startswith("bearer "):
                token = token[7:].strip()
            if token.lower() == "bearer":
                token = ""
        if token:
            if not token.isascii() or not token.isprintable() or any(c.isspace() or c == "," for c in token):
                raise ValueError("Invalid credential")
            credentials.add(token)
    if len(credentials) > 1:
        raise ValueError("Conflicting credentials")
    return next(iter(credentials), "")


def _extract_client_ip(scope: Scope) -> str:
    """Count trusted proxies from the socket peer back toward the client."""
    client = scope.get("client")
    peer = str(client[0]) if client else "unknown"
    render = os.getenv("RENDER", "").lower() in {"true", "1"} or bool(os.getenv("RENDER_SERVICE_ID"))
    hops = _env_int("DATA_GOV_TRUSTED_PROXIES", int(render), 0, 16)
    if hops:
        # Each trusted proxy appends one address. Ignore anything to the left
        # of the first untrusted hop, including across repeated XFF headers.
        for name, value in reversed(scope.get("headers", [])):
            if name.lower() != b"x-forwarded-for":
                continue
            for raw in reversed(value.rsplit(b",", hops)):
                if b"%" in raw:
                    return peer
                try:
                    hop = ip_address(raw.strip().decode("ascii"))
                except ValueError:
                    return peer
                hops -= 1
                if not hops:
                    return str(hop)
    return peer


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
        self.max_clients = max(1, max_clients)
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()

    def allow(self, client_id: str) -> tuple[bool, int]:
        """Return ``(allowed, retry_after_seconds)``."""
        with self._lock:
            now = time.monotonic()
            cutoff = now - self.window_seconds
            if client_id not in self._buckets:
                if len(self._buckets) >= self.max_clients:
                    self._buckets.popitem(last=False)
                self._buckets[client_id] = deque()
            else:
                self._buckets.move_to_end(client_id)
            bucket = self._buckets[client_id]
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
        self.origins = frozenset(_env_list("DATA_GOV_CORS_ORIGINS", "*"))

    def _set_headers(self, headers: MutableHeaders, origin: str | None) -> None:
        headers["X-Content-Type-Options"] = "nosniff"
        headers["Cache-Control"] = "no-store"
        headers.add_vary_header("Origin")
        if self.origins == {"*"}:
            headers["Access-Control-Allow-Origin"] = "*"
        elif origin and origin in self.origins:
            headers["Access-Control-Allow-Origin"] = origin
        else:
            if "Access-Control-Allow-Origin" in headers:
                del headers["Access-Control-Allow-Origin"]
            return
        headers["Access-Control-Allow-Methods"] = _CORS_ALLOW_METHODS
        headers["Access-Control-Allow-Headers"] = _CORS_ALLOW_HEADERS
        headers["Access-Control-Expose-Headers"] = _CORS_EXPOSE_HEADERS

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET").upper()
        path = scope.get("path", "/")
        headers = Headers(scope=scope)
        origins = headers.getlist("origin")
        origin = origins[0] if len(origins) == 1 else None

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                message = {**message, "headers": list(message.get("headers", []))}
                self._set_headers(MutableHeaders(scope=message), origin)
            await send(message)

        async def reject(status: int, error: str) -> None:
            await JSONResponse({"error": error}, status_code=status)(scope, receive, send_with_headers)

        if self.rate_limiter is not None and path != "/health" and method != "OPTIONS":
            allowed, retry_after = self.rate_limiter.allow(_extract_client_ip(scope))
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
                await resp(scope, receive, send_with_headers)
                return

        try:
            api_key = _extract_api_key(headers.raw)
        except _HeaderTooLong:
            await reject(431, "api_key_too_long")
            return
        except ValueError:
            await reject(400, "invalid_credentials")
            return
        lengths = headers.getlist("content-length")
        if lengths:
            if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit():
                await reject(400, "invalid_content_length")
                return
            if len(lengths[0]) > 20 or int(lengths[0]) > MAX_BODY_BYTES:
                await reject(413, "request_too_large")
                return

        if method == "OPTIONS":
            await Response(status_code=204)(scope, receive, send_with_headers)
            return

        # POSTs carry tool calls. Keep streaming GETs and health probes independent.
        if method == "POST" and path.rstrip("/") == "/mcp":
            if _MCP_POST_SLOTS.locked():
                await reject(503, "server_busy")
                return
            async with _MCP_POST_SLOTS:
                await self._dispatch(scope, receive, send_with_headers, api_key)
        else:
            await self._dispatch(scope, receive, send_with_headers, api_key)

    async def _dispatch(self, scope: Scope, receive: Receive, send: Send, api_key: str) -> None:
        # Check actual bytes before handing anything to the MCP parser. Content-Length
        # may be absent on streamed uploads. Replay once, then forward disconnects.
        body = bytearray()
        try:
            async with asyncio.timeout(15):
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    chunk = message.get("body", b"")
                    if len(body) + len(chunk) > MAX_BODY_BYTES:
                        await JSONResponse({"error": "request_too_large"}, status_code=413)(
                            scope, receive, send
                        )
                        return
                    body.extend(chunk)
                    if not message.get("more_body", False):
                        break
        except TimeoutError:
            await JSONResponse({"error": "request_timeout"}, status_code=408)(scope, receive, send)
            return

        pending = True

        async def replay() -> Message:
            nonlocal pending
            if pending:
                pending = False
                data = bytes(body)
                body.clear()
                return {"type": "http.request", "body": data, "more_body": False}
            return await receive()

        key_token = _request_api_key.set(api_key)
        mode_token = _in_http_request.set(True)
        try:
            await self.app(scope, replay, send)
        finally:
            _in_http_request.reset(mode_token)
            _request_api_key.reset(key_token)


# Backwards-compatible alias for earlier imports/tests
ApiKeyMiddleware = HttpGatewayMiddleware


async def health(_request: Request) -> JSONResponse:
    """Lightweight health check endpoint for container platforms."""
    return JSONResponse({"status": "ok", "service": "india-gov-data-mcp"})


async def readiness(_request: Request) -> JSONResponse:
    from datagov_mcp.catalog import catalog_readiness
    result = await asyncio.to_thread(catalog_readiness)
    return JSONResponse(result, status_code=200 if result["status"] == "ready" else 503)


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


def create_app(
    *, rate_limiter: RateLimiter | None = None, allowed_hosts: list[str] | None = None
) -> ASGIApp:
    """Build the Streamable HTTP ASGI application with health/info routes."""
    if allowed_hosts is None:
        allowed_hosts = _env_list("DATA_GOV_ALLOWED_HOSTS") or None
    options: dict[str, Any] = {}
    if allowed_hosts is not None:
        options["allowed_hosts"] = allowed_hosts
        options["host_origin_protection"] = True
        origins = _env_list("DATA_GOV_CORS_ORIGINS")
        if origins:
            options["allowed_origins"] = [origin for origin in origins if origin != "*"]
    mcp_app: Any = mcp.http_app(
        path="/mcp",
        transport="streamable-http",
        stateless_http=True,
        **options,
    )
    mcp_app.add_route("/ready", readiness, methods=["GET"])
    mcp_app.add_route("/health", health, methods=["GET"])
    mcp_app.add_route("/", index, methods=["GET"])

    if rate_limiter is None:
        max_req = _env_int("DATA_GOV_RATE_LIMIT", 60, 1, 1000)
        try:
            window = float(os.getenv("DATA_GOV_RATE_WINDOW", "60"))
        except ValueError:
            window = 60.0
        if not 1.0 <= window <= 3600.0:
            window = 60.0
        rate_limiter = RateLimiter(max_requests=max_req, window_seconds=window)

    return HttpGatewayMiddleware(mcp_app, rate_limiter=rate_limiter)


app = create_app()


def main() -> None:
    """Run the remote HTTP MCP server with uvicorn."""
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(name)s | %(message)s")
    configure_http_logging()
    port = _env_int("PORT", 8000, 1, 65535)
    # Keep the socket peer intact. The gateway applies the proxy hop policy once.
    uvicorn.run(app, host="0.0.0.0", port=port, proxy_headers=False)  # nosec B104


if __name__ == "__main__":
    main()
