"""CLI indexer (``datagov-sync-catalog``) syncing ``api.data.gov.in`` listings into SQLite FTS5."""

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
    SEED_INDEX,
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

# Single-keyword domain queries ordered by updated_date desc on /lists.
# Core topics requested for balanced, recent snapshots.
SECTOR_WEIGHTED_QUERIES: list[tuple[str, int]] = [
    ("health", 3),
    ("education", 3),
    ("finance", 2),
    ("agriculture", 2),
    ("water", 2),
    ("economy", 2),
    ("census", 2),
    ("nfhs", 2),
    ("udise", 2),
    ("ayushman", 2),
    ("budget", 2),
    ("employment", 2),
    ("literacy", 2),
    ("srs", 1),
    ("mandi", 2),
    ("air quality", 2),
    ("rainfall", 2),
    ("accident", 2),
    ("railway", 2),
    ("electricity", 2),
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
    page_delay: float = 0.0,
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
            if page_delay > 0 and page + 1 < pages:
                await asyncio.sleep(page_delay)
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
    page_delay: float = 0.0,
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
            page_delay=page_delay,
        )
        for key in ("pages_attempted", "pages_succeeded", "pages_failed", "inserted", "updated", "rejected_entries", "raw_records_seen"):
            totals[key] += st[key]
    return totals


def freshness_report(db_path: Path | str) -> dict[str, Any]:
    """Compute integrity and year-bucket freshness stats for a catalog snapshot."""
    path = Path(db_path)
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10.0)
    try:
        integrity = conn.execute("PRAGMA integrity_check;").fetchall()
        if integrity != [("ok",)]:
            raise RuntimeError(f"SQLite integrity check failed: {integrity}")
        total = int(conn.execute("SELECT COUNT(*) FROM catalog").fetchone()[0])
        oldest, newest = conn.execute(
            "SELECT MIN(updated_at), MAX(updated_at) FROM catalog WHERE updated_at != ''"
        ).fetchone()
        b_2023_2026 = int(
            conn.execute(
                "SELECT COUNT(*) FROM catalog WHERE SUBSTR(updated_at, 1, 4) BETWEEN '2023' AND '2026'"
            ).fetchone()[0]
        )
        b_2019_2022 = int(
            conn.execute(
                "SELECT COUNT(*) FROM catalog WHERE SUBSTR(updated_at, 1, 4) BETWEEN '2019' AND '2022'"
            ).fetchone()[0]
        )
        b_pre_2019 = int(
            conn.execute(
                "SELECT COUNT(*) FROM catalog WHERE updated_at != '' AND SUBSTR(updated_at, 1, 4) < '2019'"
            ).fetchone()[0]
        )
        undated = int(
            conn.execute(
                "SELECT COUNT(*) FROM catalog WHERE updated_at IS NULL OR updated_at = ''"
            ).fetchone()[0]
        )
        # Smoke-check FTS5 index consistency
        fts_ok = conn.execute("SELECT COUNT(*) FROM catalog_fts").fetchone()[0] == total
    finally:
        conn.close()
    if not fts_ok:
        raise RuntimeError("FTS5 row count does not match catalog table.")
    return {
        "db_path": str(path),
        "total_rows": total,
        "oldest_updated_at": oldest,
        "newest_updated_at": newest,
        "buckets": {
            "2023-2026": b_2023_2026,
            "2019-2022": b_2019_2022,
            "pre-2019": b_pre_2019,
            "undated": undated,
        },
        "file_size_bytes": path.stat().st_size,
    }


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
    parser.add_argument(
        "--page-delay",
        type=float,
        default=0.35,
        help="Seconds to pause between page requests for polite rate limiting (default: 0.35).",
    )
    parser.add_argument(
        "--atomic-swap",
        action="store_true",
        help="Build into a temporary DB, verify integrity + FTS5, finalize, then replace --db-path.",
    )
    args = parser.parse_args(argv)

    load_dotenv()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s | %(name)s | %(message)s")
    target_db = Path(args.db_path) if args.db_path.strip() else get_db_path()
    build_db = target_db.with_suffix(target_db.suffix + ".tmp") if args.atomic_swap else target_db
    if args.atomic_swap:
        reject_links(target_db.absolute())
        reject_links(build_db.absolute())
        for suffix in ("", "-wal", "-shm", "-journal"):
            candidate = Path(f"{build_db}{suffix}")
            if candidate.exists():
                candidate.unlink()
        seed_conn = _connect(build_db)
        try:
            _init_cache(seed_conn)
            _upsert_entries_stats(seed_conn, SEED_INDEX)
        finally:
            seed_conn.close()

    if args.sector_weighted:
        stats = asyncio.run(
            sync_sector_weighted(
                db_path=build_db,
                resume=not args.fresh and not args.atomic_swap,
                max_consecutive_failures=max(1, args.max_failures),
                page_delay=max(0.0, args.page_delay),
            )
        )
        print(
            f"Sector-weighted sync results: {stats['inserted']} inserted, "
            f"{stats['updated']} updated across {stats['queries_run']} queries "
            f"(pages ok={stats['pages_succeeded']}, failed={stats['pages_failed']}, DB: {build_db})"
        )
    else:
        stats = asyncio.run(
            sync_catalog_with_stats(
                pages=max(1, args.pages),
                query=args.query,
                db_path=build_db,
                resume=not args.fresh and not args.atomic_swap,
                max_consecutive_failures=max(1, args.max_failures),
                page_delay=max(0.0, args.page_delay),
            )
        )
        print(
            f"Catalog sync results: {stats['inserted']} inserted, {stats['updated']} updated, "
            f"{stats['unique_records_seen']} unique seen "
            f"(pages ok={stats['pages_succeeded']}, failed={stats['pages_failed']}, "
            f"next_offset={stats['next_offset']}, DB: {build_db})"
        )

    if not stats["pages_succeeded"]:
        raise SystemExit("Catalog sync failed: no pages were successfully indexed.")

    if args.finalize or args.atomic_swap:
        summary = finalize_snapshot(build_db)
        print(
            f"Snapshot finalized: {summary['row_count']} rows, "
            f"{summary['file_size_bytes']} bytes ({summary['db_path']})"
        )
        report = freshness_report(build_db)
        print(
            f"Freshness report: total={report['total_rows']} | "
            f"oldest={report['oldest_updated_at']} | newest={report['newest_updated_at']} | "
            f"buckets={report['buckets']}"
        )
        if args.atomic_swap:
            os.replace(build_db, target_db)
            print(f"Atomically swapped verified snapshot into {target_db}")


if __name__ == "__main__":
    main()
