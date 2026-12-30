"""Async HTTP client for ``api.data.gov.in`` with bounded pagination, secret redaction, and retry handling."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import math
import os
import re
import traceback
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

logger = logging.getLogger(__name__)

BASE_URL = "https://api.data.gov.in"
PAGE_SIZE = 100  # API hard-limit per request
DEFAULT_TIMEOUT = httpx.Timeout(connect=8.0, read=12.0, write=8.0, pool=8.0)
CATALOG_LISTS_TIMEOUT = httpx.Timeout(connect=10.0, read=45.0, write=10.0, pool=10.0)
MAX_RETRIES = 1
BACKOFF_FACTOR = 1.5
MAX_RETRY_AFTER = 10.0
MAX_CONCURRENCY = 4
PAGINATION_TIMEOUT = 45.0
_NON_RETRYABLE_STATUS = {400, 401, 403, 404}
_RESOURCE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_API_KEY_PARAM_RE = re.compile(
    r"""(api(?:[-_]|%2d|%5f)?key=)[^&\s"']+""", re.IGNORECASE
)
# Handle plain headers, repr(dict), and ASGI (bytes, bytes) header pairs.
_CREDENTIAL_HEADER_RE = re.compile(
    r"""((?:authorization["']?[ \t]*[:=,]|"""
    r"""(?:x-(?:data-gov-)?)?api[-_]?key["']?[ \t]*[:,])"""
    r"""[ \t]*(?:b?["'])?(?:(?:bearer|basic)[ \t]+)?)"""
    r"""[^"'\r\n,}\]]+""",
    re.IGNORECASE,
)
MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_FETCH_BYTES = 8 * 1024 * 1024
MAX_OUTPUT_BYTES = 500_000
SIZE_HINT = "Request fewer fields upstream or a smaller row limit; paginate with offset."
DEFAULT_HEADERS = {
    "Accept-Encoding": "identity",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
}

_request_api_key: contextvars.ContextVar[str] = contextvars.ContextVar(
    "data_gov_request_api_key", default=""
)
_in_http_request: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "data_gov_in_http_request", default=False
)


class MissingApiKeyError(EnvironmentError):
    """Raised when neither a per-request key nor ``DATA_GOV_API_KEY`` is set."""


def _redact_secrets(text: str) -> str:
    """Mask credentials in URLs and HTTP header dumps."""
    text = _API_KEY_PARAM_RE.sub(r"\1REDACTED", text)
    return _CREDENTIAL_HEADER_RE.sub(r"\1REDACTED", text)


class _SecretFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _redact_secrets(record.getMessage())
        record.args = ()
        if record.exc_info:
            # Source lines and local variables may contain credentials outside
            # a recognizable header or query parameter. Keep frame locations only.
            kind, error, tb = record.exc_info
            lines = ["Traceback (most recent call last):\n"]
            for frame, lineno in traceback.walk_tb(tb):
                code = frame.f_code
                lines.append(f'  File "{code.co_filename}", line {lineno}, in {code.co_name}\n')
            lines.extend(traceback.format_exception_only(kind, error))
            record.exc_text = "".join(lines).rstrip()
            record.exc_info = None
        if record.exc_text:
            record.exc_text = _redact_secrets(record.exc_text)
        if record.stack_info:
            record.stack_info = _redact_secrets(record.stack_info)
        return True


_SECRET_FILTER = _SecretFilter()


def configure_http_logging() -> None:
    """Suppress request traces and redact messages, including propagated logs."""
    for name in ("httpx", "httpcore"):
        transport = logging.getLogger(name)
        transport.setLevel(logging.WARNING)
        transport.addFilter(_SECRET_FILTER)
    # Parent logger filters do not see records from child loggers.
    for handler in logging.getLogger().handlers:
        handler.addFilter(_SECRET_FILTER)


def validate_resource_id(resource_id: str) -> str:
    if not isinstance(resource_id, str) or not _RESOURCE_ID_RE.fullmatch(resource_id):
        raise ValueError("Invalid resource_id: expected 1-128 ASCII letters, digits, '_' or '-'.")
    return resource_id


