"""
CLI catalog indexer for ``data.gov.in`` datasets.

Fetches catalog resource listings from ``api.data.gov.in`` (using the shared
HTTP/1.1 + browser ``User-Agent`` client with ``Retry-After`` handling) and
incrementally upserts them into the local SQLite FTS5 catalog cache with
checkpoint/resume support and accurate deduplicated counts.

Usage
-----
    datagov-sync-catalog --pages 10
    datagov-sync-catalog --pages 5 --query agriculture --db-path ./catalog.db
    datagov-sync-catalog --pages 20 --fresh
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from datagov_mcp.catalog import (
    CatalogEntry,
    _connect,
    _ensure_seed,
    _init_cache,
    _upsert_entries_stats,
    entry_from_api_record,
    get_db_path,
)
from datagov_mcp.client import PAGE_SIZE, search_catalog_api

logger = logging.getLogger(__name__)


def _extract_entries(payload: dict[str, Any]) -> list[CatalogEntry]:
    """Extract CatalogEntry objects from a catalog API response payload.

    Handles shifting endpoint schemas (``records`` / ``results`` / ``data``
    and varied field names) gracefully.
    """
    raw_items = (
        payload.get("records")
        or payload.get("results")
        or payload.get("data")
        or []
    )
    if not isinstance(raw_items, list):
        return []

    entries: list[CatalogEntry] = []
    for rec in raw_items:
        entry = entry_from_api_record(rec, source="api")
        if entry is not None:
            entries.append(entry)
    return entries


def _init_sync_state(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sync_state (
            query       TEXT PRIMARY KEY,
            next_offset INTEGER NOT NULL DEFAULT 0,
            updated_at  TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.commit()


def _get_checkpoint(conn: sqlite3.Connection, query: str) -> int:
    row = conn.execute(
        "SELECT next_offset FROM sync_state WHERE query = ?", (query,)
    ).fetchone()
    return int(row[0]) if row else 0


def _save_checkpoint(conn: sqlite3.Connection, query: str, next_offset: int) -> None:
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        INSERT INTO sync_state (query, next_offset, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(query) DO UPDATE SET
            next_offset = excluded.next_offset,
            updated_at = excluded.updated_at
        """,
        (query, max(0, next_offset), now),
    )
    conn.commit()


async def sync_catalog_with_stats(
    pages: int = 10,
    query: str = "",
    *,
    db_path: Path | str | None = None,
    resume: bool = True,
    max_consecutive_failures: int = 3,
    page_retries: int = 2,
) -> dict[str, int]:
    """Fetch up to *pages* pages of catalog listings and upsert into SQLite FTS5.

    Supports checkpoint/resume via ``sync_state``, bounded retry with ``429
    Retry-After`` (delegated to ``client.search_catalog_api``), continuation on
    isolated transient page errors, and accurate deduplicated counts.
    """
    target_path = Path(db_path) if db_path is not None else get_db_path()
    conn = _connect(target_path)
    stats = {
        "pages_attempted": 0,
        "pages_succeeded": 0,
        "pages_failed": 0,
        "raw_records_seen": 0,
        "unique_records_seen": 0,
        "inserted": 0,
        "updated": 0,
        "start_offset": 0,
        "next_offset": 0,
    }
    seen_ids: set[str] = set()
    consecutive_failures = 0

    try:
        _init_cache(conn)
        _init_sync_state(conn)
        _ensure_seed(conn)

        start_offset = _get_checkpoint(conn, query) if resume else 0
        stats["start_offset"] = start_offset
        stats["next_offset"] = start_offset

        for page in range(pages):
            offset = start_offset + (page * PAGE_SIZE)
            stats["pages_attempted"] += 1
            print(f"[Page {page + 1}/{pages}] Fetching offset={offset} query={query!r}...")
            try:
                payload = await search_catalog_api(
                    query,
                    offset=offset,
                    limit=PAGE_SIZE,
                    timeout=12.0,
                    retries=page_retries,
                )
            except Exception as exc:
                stats["pages_failed"] += 1
                consecutive_failures += 1
                print(
                    f"  -> Warning: page {page + 1} failed ({exc}) "
                    f"[{consecutive_failures}/{max_consecutive_failures} consecutive]."
                )
                if consecutive_failures >= max_consecutive_failures:
                    print("  -> Reached max consecutive failures; saving checkpoint and stopping.")
                    break
                continue

            consecutive_failures = 0
            entries = _extract_entries(payload)
            if not entries:
                print(f"  -> No more entries returned at page {page + 1}; done.")
                _save_checkpoint(conn, query, offset)
                stats["next_offset"] = offset
                break

            stats["pages_succeeded"] += 1
            stats["raw_records_seen"] += len(entries)
            for e in entries:
                seen_ids.add(e.resource_id)

            inserted, updated = _upsert_entries_stats(conn, entries)
            stats["inserted"] += inserted
            stats["updated"] += updated

            next_offset = offset + len(entries)
            _save_checkpoint(conn, query, next_offset)
            stats["next_offset"] = next_offset
            print(
                f"  -> Synced page: {inserted} new, {updated} updated "
                f"(unique this run: {len(seen_ids)})."
            )

            raw_total = payload.get("total")
            if raw_total is not None:
                try:
                    if next_offset >= int(raw_total):
                        print(f"  -> Reached reported total ({raw_total}); done.")
                        break
                except (TypeError, ValueError):
                    pass
    finally:
        stats["unique_records_seen"] = len(seen_ids)
        conn.close()

    return stats


async def sync_catalog(
    pages: int = 10,
    query: str = "",
    *,
    db_path: Path | str | None = None,
    resume: bool = True,
) -> int:
    """Fetch catalog pages and return the count of newly inserted unique datasets."""
    stats = await sync_catalog_with_stats(
        pages=pages,
        query=query,
        db_path=db_path,
        resume=resume,
    )
    return stats["inserted"]


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for ``datagov-sync-catalog``."""
    parser = argparse.ArgumentParser(
        prog="datagov-sync-catalog",
        description="Sync data.gov.in dataset catalog metadata into local SQLite FTS5 cache.",
    )
    parser.add_argument(
        "--pages",
        type=int,
        default=10,
        help="Number of 100-item catalog pages to fetch (default: 10).",
    )
    parser.add_argument(
        "--query",
        type=str,
        default="",
        help="Optional keyword query to filter catalog listings.",
    )
    parser.add_argument(
        "--db-path",
        type=str,
        default="",
        help="Optional SQLite DB path override (defaults to DATA_GOV_CATALOG_DB or ~/.datagov_mcp_cache.db).",
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Ignore saved checkpoint and start syncing from offset 0.",
    )
    parser.add_argument(
        "--max-failures",
        type=int,
        default=3,
        help="Maximum consecutive failed pages before aborting (default: 3).",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s | %(name)s | %(message)s")
    target_db = Path(args.db_path) if args.db_path.strip() else get_db_path()
    stats = asyncio.run(
        sync_catalog_with_stats(
            pages=max(1, args.pages),
            query=args.query,
            db_path=target_db,
            resume=not args.fresh,
            max_consecutive_failures=max(1, args.max_failures),
        )
    )
    print(
        f"Catalog sync complete: {stats['inserted']} inserted, {stats['updated']} updated, "
        f"{stats['unique_records_seen']} unique seen "
        f"(pages ok={stats['pages_succeeded']}, failed={stats['pages_failed']}, "
        f"next_offset={stats['next_offset']}, DB: {target_db})"
    )


if __name__ == "__main__":
    main()
