"""
FastMCP server exposing 6 tools for India's Open Government Data portal.

Each tool is documented with rich docstrings so that an AI agent (Claude,
GPT, etc.) can discover datasets, inspect schemas, fetch records, run exact
aggregations, join datasets on geography, and produce citations — all
without hallucinating math or guessing column names.

Usage
-----
    # Run directly
    python -m datagov_mcp.server

    # Or via the installed entry-point
    india-gov-data-mcp

    # Inspect with FastMCP
    fastmcp list src/datagov_mcp/server.py
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any, ParamSpec, TypeVar

from dotenv import load_dotenv
from fastmcp import FastMCP
from mcp.types import ToolAnnotations

from datagov_mcp import catalog, client
from datagov_mcp.analytics import (
    aggregate,
    compute_time_series_summary,
    export_records,
    geographic_join_with_diagnostics,
    render_records_inline,
)
from datagov_mcp.client import MissingApiKeyError, _is_remote_http_mode
from datagov_mcp.normalizer import (
    build_column_mapping,
    get_canonical_state_map,
    infer_column_type,
    match_filter_values,
    normalize_geo_in_records,
    normalize_records_keys,
    resolve_unambiguous_filter,
    to_snake_case,
)

logger = logging.getLogger(__name__)

mcp = FastMCP(
    "india-gov-data-mcp",
    instructions=(
        "MCP server for India's Open Government Data portal (api.data.gov.in). "
        "Use `search_catalog` to discover datasets by keyword, `inspect_schema` "
        "to understand column names and types before querying, `find_filter_values` "
        "to resolve exact filter strings, `query_records` to fetch data with "
        "auto-pagination, `aggregate_dataset` for exact math, `join_on_geography` "
        "to merge two datasets on state/district, `export_dataset` to save "
        "CSV/JSON/Parquet locally, and `get_citation` for reproducible references."
    ),
)


REMOTE_EXPORT_MAX_ROWS = 500
_ANALYTICS_SLOT = asyncio.Semaphore(1)
_P = ParamSpec("_P")
_T = TypeVar("_T")


async def _run_analytics(func: Callable[_P, _T], *args: _P.args, **kwargs: _P.kwargs) -> _T:
    """Serialize in-memory jobs without blocking the event loop."""
    async with _ANALYTICS_SLOT:
        worker = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            # Cancelling the caller cannot stop a running thread. Keep its slot
            # until it exits so a disconnect cannot start overlapping databases.
            await asyncio.gather(worker, return_exceptions=True)
            raise


class _TTLCache:
    """Bounded thread-safe in-memory TTL cache with LRU eviction."""

    def __init__(self, max_size: int = 128, ttl_seconds: float = 300.0) -> None:
        self._max_size = max_size
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._store: OrderedDict[str, tuple[float, Any]] = OrderedDict()

    def get(self, key: str) -> Any | None:
        with self._lock:
            item = self._store.get(key)
            if item is None:
                return None
            expires_at, value = item
            if time.monotonic() >= expires_at:
                del self._store[key]
                return None
            self._store.move_to_end(key)
            return value

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self._store[key] = (time.monotonic() + self._ttl, value)
            self._store.move_to_end(key)
            while len(self._store) > self._max_size:
                self._store.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


_METADATA_CACHE = _TTLCache(max_size=128, ttl_seconds=300.0)
_CACHE_SALT = secrets.token_bytes(32)


def _metadata_scope(resource_id: str) -> str:
    """Require credentials before cache access and never retain a raw key."""
    client.validate_resource_id(resource_id)
    credential = client._api_key()
    scope = hashlib.blake2s(credential.encode(), key=_CACHE_SALT, digest_size=16).hexdigest()
    return f"{scope}:{resource_id}"


def _clear_metadata_cache() -> None:
    """Clear the in-memory schema/metadata TTL cache (used by tests)."""
    _METADATA_CACHE.clear()


def _missing_api_key_response() -> dict[str, str]:
    """Return an actionable BYOK/keyless message when no API key is configured."""
    return {
        "error": "api_key_required",
        "message": (
            "A data.gov.in API key (DATA_GOV_API_KEY) is required for live dataset queries. "
            "Without a key, you can still call `search_catalog` to browse the built-in seed "
            "catalog. To unlock live queries, register for a free key at https://www.data.gov.in/ "
            "and send it via `Authorization: Bearer <key>` or `X-API-Key: <key>` (remote HTTPS), "
            "or set `DATA_GOV_API_KEY` in your environment/.env (local stdio)."
        ),
        "keyless_alternative": "search_catalog",
        "register_url": "https://www.data.gov.in/",
    }


def _extract_column_values(records: list[dict[str, Any]], column: str) -> tuple[str, list[Any]]:
    """Extract values for *column* across all rows (exact or snake_case key)."""
    if not records:
        return column, []
    all_keys = list(dict.fromkeys(k for r in records for k in r.keys()))
    if column in all_keys:
        return column, [r.get(column) for r in records]

    target_snake = to_snake_case(column)
    for k in all_keys:
        if to_snake_case(k) == target_snake:
            return k, [r.get(k) for r in records]
    return column, []


async def _fetch_with_smart_filter_fallback(
    resource_id: str,
    filters: dict[str, str] | None,
    max_rows: int,
    *,
    offset: int = 0,
    contiguous_only: bool = False,
) -> tuple[client.FetchResult, dict[str, dict[str, str]]]:
    """Fetch records with *filters*; if 0 rows return, sample to map snake_case
    filter keys back to original API keys and resolve unambiguous filter values,
    then retry once."""
    async def fetch(selected: dict[str, str] | None) -> client.FetchResult:
        return await client.fetch_all_records(
            resource_id, filters=selected, max_rows=max_rows, offset=offset,
            contiguous_only=contiguous_only,
        )

    page = await fetch(filters)
    resolved_filters: dict[str, dict[str, str]] = {}

    if not page.records and filters and not page.total and page.completeness["complete"]:
        sample = await client.fetch_all_records(
            resource_id, filters=None, max_rows=300,
        )
        if sample.failed_pages or sample.deadline_reached:
            return client.FetchResult(
                [], 0, max_rows, offset, sample.failed_pages, sample.deadline_reached,
            ), resolved_filters
        sample_records = sample.records
        if sample_records:
            new_filters: dict[str, str] = {}
            for col, val in filters.items():
                resolved_col, col_vals = _extract_column_values(sample_records, col)
                resolved_val = resolve_unambiguous_filter(col_vals, val)
                final_val = resolved_val if resolved_val is not None else val
                new_filters[resolved_col] = final_val

                if resolved_col != col or final_val != val:
                    entry: dict[str, str] = {"original": val, "resolved": final_val}
                    if resolved_col != col:
                        entry["original_column"] = col
                        entry["resolved_column"] = resolved_col
                    resolved_filters[col] = entry

            if resolved_filters:
                page = await fetch(new_filters)

    return page, resolved_filters


_READ_ONLY_OPEN = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
_WRITE_OPEN = ToolAnnotations(readOnlyHint=False, openWorldHint=True)


# ------------------------------------------------------------------
# Tool 1: search_catalog
# ------------------------------------------------------------------


@mcp.tool(annotations=_READ_ONLY_OPEN)
async def search_catalog(
    query: str,
    limit: int = 10,
    sector: str | None = None,
    ministry: str | None = None,
) -> list[dict[str, Any]]:
    """Search data.gov.in for datasets by keyword.

    Uses exact/prefix FTS5 matching first, then domain synonym expansion when
    needed. Optionally filter by ``sector`` or ``ministry``.
    """
    limit = min(max(limit, 1), 50)
    return await catalog.search(query, limit=limit, sector=sector, ministry=ministry)


# ------------------------------------------------------------------
# Tool 2: inspect_schema
# ------------------------------------------------------------------


async def _inspect_schema_impl(resource_id: str) -> dict[str, Any]:
    try:
        scope = _metadata_scope(resource_id)
        cached_schema = _METADATA_CACHE.get(f"schema:{scope}")
        if cached_schema is not None:
            return cached_schema
        data = await client.fetch_resource_info(resource_id)
    except MissingApiKeyError:
        return _missing_api_key_response()

    records = data.get("records", [])
    total = int(data.get("total", data.get("count", 0)))
    field_meta = data.get("field", [])

    columns: list[dict[str, Any]] = []
    collisions: list[dict[str, str]] = []
    if records:
        all_keys = list(dict.fromkeys(k for r in records for k in r.keys()))
        key_map, collisions = build_column_mapping(all_keys)
        for key in all_keys:
            values = [r.get(key) for r in records]
            snake = key_map[key]
            col_type = infer_column_type(values, snake)
            distinct = sorted({str(v) for v in values if v is not None})[:15]
            columns.append({
                "original_name": key,
                "snake_name": snake,
                "inferred_type": col_type,
                "sample_values": distinct,
            })

    response: dict[str, Any] = {
        "resource_id": resource_id,
        "total_records": total,
        "columns": columns,
        "sample_rows": records[:5],
        "field_metadata": field_meta,
    }
    if collisions:
        response["column_collisions"] = collisions

    # Cache both full schema response and lightweight title metadata for citations
    _METADATA_CACHE.set(f"schema:{scope}", response)
    title = data.get("title", data.get("label", ""))
    if title:
        _METADATA_CACHE.set(f"title:{scope}", str(title))
    return response


@mcp.tool(annotations=_READ_ONLY_OPEN)
async def inspect_schema(resource_id: str) -> dict[str, Any]:
    """Inspect the schema of a data.gov.in resource before querying it."""
    return await _inspect_schema_impl(resource_id)


# ------------------------------------------------------------------
# Tool 3: query_records
# ------------------------------------------------------------------


@mcp.tool(annotations=_READ_ONLY_OPEN)
async def query_records(
    resource_id: str,
    filters: dict[str, str] | None = None,
    max_rows: int = 500,
    columns: list[str] | None = None,
    offset: int = 0,
) -> dict[str, Any]:
    """Fetch records from a data.gov.in resource with auto-pagination.

    Automatically paginates past the 100-row API limit in batches,
    normalizes field names to ``snake_case``, and canonicalizes Indian
    state/district names. Supports optional ``columns`` projection and
    ``offset`` cursor to limit LLM context usage.
    """
    max_rows = min(max(max_rows, 1), 5000)
    offset = max(offset, 0)

    try:
        page, resolved_filters = await _fetch_with_smart_filter_fallback(
            resource_id, filters=filters, max_rows=max_rows, offset=offset, contiguous_only=True,
        )
    except MissingApiKeyError:
        return _missing_api_key_response()

    records = page.records
    end = offset + len(records)
    next_offset = end if offset < end < page.total else None

    # Normalize keys consistently across all rows without overwriting collisions
    records, _, collisions = normalize_records_keys(records)

    # Normalize geography columns
    records = normalize_geo_in_records(records)

    # Optional column projection
    if columns:
        wanted = [to_snake_case(c) for c in columns if c and c.strip()]
        records = [{k: r.get(k) for k in wanted if k in r} for r in records]

    response: dict[str, Any] = {
        "resource_id": resource_id,
        **page.completeness,
        "offset": offset,
        "rows_returned": len(records),
        "has_more": next_offset is not None,
        "next_offset": next_offset,
        "records": records,
    }
    if collisions:
        response["column_collisions"] = collisions
    if resolved_filters:
        response["resolved_filters"] = resolved_filters
        response["note"] = (
            "Exact filter returned 0 rows; automatically resolved filter key/value(s) "
            "from dataset sample."
        )
    return response


# ------------------------------------------------------------------
# Tool 4: aggregate_dataset
# ------------------------------------------------------------------


@mcp.tool(annotations=_READ_ONLY_OPEN)
async def aggregate_dataset(
    resource_id: str,
    group_by: str | list[str],
    metric_column: str | None = None,
    operation: str = "sum",
    filters: dict[str, str] | None = None,
    top_n: int | None = None,
    order: str = "desc",
) -> dict[str, Any]:
    """Compute an exact aggregation over a data.gov.in dataset using DuckDB.

    Supports single or multiple ``group_by`` columns (list or comma-separated),
    optional ``metric_column`` when ``operation="count"``, ``top_n`` limiting,
    and ``order`` (``"asc"`` or ``"desc"``). Normalizes Indian State/District
    variants before grouping.
    """
    try:
        page, resolved_filters = await _fetch_with_smart_filter_fallback(
            resource_id, filters=filters, max_rows=5000,
        )
    except MissingApiKeyError:
        return _missing_api_key_response()

    records = page.records
    if not records:
        return {
            **page.completeness,
            "resource_id": resource_id,
            "operation": operation,
            "rows_aggregated": 0,
            "results": [],
            "note": "No records matched the given filters." if page.completeness["complete"] else "Fetch incomplete.",
        }

    result_rows = await _run_analytics(
        aggregate,
        records,
        group_by=group_by,
        metric_column=metric_column,
        operation=operation,  # type: ignore[arg-type]
        top_n=top_n,
        order=order,  # type: ignore[arg-type]
    )

    response: dict[str, Any] = {
        "resource_id": resource_id,
        "operation": operation,
        "group_by": group_by,
        "metric_column": metric_column,
        "order": order,
        "rows_aggregated": len(records),
        **page.completeness,
        "results": result_rows,
    }
    if top_n is not None:
        response["top_n"] = top_n
    if resolved_filters:
        response["resolved_filters"] = resolved_filters
        response["note"] = (
            "Exact filter returned 0 rows; automatically resolved unambiguous "
            "filter value(s) from dataset sample."
        )
    return response


# ------------------------------------------------------------------
# Tool 5: join_on_geography
# ------------------------------------------------------------------


@mcp.tool(annotations=_READ_ONLY_OPEN)
async def join_on_geography(
    resource_id_a: str,
    resource_id_b: str,
    geo_level: str = "state",
    filters_a: dict[str, str] | None = None,
    filters_b: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Join two data.gov.in datasets on normalized Indian geography.

    Normalizes state or district names in both datasets (e.g. maps
    ``"Bangalore"`` → ``"Bengaluru"``, ``"Orissa"`` → ``"Odisha"``)
    so they match, then performs an inner join via DuckDB.

    **Use case:** Combine AQI data with health data by state, or merge
    crop production with rainfall data by district.

    Parameters
    ----------
    resource_id_a : str
        First dataset ``resource_id``.
    resource_id_b : str
        Second dataset ``resource_id``.
    geo_level : str
        ``"state"`` or ``"district"`` (default ``"state"``).
    filters_a : dict, optional
        Filters for dataset A (original API column names).
    filters_b : dict, optional
        Filters for dataset B (original API column names).

    Returns
    -------
    dict
        ``joined_records`` — list of merged row dicts.
        ``rows_a`` / ``rows_b`` — source row counts.
        ``joined_rows`` — number of rows after the join.
    """
    try:
        page_a = await client.fetch_all_records(
            resource_id_a, filters=filters_a, max_rows=5000,
        )
        page_b = await client.fetch_all_records(
            resource_id_b, filters=filters_b, max_rows=5000,
        )
    except MissingApiKeyError:
        return _missing_api_key_response()

    records_a, records_b = page_a.records, page_b.records
    sources = {"a": page_a.completeness, "b": page_b.completeness}
    incomplete = any(source["truncated"] for source in sources.values())
    coverage = {
        "sources": sources,
        "complete": not incomplete,
        "truncated": incomplete,
        "deadline_reached": page_a.deadline_reached or page_b.deadline_reached,
        "total_available": (
            None if any(source["total_available"] is None for source in sources.values())
            else page_a.total + page_b.total
        ),
        **{key: sum(source[key] for source in sources.values())
           for key in ("requested_rows", "received_rows", "failed_page_count")},
    }
    if not records_a or not records_b:
        return {
            **coverage,
            "resource_id_a": resource_id_a,
            "resource_id_b": resource_id_b,
            "geo_level": geo_level,
            "rows_a": len(records_a),
            "rows_b": len(records_b),
            "joined_rows": 0,
            "joined_records": [],
            "note": "One or both datasets returned no records.",
        }

    diag = await _run_analytics(
        geographic_join_with_diagnostics, records_a, records_b, geo_level=geo_level
    )
    joined = diag["joined_records"]

    return {
        "resource_id_a": resource_id_a,
        "resource_id_b": resource_id_b,
        "geo_level": geo_level,
        "rows_a": len(records_a),
        "rows_b": len(records_b),
        "joined_rows": len(joined),
        **coverage,
        "complete": not (incomplete or diag["truncated"]),
        "truncated": incomplete or diag["truncated"],
        "matched_keys": diag["matched_keys"],
        "unmatched_a": diag["unmatched_a"],
        "unmatched_b": diag["unmatched_b"],
        "unmatched_a_count": diag["unmatched_a_count"],
        "unmatched_b_count": diag["unmatched_b_count"],
        "joined_records": joined,
    }