def _format_exception(exc: BaseException) -> str:
    """Format an exception with its class name and redacted message (never blank)."""
    msg = _redact_secrets(str(exc)).strip()
    exc_type = type(exc).__name__
    return f"{exc_type}: {msg}" if msg else exc_type


def _is_remote_http_mode() -> bool:
    return _in_http_request.get() or os.getenv("DATA_GOV_REMOTE_HTTP", "").strip().lower() in (
        "1", "true", "yes"
    )


def _api_key() -> str:
    key = _request_api_key.get().strip().strip("\"'").strip()
    env_key = os.getenv("DATA_GOV_API_KEY", "").strip().strip("\"'").strip()
    allow_env_http = os.getenv("DATA_GOV_ALLOW_ENV_KEY_OVER_HTTP") == "1"
    if not key and (not _in_http_request.get() or allow_env_http):
        key = env_key
    if not key:
        if _in_http_request.get() and env_key and not allow_env_http:
            raise MissingApiKeyError(
                "HTTP requests require a per-request API key header "
                "(Authorization: Bearer / X-API-Key). Server DATA_GOV_API_KEY is set "
                "but disabled over HTTP; set DATA_GOV_ALLOW_ENV_KEY_OVER_HTTP=1 to enable fallback."
            )
        raise MissingApiKeyError(
            "DATA_GOV_API_KEY is not set. "
            "Get a free key at https://www.data.gov.in/ and set it in "
            "your environment/.env (stdio) or pass Authorization: Bearer / X-API-Key (HTTPS)."
        )
    return key


def _build_client(timeout: httpx.Timeout | float = DEFAULT_TIMEOUT) -> httpx.AsyncClient:
    """Create an ``httpx.AsyncClient`` with HTTP/1.1 browser-compatible
    headers, bounded timeouts, and optional SSL verification bypass."""
    verify = os.getenv("DATA_GOV_VERIFY_SSL", "1").strip().lower() not in ("0", "false", "no")
    if not verify:
        logger.warning("TLS certificate verification disabled by DATA_GOV_VERIFY_SSL.")
    return httpx.AsyncClient(
        base_url=BASE_URL,
        http2=False,
        timeout=timeout,
        verify=verify,
        headers=DEFAULT_HEADERS,
    )


def _parse_retry_after(header_value: str | None, fallback: float) -> float:
    """Accept seconds or an HTTP date and return a finite, bounded delay."""
    default = min(max(fallback, 0.0), MAX_RETRY_AFTER) if math.isfinite(fallback) else 0.0
    if not header_value:
        return default
    try:
        delay = float(header_value.strip())
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(header_value.strip())
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            delay = (retry_at - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError, IndexError):
            return default
    if not math.isfinite(delay):
        return default
    return min(max(delay, 0.0), MAX_RETRY_AFTER)


