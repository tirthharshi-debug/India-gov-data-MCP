"""Tests for Wave 2 catalog and indexer upgrades."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from datagov_mcp import catalog, indexer
from datagov_mcp.catalog import (
    CatalogEntry,
    _connect,
    _init_cache,
    _load_bundled_snapshot,
    _upsert_entries_stats,
    get_db_path,
    search,
    search_local,
)
from datagov_mcp.indexer import sync_catalog_with_stats


class TestCatalogWave2:
    def test_bm25_prefix_and_or_fallback(self, tmp_path: Path) -> None:
        db = tmp_path / "cat.db"
        conn = _connect(db)
        try:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            assert mode.lower() == "wal"
            _init_cache(conn)
            entries = [
                CatalogEntry(
                    resource_id="r-title",
                    title="Gujarat Road Accident Statistics",
                    description="Annual state transport report",
                    sector="Transport",
                    source="api",
                    updated_at="2026-01-01",
                    field_names="state, year, accidents",
                    total_records=500,
                ),
                CatalogEntry(
                    resource_id="r-desc",
                    title="Annual Urban Mobility Review",
                    description="Covers bus routes and road accident prevention notes",
                    sector="Transport",
                    source="api",
                ),
                CatalogEntry(
                    resource_id="r-elec",
                    title="Statewise Electricity Generation",
                    description="Monthly megawatt output",
                    sector="Energy",
                    source="api",
                ),
            ]
            inserted, updated = _upsert_entries_stats(conn, entries)
            assert (inserted, updated) == (3, 0)
        finally:
            conn.close()

        # BM25: title match ranks above description-only match
        hits = search_local("road accident", limit=5, db_path=db)
        assert hits[0].resource_id == "r-title"
        assert hits[0].updated_at == "2026-01-01"
        assert hits[0].total_records == 500
        assert hits[1].resource_id == "r-desc"

        # Prefix matching: "electr" matches "Electricity"
        prefix_hits = search_local("electr", limit=5, db_path=db)
        assert [h.resource_id for h in prefix_hits] == ["r-elec"]

        # OR fallback: strict AND fails ("gujarat" + "nonexistentword"), OR returns r-title
        or_hits = search_local("gujarat nonexistentword", limit=5, db_path=db)
        assert any(h.resource_id == "r-title" for h in or_hits)

    def test_incremental_fts_update_and_delete(self, tmp_path: Path) -> None:
        db = tmp_path / "inc.db"
        conn = _connect(db)
        try:
            _init_cache(conn)
            _upsert_entries_stats(
                conn,
                [CatalogEntry(resource_id="r1", title="Alpha Solar Data", source="api")],
            )
            assert [e.resource_id for e in search_local("solar", db_path=db)] == ["r1"]

            # Update title incrementally via trigger
            inserted, updated = _upsert_entries_stats(
                conn,
                [CatalogEntry(resource_id="r1", title="Alpha Wind Data", source="api")],
            )
            assert (inserted, updated) == (0, 1)
            assert search_local("solar", db_path=db) == []
            assert [e.resource_id for e in search_local("wind", db_path=db)] == ["r1"]

            # Delete incrementally via trigger (verify directly on catalog_fts so
            # an empty catalog table does not trigger auto-seeding in search_local)
            conn.execute("DELETE FROM catalog WHERE resource_id = ?", ("r1",))
            conn.commit()
            remaining = conn.execute(
                "SELECT resource_id FROM catalog_fts WHERE catalog_fts MATCH '\"wind\"*'"
            ).fetchall()
            assert remaining == []
        finally:
            conn.close()

    def test_db_path_env_override_and_legacy_migration(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        legacy_db = tmp_path / "legacy.db"
        monkeypatch.setenv("DATA_GOV_CATALOG_DB", str(legacy_db))
        assert get_db_path() == legacy_db

        # Create old-schema table without metadata columns
        raw = sqlite3.connect(str(legacy_db))
        raw.execute(
            "CREATE TABLE catalog (resource_id TEXT PRIMARY KEY, title TEXT NOT NULL, "
            "description TEXT DEFAULT '', ministry TEXT DEFAULT '', sector TEXT DEFAULT '', "
            "source TEXT DEFAULT 'api')"
        )
        raw.execute(
            "INSERT INTO catalog VALUES ('old-1', 'Old Mandi Dataset', 'legacy row', '', 'Agri', 'api')"
        )
        raw.commit()
        raw.close()

        hits = search_local("mandi", limit=5)
        assert len(hits) == 1
        assert hits[0].resource_id == "old-1"
        assert hits[0].updated_at == ""
        assert hits[0].total_records is None

    def test_load_bundled_snapshot(self, tmp_path: Path) -> None:
        snap = tmp_path / "snapshot.db"
        sconn = _connect(snap)
        _init_cache(sconn)
        _upsert_entries_stats(
            sconn,
            [CatalogEntry(resource_id="snap-1", title="Snapshot Rainfall Data", source="snapshot")],
        )
        sconn.close()

        target = tmp_path / "runtime.db"
        tconn = _connect(target)
        try:
            _init_cache(tconn)
            loaded = _load_bundled_snapshot(tconn, snap)
            assert loaded == 1
        finally:
            tconn.close()

        assert [e.resource_id for e in search_local("rainfall", db_path=target)] == ["snap-1"]

    async def test_search_does_not_double_scan_local_on_remote_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = tmp_path / "no_double.db"
        monkeypatch.setenv("DATA_GOV_CATALOG_DB", str(db))
        real_search_local = catalog.search_local
        calls = 0

        def counting_local(query: str, limit: int = 10, **kwargs: Any) -> list[CatalogEntry]:
            nonlocal calls
            calls += 1
            return real_search_local(query, limit=limit, **kwargs)

        with (
            patch.object(catalog, "search_local", side_effect=counting_local),
            patch.object(
                catalog,
                "search_catalog_api",
                new=AsyncMock(side_effect=RuntimeError("network down")),
            ),
        ):
            results = await search("mandi", limit=10)

        assert len(results) >= 1
        assert calls == 1


class TestIndexerWave2:
    async def test_sync_continues_past_transient_failure_resumes_and_dedupes(
        self, tmp_path: Path
    ) -> None:
        db = tmp_path / "sync.db"
        seen_calls: list[tuple[int, int]] = []

        async def fake_api(
            query: str,
            *,
            offset: int = 0,
            limit: int = 100,
            timeout: float = 12.0,
            retries: int = 0,
        ) -> dict[str, Any]:
            seen_calls.append((offset, retries))
            if offset == 0:
                return {
                    "total": 400,
                    "records": [
                        {"resource_id": "id-1", "title": "Dataset One"},
                        {"resource_id": "id-2", "title": "Dataset Two"},
                        {"resource_id": "id-1", "title": "Dataset One Duplicate"},
                    ],
                }
            if offset == 3:
                raise RuntimeError("transient 503")
            if offset == 103:
                return {
                    "total": 400,
                    "records": [
                        {"resource_id": "id-2", "title": "Dataset Two Updated"},
                        {"resource_id": "id-3", "title": "Dataset Three"},
                    ],
                }
            return {"total": 400, "records": []}

        with patch.object(indexer, "search_catalog_api", side_effect=fake_api):
            stats = await sync_catalog_with_stats(
                pages=3,
                query="agri",
                db_path=db,
                resume=True,
                max_consecutive_failures=2,
                page_retries=2,
            )

        assert stats["pages_succeeded"] == 2
        assert stats["pages_failed"] == 1
        assert stats["unique_records_seen"] == 3
        assert stats["inserted"] == 3
        assert stats["updated"] == 1  # id-2 updated on page 3
        # Ensures indexer passes page_retries=2 so client Retry-After handling runs
        assert all(r == 2 for _, r in seen_calls)
        assert stats["next_offset"] == 3

        # Resume retries the first gap even after a later successful page.
        resumed_offsets: list[int] = []

        async def fake_resume(
            query: str, *, offset: int = 0, **kwargs: Any
        ) -> dict[str, Any]:
            resumed_offsets.append(offset)
            return {"total": 400, "records": []}

        with patch.object(indexer, "search_catalog_api", side_effect=fake_resume):
            await sync_catalog_with_stats(pages=1, query="agri", db_path=db, resume=True)

        assert resumed_offsets == [3]
