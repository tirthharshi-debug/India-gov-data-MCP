"""
Async HTTP client for the ``api.data.gov.in`` REST API.

Features
--------
* Bounded concurrent auto-pagination past the 100-row-per-request limit with
  partial-result preservation on mid-stream page failure.
* Redacts ``api-key`` query parameters from logs and exception messages.
* Fails fast on non-retryable 4xx errors and respects ``Retry-After`` on 429.
* Guards against non-JSON / HTML 200 responses from WAF/proxy layers.
* Supports per-request ``ContextVar`` keys with ``DATA_GOV_API_KEY`` fallback.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import re
from typing import Any

import httpx
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

BASE_URL = "https://api.data.gov.in"
PAGE_SIZE = 100  # API hard-limit per request
DEFAULT_TIMEOUT = httpx.Timeout(connect=8.0, read=12.0, write=8.0, pool=8.0)
CATALOG_LISTS_TIMEOUT = httpx.Timeout(connect=10.0, read=45.0, write=10.0, pool=10.0)
MAX_RETRIES = 1
BACKOFF_FACTOR = 1.5
MAX_RETRY_AFTER = 10.0
MAX_CONCURRENCY = 4
_NON_RETRYABLE_STATUS = {400, 401, 403, 404}
_API_KEY_PARAM_RE = re.compile(r"(?i)(api[-_]?key=)[^&\s\"']+")
DEFAULT_HEADERS = {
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
    """Replace any ``api-key=...`` query parameter value with ``REDACTED``."""
    return _API_KEY_PARAM_RE.sub(r"\1REDACTED", text)


def _format_exception(exc: BaseException) -> str:
    """Format an exception with its class name and redacted message (never blank)."""
    msg = _redact_secrets(str(exc)).strip()
    exc_type = type(exc).__name__
    return f"{exc_type}: {msg}" if msg else exc_type


def _api_key() -> str:
    key = _request_api_key.get() or os.getenv("DATA_GOV_API_KEY", "")
    if not key:
        raise MissingApiKeyError(
            "DATA_GOV_API_KEY is not set. "
            "Get a free key at https://www.data.gov.in/ and set it in "
            "your environment/.env (stdio) or pass Authorization: Bearer / X-API-Key (HTTPS)."
        )
    return key


def _build_client(timeout: httpx.Timeout | float = DEFAULT_TIMEOUT) -> httpx.AsyncClient:
    """Create an ``httpx.AsyncClient`` with HTTP/1.1 browser-compatible
    headers, bounded timeouts, and optional SSL verification bypass."""
    verify = os.getenv("DATA_GOV_VERIFY_SSL", "1").lower() not in ("0", "false", "no")
    return httpx.AsyncClient(
        base_url=BASE_URL,
        http2=False,
        timeout=timeout,
        verify=verify,
        headers=DEFAULT_HEADERS,
    )


def _parse_retry_after(header_value: str | None, fallback: float) -> float:
    """Parse numeric ``Retry-After`` seconds, capped at ``MAX_RETRY_AFTER``."""
    if not header_value:
        return min(fallback, MAX_RETRY_AFTER)
    try:
        delay = float(header_value.strip())
    except ValueError:
        return min(fallback, MAX_RETRY_AFTER)
    return min(max(delay, 0.0), MAX_RETRY_AFTER)


def _parse_total(data: dict[str, Any], fallback: int) -> int:
    """Safely extract integer ``total`` or ``count`` from an API payload."""
    raw = data.get("total", data.get("count", fallback))
    try:
        return int(raw)
    except (TypeError, ValueError):
        return fallback


async def _request_with_retry(
    client: httpx.AsyncClient,
    path: str,
    params: dict[str, Any],
    *,
    retries: int = MAX_RETRIES,
) -> dict[str, Any]:
    """Issue a GET request with safe retries, redacting secrets in errors/logs."""
    last_message = "unknown error"
    total_attempts = retries + 1
    for attempt in range(1, total_attempts + 1):
        try:
            resp = await client.get(path, params=params)
            resp.raise_for_status()
            try:
                payload = resp.json()
            except ValueError:
                content_type = resp.headers.get("content-type", "unknown")
                raise RuntimeError(
                    f"Non-JSON response from {path} (HTTP {resp.status_code}, "
                    f"content-type={content_type!r})"
                ) from None
            if not isinstance(payload, dict):
                raise RuntimeError(
                    f"Unexpected JSON payload type ({type(payload).__name__}) from {path}"
                )
            return payload
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            last_message = _format_exception(exc)
            if status in _NON_RETRYABLE_STATUS:
                logger.error("Non-retryable HTTP %d on %s: %s", status, path, last_message)
                raise RuntimeError(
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
    raise RuntimeError(f"Request to {path} failed after {total_attempts} attempts: {last_message}") from None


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


async def fetch_all_records(
    resource_id: str,
    *,
    filters: dict[str, str] | None = None,
    max_rows: int = 500,
    max_concurrency: int = MAX_CONCURRENCY,
) -> tuple[list[dict[str, Any]], int]:
    """Auto-paginate through a resource with bounded concurrency.

    Fetches page 0 first to determine ``total``, then fetches remaining pages
    concurrently up to *max_concurrency* while preserving partial results if a
    subsequent page fails.

    Returns
    -------
    records : list[dict]
        The collected rows (each a dict of column->value).
    total : int
        The server-reported total number of matching rows.
    """
    api_key = _api_key()
    path = f"/resource/{resource_id}"
    concurrency = max(1, max_concurrency)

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

    async with _build_client() as client:
        first_batch = min(PAGE_SIZE, max_rows)
        first_data = await _request_with_retry(client, path, _build_params(0, first_batch))
        first_records = first_data.get("records", [])
        if not isinstance(first_records, list) or not first_records:
            return [], _parse_total(first_data, 0)

        total = _parse_total(first_data, len(first_records))
        target = min(total, max_rows)
        all_records: list[dict[str, Any]] = list(first_records)

        if len(all_records) >= target or len(first_records) < first_batch:
            return all_records[:max_rows], total

        offsets = list(range(len(first_records), target, PAGE_SIZE))
        sem = asyncio.Semaphore(concurrency)

        async def _fetch_page(offset: int) -> tuple[int, list[dict[str, Any]]]:
            batch_size = min(PAGE_SIZE, max_rows - offset)
            async with sem:
                data = await _request_with_retry(client, path, _build_params(offset, batch_size))
                recs = data.get("records", [])
                return offset, recs if isinstance(recs, list) else []

        results = await asyncio.gather(*(_fetch_page(off) for off in offsets), return_exceptions=True)

        failed_pages = 0
        ordered_pages: list[tuple[int, list[dict[str, Any]]]] = []
        for offset, res in zip(offsets, results):
            if isinstance(res, BaseException):
                failed_pages += 1
                logger.warning(
                    "Partial pagination failure on %s offset=%d: %s",
                    path,
                    offset,
                    _format_exception(res),
                )
            else:
                ordered_pages.append(res)

        ordered_pages.sort(key=lambda item: item[0])
        for _, recs in ordered_pages:
            all_records.extend(recs)

        if failed_pages:
            logger.warning(
                "Returning %d partial records for %s (%d/%d follow-up pages failed).",
                len(all_records),
                path,
                failed_pages,
                len(offsets),
            )

        return all_records[:max_rows], total


async def search_catalog_api(
    query: str,
    *,
    offset: int = 0,
    limit: int = 10,
    timeout: httpx.Timeout | float | None = None,
    retries: int = 0,
) -> dict[str, Any]:
    """Search the data.gov.in catalog listing API for datasets matching
    *query*.

    Uses a longer default read timeout (``CATALOG_LISTS_TIMEOUT``, 45s read)
    so larger ``/lists`` pages (``limit=50``/``100``) do not time out prematurely.
    """
    params: dict[str, Any] = {
        "api-key": _api_key(),
        "format": "json",
        "search": query,
        "offset": offset,
        "limit": min(limit, PAGE_SIZE),
    }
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
