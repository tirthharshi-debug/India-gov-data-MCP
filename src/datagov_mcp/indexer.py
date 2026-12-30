"""
CLI catalog indexer for ``data.gov.in`` datasets.

Fetches catalog resource listings from ``api.data.gov.in`` (using the shared
HTTP/1.1 + browser ``User-Agent`` client with 45s default ``/lists`` timeout
and ``Retry-After`` handling) and incrementally upserts them into the local
SQLite FTS5 catalog cache.

Usage
-----
    datagov-sync-catalog --pages 10
    datagov-sync-catalog --pages 5 --query agriculture --db-path ./catalog.db
    datagov-sync-catalog --sector-weighted --finalize --db-path ./catalog_snapshot.db
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from datagov_mcp._paths import reject_links
from datagov_mcp.catalog import (
    CatalogEntry,
    _connect,
    _ensure_seed,
    _init_cache,
    _upsert_entries_stats,
    entry_from_api_record,
    get_db_path,
    is_junk_entry,
)
from datagov_mcp.client import PAGE_SIZE, search_catalog_api

logger = logging.getLogger(__name__)

# Curated high-demand domain queries and default page budgets for balanced snapshots
SECTOR_WEIGHTED_QUERIES: list[tuple[str, int]] = [
    ("mandi prices", 3),
    ("road accidents", 3),
    ("literacy", 2),
    ("literacy rate census", 2),
    ("education budget", 2),
    ("health hospital", 3),
    ("NFHS health", 3),
    ("SRS sample registration", 2),
    ("air quality AQI", 3),
    ("rainfall", 2),
    ("GDP", 2),
    ("census population", 2),
    ("railways", 2),
    ("electricity power", 2),
]


def _raw_page(payload: dict[str, Any]) -> list[Any]:
    for field in ("records", "results", "data"):
        if isinstance(payload.get(field), list):
            return payload[field]
    raise ValueError("Catalog page has no record array")


def _extract_entries(payload: dict[str, Any]) -> list[CatalogEntry]:
    raw_items = _raw_page(payload)
    entries: list[CatalogEntry] = []
    for rec in raw_items:
        entry = entry_from_api_record(rec, source="api")
        if entry is not None and not is_junk_entry(entry):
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
    """Fetch up to *pages* pages of catalog listings and upsert into SQLite FTS5."""
    target_path = Path(db_path) if db_path is not None else get_db_path()
    conn = _connect(target_path)
    stats = {
        "pages_attempted": 0,
        "pages_succeeded": 0,
        "pages_failed": 0,
        "raw_records_seen": 0,
        "rejected_entries": 0,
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

        if not resume:
            _save_checkpoint(conn, query, 0)
        offset = start_offset
        for page in range(pages):
            stats["pages_attempted"] += 1
            print(f"[Page {page + 1}/{pages}] Fetching offset={offset} query={query!r}...")
            try:
                # Uses client.CATALOG_LISTS_TIMEOUT (45s read default)
                payload = await search_catalog_api(
                    query,
                    offset=offset,
                    limit=PAGE_SIZE,
                    retries=page_retries,
                )
                raw_items = _raw_page(payload)
            except Exception as exc:
                # Probe later pages, but leave the durable checkpoint at the first gap.
                offset += PAGE_SIZE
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
            if not raw_items:
                print(f"  -> No more entries returned at page {page + 1}; done.")
                break

            stats["pages_succeeded"] += 1
            stats["raw_records_seen"] += len(raw_items)
            stats["rejected_entries"] += len(raw_items) - len(entries)
            for e in entries:
                seen_ids.add(e.resource_id)

            inserted, updated = _upsert_entries_stats(conn, entries)
            stats["inserted"] += inserted
            stats["updated"] += updated

            offset += len(raw_items)
            if not stats["pages_failed"]:
                _save_checkpoint(conn, query, offset)
                stats["next_offset"] = offset
            print(
                f"  -> Synced page: {inserted} new, {updated} updated "
                f"(unique this run: {len(seen_ids)})."
            )

            raw_total = payload.get("total")
            if raw_total is not None:
                try:
                    if offset >= int(raw_total):
                        print(f"  -> Reached reported total ({raw_total}); done.")
                        break
                except (TypeError, ValueError):
                    pass
    finally:
        stats["unique_records_seen"] = len(seen_ids)
        conn.close()

    return stats


async def sync_sector_weighted(
    *,
    db_path: Path | str | None = None,
    queries: list[tuple[str, int]] | None = None,
    resume: bool = True,
    max_consecutive_failures: int = 3,
    page_retries: int = 2,
) -> dict[str, Any]:
    """Run curated high-demand domain queries into a single deduplicated DB."""
    plan = queries if queries is not None else SECTOR_WEIGHTED_QUERIES
    totals = {
        "queries_run": 0,
        "rejected_entries": 0,
        "raw_records_seen": 0,
        "pages_attempted": 0,
        "pages_succeeded": 0,
        "pages_failed": 0,
        "inserted": 0,
        "updated": 0,
    }
    for q, page_count in plan:
        totals["queries_run"] += 1
        print(f"\n=== Sector query {totals['queries_run']}/{len(plan)}: {q!r} ({page_count} pages) ===")
        st = await sync_catalog_with_stats(
            pages=page_count,
            query=q,
            db_path=db_path,
            resume=resume,
            max_consecutive_failures=max_consecutive_failures,
            page_retries=page_retries,
        )
        for key in ("pages_attempted", "pages_succeeded", "pages_failed", "inserted", "updated", "rejected_entries", "raw_records_seen"):
            totals[key] += st[key]
    return totals


def finalize_snapshot(db_path: Path | str) -> dict[str, Any]:
    """Strip ``sync_state``, switch out of WAL mode, and ``VACUUM`` for packaging."""
    path = Path(db_path)
    reject_links(path.absolute())
    sidecars = [Path(f"{path}{suffix}") for suffix in ("-wal", "-shm", "-journal")]
    for sidecar in sidecars:
        reject_links(sidecar.absolute())
    conn = sqlite3.connect(str(path), timeout=10.0)
    try:
        checkpoint = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if not checkpoint or checkpoint[0] != 0:
            raise RuntimeError("SQLite WAL checkpoint failed or is busy; snapshot not finalized.")
        mode = conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        if not mode or mode[0].lower() != "delete":
            raise RuntimeError("SQLite could not leave WAL mode; snapshot not finalized.")
        conn.execute("DROP TABLE IF EXISTS sync_state")
        conn.commit()
        conn.execute("VACUUM")
        row_count = conn.execute("SELECT COUNT(*) FROM catalog").fetchone()[0]
    finally:
        conn.close()

    # Only SQLite can safely remove its own sidecars. Never unlink another writer's WAL.
    if any(os.path.lexists(sidecar) for sidecar in sidecars):
        raise RuntimeError("SQLite sidecars remain after closing the snapshot.")

    return {
        "db_path": str(path),
        "row_count": int(row_count),
        "file_size_bytes": path.stat().st_size,
    }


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
    parser.add_argument(
        "--sector-weighted",
        action="store_true",
        help="Sync curated high-demand domain queries into one deduplicated DB.",
    )
    parser.add_argument(
        "--finalize",
        action="store_true",
        help="Drop sync_state, switch out of WAL mode, and VACUUM the DB for packaging.",
    )
    args = parser.parse_args(argv)

    load_dotenv()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s | %(name)s | %(message)s")
    target_db = Path(args.db_path) if args.db_path.strip() else get_db_path()

    if args.sector_weighted:
        stats = asyncio.run(
            sync_sector_weighted(
                db_path=target_db,
                resume=not args.fresh,
                max_consecutive_failures=max(1, args.max_failures),
            )
        )
        print(
            f"Sector-weighted sync results: {stats['inserted']} inserted, "
            f"{stats['updated']} updated across {stats['queries_run']} queries "
            f"(pages ok={stats['pages_succeeded']}, failed={stats['pages_failed']}, DB: {target_db})"
        )
    else:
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
            f"Catalog sync results: {stats['inserted']} inserted, {stats['updated']} updated, "
            f"{stats['unique_records_seen']} unique seen "
            f"(pages ok={stats['pages_succeeded']}, failed={stats['pages_failed']}, "
            f"next_offset={stats['next_offset']}, DB: {target_db})"
        )

    if not stats["pages_succeeded"]:
        raise SystemExit("Catalog sync failed: no pages were successfully indexed.")

    if args.finalize:
        summary = finalize_snapshot(target_db)
        print(
            f"Snapshot finalized: {summary['row_count']} rows, "
            f"{summary['file_size_bytes']} bytes ({summary['db_path']})"
        )


if __name__ == "__main__":
    main()