class UpstreamError(RuntimeError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _http_reason(status: int) -> str:
    return {401: "auth_error", 403: "auth_error", 404: "resource_unavailable",
            410: "resource_unavailable", 429: "rate_limited", 408: "timeout",
            504: "timeout"}.get(status, "upstream_error")


def _parse_total(data: dict[str, Any]) -> int | None:
    raw = data.get("total")
    if type(raw) is int:
        return raw if raw >= 0 else None
    if isinstance(raw, str) and raw.strip().isascii() and raw.strip().isdigit() and len(raw.strip()) <= 20:
        return int(raw)
    return None


async def _request_with_retry(
    client: httpx.AsyncClient,
    path: str,
    params: dict[str, Any],
    *,
    retries: int = MAX_RETRIES,
) -> dict[str, Any]:
    """Issue a GET request with safe retries, redacting secrets in errors/logs."""
    last_message = "unknown error"
    reason = "upstream_error"
    total_attempts = retries + 1
    for attempt in range(1, total_attempts + 1):
        try:
            async with client.stream("GET", path, params=params) as resp:
                resp.raise_for_status()
                if resp.headers.get("content-encoding", "identity").lower() != "identity":
                    raise UpstreamError("size_limit", SIZE_HINT)
                body = bytearray()
                remaining = getattr(client, "_datagov_remaining", MAX_FETCH_BYTES)
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    remaining = getattr(client, "_datagov_remaining", remaining) - len(chunk)
                    if remaining < 0 or len(body) + len(chunk) > MAX_PAGE_BYTES:
                        raise UpstreamError("size_limit", SIZE_HINT)
                    client._datagov_remaining = remaining
                    body.extend(chunk)
                try:
                    payload = json.loads(body)
                except (ValueError, UnicodeError):
                    raise UpstreamError("malformed_response", f"Non-JSON response from {path}") from None
            if not isinstance(payload, dict):
                raise UpstreamError("malformed_response",
                    f"Unexpected JSON payload type ({type(payload).__name__}) from {path}"
                )
            status_text = str(payload.get("status", "ok")).strip().lower()
            code = str(payload.get("status_code", payload.get("code", status_text)))
            error_code = int(code) if re.fullmatch(r"[45][0-9]{2}", code) else None
            if error_code or payload.get("error") or status_text not in {"ok", "success", "true", "200"}:
                reason = _http_reason(error_code) if error_code else "upstream_error"
                detail = str(payload.get("message", "")) + " " + str(payload.get("error", ""))
                if reason == "upstream_error" and re.search(r"invalid api.?key|unauthori[sz]ed|access denied", detail, re.I):
                    reason = "auth_error"
                raise UpstreamError(reason, f"Upstream rejected the request ({reason})")
            if path.startswith("/resource/"):
                rows = payload.get("records")
                if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                    raise UpstreamError("malformed_response", "Invalid records array")
            return payload
        except UpstreamError:
            raise
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            reason = _http_reason(status)
            last_message = _format_exception(exc)
            if status in _NON_RETRYABLE_STATUS:
                logger.error("Non-retryable HTTP %d on %s: %s", status, path, last_message)
                raise UpstreamError(reason,
                    f"Request to {path} failed with HTTP {status}: {last_message}"
                ) from None
            if attempt < total_attempts:
                fallback_wait = BACKOFF_FACTOR ** attempt
                if status == 429:
                    wait = _parse_retry_after(
                        exc.response.headers.get("Retry-After"), fallback_wait
                    )
                else:
                    wait = fallback_wait
                logger.warning(
                    "Request %s attempt %d/%d failed (HTTP %d: %s), retrying in %.1fs...",
                    path,
                    attempt,
                    total_attempts,
                    status,
                    last_message,
                    wait,
                )
                await asyncio.sleep(wait)
            else:
                logger.error(
                    "Request %s failed after %d attempts: %s", path, total_attempts, last_message
                )
        except (httpx.TransportError, httpx.TimeoutException, RuntimeError) as exc:
            reason = "timeout" if isinstance(exc, httpx.TimeoutException) else "upstream_error"
            last_message = _format_exception(exc)
            if attempt < total_attempts:
                wait = BACKOFF_FACTOR ** attempt
                logger.warning(
                    "Request %s attempt %d/%d failed (%s), retrying in %.1fs...",
                    path,
                    attempt,
                    total_attempts,
                    last_message,
                    wait,
                )
                await asyncio.sleep(wait)
            else:
                logger.error(
                    "Request %s failed after %d attempts: %s", path, total_attempts, last_message
                )
    raise UpstreamError(reason, f"Request to {path} failed after {total_attempts} attempts: {last_message}") from None


# ------------------------------------------------------------------
# Public helpers
# ------------------------------------------------------------------


async def fetch_resource(
    resource_id: str,
    *,
    filters: dict[str, str] | None = None,
    offset: int = 0,
    limit: int = PAGE_SIZE,
) -> dict[str, Any]:
    """Fetch a single page of records from a resource endpoint.

    Returns the raw JSON payload including ``status``, ``count``, ``total``,
    ``records``, and ``field`` (schema metadata).
    """
    validate_resource_id(resource_id)
    params: dict[str, Any] = {
        "api-key": _api_key(),
        "format": "json",
        "offset": offset,
        "limit": min(limit, PAGE_SIZE),
    }
    if filters:
        for col, val in filters.items():
            params[f"filters[{col}]"] = val

    async with _build_client() as client:
        return await _request_with_retry(client, f"/resource/{resource_id}", params)


@dataclass
class FetchResult:
    """Coverage is relative to the remaining dataset, including rows beyond the cap."""

    records: list[dict[str, Any]]
    total: int | None
    requested: int
    offset: int = 0
    failed_pages: int = 0
    deadline_reached: bool = False

    failure_reason: str | None = None
    end_confirmed: bool = False
    declared_keys: tuple[str, ...] = ()

    def __iter__(self):
        # Keep existing two-value unpacking for callers that only need rows and total.
        yield self.records
        yield self.total

    @property
    def completeness(self) -> dict[str, Any]:
        remaining = max(0, self.total - self.offset) if self.total is not None else None
        incomplete = self.deadline_reached or self.failed_pages > 0 or (
            not self.end_confirmed if remaining is None else len(self.records) < remaining
        )
        return {
            "complete": not incomplete,
            "requested_rows": self.requested,
            "received_rows": len(self.records),
            "total_available": self.total,
            **({"reason": self.failure_reason} if self.failure_reason else {}),
            "failed_page_count": self.failed_pages,
            "truncated": incomplete,
            "deadline_reached": self.deadline_reached,
        }


async def fetch_all_records(
    resource_id: str,
    *,
    filters: dict[str, str] | None = None,
    max_rows: int = 500,
    max_concurrency: int = MAX_CONCURRENCY,
    offset: int = 0,
    contiguous_only: bool = False,
) -> FetchResult:
    """Fetch disjoint ranges in order. Cursor callers stop at the first gap."""
    offset = max(0, offset)
    validate_resource_id(resource_id)
    api_key = _api_key()
    path = f"/resource/{resource_id}"
    concurrency = min(MAX_CONCURRENCY, max(1, max_concurrency))
    if max_rows <= 0:
        return FetchResult([], 0, 0, offset)

    def _build_params(offset: int, limit: int) -> dict[str, Any]:
        params: dict[str, Any] = {
            "api-key": api_key,
            "format": "json",
            "offset": offset,
            "limit": limit,
        }
        if filters:
            for col, val in filters.items():
                params[f"filters[{col}]"] = val
        return params

    # Keep each concurrent range disjoint. Short replies advance only by the
    # number received, including on later pages, so they leave no holes.
    declared_keys: tuple[str, ...] = ()
    pages: dict[int, list[dict[str, Any]]] = {}
    total = None
    failure_reason = None
    failures = 0
    budget = asyncio.timeout(PAGINATION_TIMEOUT)

    async with _build_client() as client:
        async def _fill_range(start: int, stop: int) -> None:
            nonlocal failures, failure_reason
            offset = start
            while offset < stop:
                try:
                    data = await _request_with_retry(client, path, _build_params(offset, stop - offset))
                except asyncio.CancelledError:
                    failures += 1
                    raise
                except Exception as exc:
                    failure_reason = getattr(exc, "reason", "upstream_error")
                    failures += 1
                    logger.warning(
                        "Partial pagination failure on %s offset=%d: %s",
                        path, offset, _format_exception(exc),
                    )
                    return
                rows = data.get("records")
                if not isinstance(rows, list) or not rows:
                    failures += 1
                    return
                pages[offset] = rows[:stop - offset]
                offset += len(pages[offset])

        try:
            async with budget:
                first_limit = min(PAGE_SIZE, max_rows)
                try:
                    data = await _request_with_retry(client, path, _build_params(offset, first_limit))
                except (RuntimeError, httpx.HTTPError, TimeoutError) as exc:
                    logger.warning("First page failed for %s: %s", path, _format_exception(exc))
                    return FetchResult([], None, max_rows, offset, failed_pages=1,
                                       failure_reason=getattr(exc, "reason", "upstream_error"))
                fields = data.get("field", [])
                declared_keys = tuple(str(f.get("id") or f.get("name")) for f in fields
                                      if isinstance(f, dict) and (f.get("id") or f.get("name")))
                first = data.get("records")
                total = _parse_total(data)
                if not isinstance(first, list) or not first:
                    failed = not isinstance(first, list) or (total is not None and total > offset)
                    return FetchResult([], total, max_rows, offset, failed_pages=int(failed),
                                       end_confirmed=not failed,
                                       failure_reason="malformed_response" if failed else None)
                pages[offset] = first[:first_limit]
                if total is None:
                    cursor = offset + len(pages[offset])
                    while cursor < offset + max_rows:
                        size = min(PAGE_SIZE, offset + max_rows - cursor)
                        try:
                            following = await _request_with_retry(client, path, _build_params(cursor, size))
                        except RuntimeError as exc:
                            failures += 1
                            failure_reason = getattr(exc, "reason", "upstream_error")
                            break
                        rows = following["records"][:size]
                        if not rows:
                            return FetchResult([r for chunk in pages.values() for r in chunk],
                                               None, max_rows, offset, end_confirmed=True, declared_keys=declared_keys)
                        pages[cursor] = rows
                        cursor += len(rows)
                    return FetchResult([r for chunk in pages.values() for r in chunk], None,
                                       max_rows, offset, failures, failure_reason=failure_reason, declared_keys=declared_keys)
                total = max(total, offset + len(pages[offset]))
                target = min(total, offset + max_rows)
                # Schedule only a bounded batch, even for very large totals.
                for base in range(offset + len(pages[offset]), target, PAGE_SIZE * concurrency):
                    batch_end = min(base + PAGE_SIZE * concurrency, target)
                    async with asyncio.TaskGroup() as group:
                        for start in range(base, batch_end, PAGE_SIZE):
                            group.create_task(_fill_range(start, min(start + PAGE_SIZE, target)))
                    if failures and contiguous_only:
                        break
        except TimeoutError:
            if not budget.expired():
                raise
            if not pages:
                failures = 1
            logger.warning("Pagination deadline reached for %s after %.1fs", path, PAGINATION_TIMEOUT)

    records: list[dict[str, Any]] = []
    for start in sorted(pages):
        if contiguous_only and start != offset + len(records):
            break
        records.extend(pages[start])
    return FetchResult(records, total, max_rows, offset, failures, budget.expired(),
                       "timeout" if budget.expired() else failure_reason, declared_keys=declared_keys)


async def search_catalog_api(
    query: str,
    *,
    offset: int = 0,
    limit: int = 10,
    sort_by: str = "updated_date",
    sort_order: str = "desc",
    timeout: httpx.Timeout | float | None = None,
    retries: int = 0,
) -> dict[str, Any]:
    """Search the data.gov.in ``/lists`` catalog API, newest updates first.

    Uses ``filters[title]`` (the live ``/lists`` API ignores ``?search=``) and
    ``sort[updated_date]=desc`` with a 45s default read timeout.
    """
    params: dict[str, Any] = {
        "api-key": _api_key(),
        "format": "json",
        "offset": offset,
        "limit": min(limit, PAGE_SIZE),
    }
    cleaned = (query or "").strip()
    if cleaned:
        params["filters[title]"] = cleaned
    if sort_by and sort_order in {"asc", "desc"}:
        params[f"sort[{sort_by}]"] = sort_order
    effective_timeout = (
        CATALOG_LISTS_TIMEOUT
        if timeout is None
        else (httpx.Timeout(timeout) if isinstance(timeout, (int, float)) else timeout)
    )
    async with _build_client(timeout=effective_timeout) as client:
        return await _request_with_retry(client, "/lists", params, retries=retries)


async def fetch_resource_info(resource_id: str) -> dict[str, Any]:
    """Fetch a minimal payload (5 rows) to inspect schema and metadata."""
    return await fetch_resource(resource_id, limit=5)