# ------------------------------------------------------------------
# Tool 6: get_citation
# ------------------------------------------------------------------


async def _build_citation(
    resource_id: str,
    filters: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build an official citation dict, reusing cached metadata when available."""
    client.validate_resource_id(resource_id)
    title = resource_id
    title_status = "unavailable"
    try:
        cache_key = f"title:{_metadata_scope(resource_id)}"
        cached_title = _METADATA_CACHE.get(cache_key)
        if cached_title:
            title = str(cached_title)
            title_status = "cached"
        else:
            data = await client.fetch_resource(resource_id, limit=1)
            fetched_title = data.get("title", data.get("label", ""))
            if fetched_title:
                title = str(fetched_title)
                title_status = "available"
                _METADATA_CACHE.set(cache_key, title)
    except MissingApiKeyError:
        title_status = "api_key_required"
    except Exception as exc:
        logger.debug("Could not fetch title for %s (%s)", resource_id, type(exc).__name__)

    retrieved_at = datetime.now(timezone.utc).isoformat()
    url = f"https://data.gov.in/resource/{resource_id}"

    filter_str = ""
    if filters:
        parts = [f"{k}={v}" for k, v in filters.items()]
        filter_str = f" [Filters: {', '.join(parts)}]"

    citation_text = (
        f'Government of India, Open Government Data Portal. '
        f'"{title}". '
        f'Resource ID: {resource_id}. '
        f'URL: {url}.{filter_str} '
        f'Retrieved: {retrieved_at}.'
    )

    return {
        "citation_text": citation_text,
        "resource_id": resource_id,
        "title": title,
        "title_status": title_status,
        "url": url,
        "filters_applied": str(filters) if filters else "none",
        "retrieved_at": retrieved_at,
    }


@mcp.tool(annotations=_READ_ONLY_OPEN)
async def get_citation(
    resource_id: str,
    filters: dict[str, str] | None = None,
) -> dict[str, str]:
    """Generate an official citation for a data.gov.in dataset.

    Returns a citation block including the dataset title, resource_id,
    portal URL, any applied filters, and the UTC timestamp of retrieval.
    Use this to attribute data properly in reports and answers.

    Parameters
    ----------
    resource_id : str
        Dataset ``resource_id``.
    filters : dict, optional
        Filters that were applied when the data was queried.

    Returns
    -------
    dict
        ``citation_text`` — human-readable citation string.
        ``resource_id`` — the dataset identifier.
        ``url`` — direct link to the dataset on data.gov.in.
        ``retrieved_at`` — ISO-8601 UTC timestamp.
    """
    return await _build_citation(resource_id, filters=filters)


# ------------------------------------------------------------------
# Tool 7: find_filter_values
# ------------------------------------------------------------------


@mcp.tool(annotations=_READ_ONLY_OPEN)
async def find_filter_values(
    resource_id: str,
    column: str,
    search_term: str,
    sample_size: int = 300,
) -> dict[str, Any]:
    """Discover exact, case-sensitive filter values for a dataset column.

    ``api.data.gov.in`` requires exact filter strings (for example
    ``"Bengal Gram(Gram)(Whole)"`` instead of ``"Gram"``, or
    ``"Kozhikode(Calicut)"`` instead of ``"Kozhikode"``).  Use this tool
    before ``query_records`` or ``aggregate_dataset`` whenever a filter
    value might have parenthetical suffixes or non-obvious casing.

    Parameters
    ----------
    resource_id : str
        Dataset ``resource_id`` from ``search_catalog``.
    column : str
        Column name to inspect (original API name or ``snake_case``).
    search_term : str
        Partial or approximate value to search for (e.g. ``"Gram"``).
    sample_size : int
        Number of rows to sample from the dataset (default 300, max 2000).

    Returns
    -------
    dict
        ``exact_matches``, ``matches`` (substring + fuzzy candidates),
        ``total_distinct``, and ``sample_rows_scanned``.
    """
    sample_size = min(max(sample_size, 1), 2000)
    try:
        page = await client.fetch_all_records(resource_id, max_rows=sample_size)
        records = page.records
    except MissingApiKeyError:
        return _missing_api_key_response()
    resolved_col, values = _extract_column_values(records, column)
    match_info = match_filter_values(values, search_term)

    return {
        "resource_id": resource_id,
        "column": resolved_col,
        "search_term": search_term,
        "sample_rows_scanned": len(records),
        **page.completeness,
        **match_info,
    }


# ------------------------------------------------------------------
# Tool 8: export_dataset
# ------------------------------------------------------------------


@mcp.tool(annotations=_WRITE_OPEN)
async def export_dataset(
    resource_id: str,
    output_path: str,
    format: str = "csv",
    filters: dict[str, str] | None = None,
    max_rows: int = 2000,
) -> dict[str, Any]:
    """Export records from a data.gov.in resource to CSV, JSON, or Parquet.

    Normalizes column names to ``snake_case``, canonicalizes Indian
    state/district names, creates parent directories if needed, and
    returns file metadata plus an official citation.

    Parameters
    ----------
    resource_id : str
        Dataset ``resource_id`` from ``search_catalog``.
    output_path : str
        Destination file path (e.g. ``"exports/mandi_prices.parquet"``).
    format : str
        Output format: ``"csv"``, ``"json"``, or ``"parquet"`` (default ``"csv"``).
    filters : dict, optional
        Column-value filters (original API column names).
    max_rows : int
        Maximum rows to fetch and export (default 2000, max 10000).

    Returns
    -------
    dict
        ``output_path``, ``format``, ``rows_exported``, ``file_size_bytes``,
        ``total_available``, and ``citation``.
    """
    remote_mode = _is_remote_http_mode()
    if remote_mode:
        max_rows = min(max(max_rows, 1), REMOTE_EXPORT_MAX_ROWS)
    else:
        max_rows = min(max(max_rows, 1), 10000)

    try:
        page, resolved_filters = await _fetch_with_smart_filter_fallback(
            resource_id, filters=filters, max_rows=max_rows,
        )
    except MissingApiKeyError:
        return _missing_api_key_response()

    records = page.records
    if not records and (page.failed_pages or page.deadline_reached):
        return {"resource_id": resource_id, "error": "fetch_incomplete", **page.completeness}
    if remote_mode:
        export_info = await _run_analytics(render_records_inline, records, fmt=format)
    else:
        export_info = await _run_analytics(export_records, records, output_path=output_path, fmt=format)
    citation_info = await _build_citation(resource_id, filters=filters)

    result: dict[str, Any] = {
        **export_info,
        "resource_id": resource_id,
        **page.completeness,
        "citation": citation_info["citation_text"],
    }
    if resolved_filters:
        result["resolved_filters"] = resolved_filters
    return result


# ------------------------------------------------------------------
# Tool 9: time_series_summary
# ------------------------------------------------------------------


@mcp.tool(annotations=_READ_ONLY_OPEN)
async def time_series_summary(
    resource_id: str,
    period_column: str,
    metric_column: str,
    agg: str = "sum",
    filters: dict[str, str] | None = None,
    limit: int = 1000,
) -> dict[str, Any]:
    """Compute a DuckDB time-series summary for a data.gov.in resource.

    Normalizes common period formats (``2023-24``, ``2023``, ``YYYY-MM``,
    ISO/DMY dates), pre-aggregates per period, computes ``LAG()`` delta and
    percent change safely via ``NULLIF``, returns ``min``/``max``/``avg``,
    and detects missing periods for regular annual/FY/monthly sequences.
    """
    max_rows = min(max(limit, 1), 5000)
    try:
        page, resolved_filters = await _fetch_with_smart_filter_fallback(
            resource_id, filters=filters, max_rows=max_rows,
        )
    except MissingApiKeyError:
        return _missing_api_key_response()

    summary = await _run_analytics(
        compute_time_series_summary,
        page.records,
        period_column=period_column,
        metric_column=metric_column,
        agg=agg,  # type: ignore[arg-type]
    )
    response: dict[str, Any] = {
        "resource_id": resource_id,
        **page.completeness,
        **summary,
    }
    if resolved_filters:
        response["resolved_filters"] = resolved_filters
    return response


# ------------------------------------------------------------------
# MCP Resources
# ------------------------------------------------------------------


@mcp.resource("datagov://geography/states")
def geography_states_resource() -> str:
    """Canonical 36 Indian States/UTs and known spelling/legacy variants."""
    return json.dumps(get_canonical_state_map(), indent=2, ensure_ascii=False)


@mcp.resource("datagov://catalog/featured")
def featured_catalog_resource() -> str:
    """Curated featured datasets from data.gov.in."""
    return json.dumps(
        [entry.to_dict() for entry in catalog.SEED_INDEX],
        indent=2,
        ensure_ascii=False,
    )


@mcp.resource("datagov://catalog/sectors")
def catalog_sectors_resource() -> str:
    """Normalized, tokenized sector counts from the local catalog SQLite DB."""
    return json.dumps(catalog.get_sector_counts(), indent=2, ensure_ascii=False)


@mcp.resource("datagov://dataset/{resource_id}/schema")
async def dataset_schema_resource(resource_id: str) -> str:
    """Cached or live schema metadata for a data.gov.in resource."""
    schema = await _inspect_schema_impl(resource_id)
    return json.dumps(schema, indent=2, ensure_ascii=False)


# ------------------------------------------------------------------
# MCP Prompts
# ------------------------------------------------------------------


def _prompt_text(value: str, limit: int = 128) -> str:
    """Keep untrusted prompt arguments on a single bounded printable line."""
    return "".join(ch if ch.isprintable() else " " for ch in value[:limit]).strip()


@mcp.prompt()
def compare_states(topic: str, state_a: str, state_b: str) -> str:
    """Guide the assistant to compare two Indian states on a public data topic."""
    topic = _prompt_text(topic, 256)
    state_a, state_b = _prompt_text(state_a), _prompt_text(state_b)
    return (
        f"Compare **{state_a}** and **{state_b}** on the topic: **{topic}**.\n\n"
        "Follow these steps strictly using the `india-gov-data-mcp` tools:\n"
        f"1. Call `search_catalog(query={topic!r})` to find the most relevant `resource_id`.\n"
        "2. Call `inspect_schema(resource_id=...)` to verify exact column names, types, and state casing.\n"
        "3. Call `aggregate_dataset(resource_id=..., group_by='state', metric_column=..., operation=...)` "
        "(or the exact snake_case state column) to compute deterministic metrics without mental math.\n"
        f"4. Compare the figures for {state_a} and {state_b}, noting any data caveats.\n"
        "5. Call `get_citation(resource_id=...)` and include the official data.gov.in citation at the end."
    )


@mcp.prompt()
def mandi_price_check(commodity: str, state: str = "Gujarat") -> str:
    """Guide the assistant to inspect and aggregate daily APMC mandi prices."""
    commodity, state = _prompt_text(commodity), _prompt_text(state)
    mandi_rid = "9ef84268-d588-465a-a308-a864a43d0070"
    return (
        f"Check daily wholesale mandi prices for **{commodity}** in **{state}**.\n\n"
        "Follow these steps strictly using the `india-gov-data-mcp` tools:\n"
        f"1. Call `inspect_schema(resource_id={mandi_rid!r})` to confirm column names.\n"
        f"2. Call `find_filter_values(resource_id={mandi_rid!r}, column='commodity', search_term={commodity!r})` "
        "to resolve the exact API commodity spelling (e.g. parenthetical varieties).\n"
        f"3. Call `aggregate_dataset(resource_id={mandi_rid!r}, group_by='district', "
        "metric_column='modal_price', operation='avg', "
        f"filters={{'state': {state!r}, 'commodity': '<resolved_commodity>'}})` "
        "to compute district-wise average modal prices.\n"
        f"4. Call `get_citation(resource_id={mandi_rid!r})` and include the official citation."
    )


@mcp.prompt()
def dataset_audit(resource_id: str) -> str:
    """Guide the assistant to audit a data.gov.in dataset for schema, coverage, and caveats."""
    resource_id = _prompt_text(resource_id)
    return (
        f"Audit the `data.gov.in` dataset **`{resource_id}`**.\n\n"
        "Follow these steps using the `india-gov-data-mcp` tools:\n"
        f"1. Call `inspect_schema(resource_id={resource_id!r})` to review columns, inferred types, "
        "`total_records`, and any `column_collisions`.\n"
        f"2. Call `query_records(resource_id={resource_id!r}, max_rows=20)` to inspect actual row "
        "values, missing/NA markers, and geographic spelling variants.\n"
        "3. If a date/year/FY column exists, call `time_series_summary(...)` to detect missing periods "
        "and period-over-period anomalies.\n"
        f"4. Call `get_citation(resource_id={resource_id!r})` and summarize dataset quality, caveats, "
        "and official provenance."
    )


# ------------------------------------------------------------------
# Entry-point
# ------------------------------------------------------------------


def main() -> None:
    """Launch the MCP server (called by ``india-gov-data-mcp`` CLI entry-point)."""
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(name)s | %(message)s")
    client.configure_http_logging()
    mcp.run()


if __name__ == "__main__":
    main()
