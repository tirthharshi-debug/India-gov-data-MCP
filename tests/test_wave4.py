"""Tests for Wave 4: annotations, prompts/resources, synonym search, time-series, and snapshot finalize."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from datagov_mcp import catalog, indexer, server
from datagov_mcp.analytics import compute_time_series_summary
from datagov_mcp.catalog import CatalogEntry, _connect, _init_cache, _upsert_entries_stats, get_sector_counts, search_local
from datagov_mcp.client import _request_api_key
from datagov_mcp.indexer import finalize_snapshot, sync_catalog_with_stats, sync_sector_weighted


class TestAnnotationsPromptsResourcesWave4:
    async def test_tool_annotations(self) -> None:
        tools = {t.name: t for t in await server.mcp.list_tools()}
        expected_read_only = {
            "search_catalog",
            "inspect_schema",
            "query_records",
            "aggregate_dataset",
            "join_on_geography",
            "get_citation",
            "find_filter_values",
            "time_series_summary",
        }
        assert expected_read_only.issubset(set(tools.keys()))
        assert "export_dataset" in tools

        for name in expected_read_only:
            ann = tools[name].annotations
            assert ann is not None
            assert ann.read_only_hint is True
            assert ann.open_world_hint is True

        export_ann = tools["export_dataset"].annotations
        assert export_ann is not None
        assert export_ann.read_only_hint is False
        assert export_ann.open_world_hint is True

    async def test_prompts_and_dataset_audit(self) -> None:
        prompts = await server.mcp.list_prompts()
        names = [p.name for p in prompts]
        assert "compare_states" in names
        assert "mandi_price_check" in names
        assert "dataset_audit" in names
        assert len(names) == len(set(names))

        text = server.dataset_audit("9ef84268-d588-465a-a308-a864a43d0070")
        assert "inspect_schema" in text
        assert "time_series_summary" in text
        assert "get_citation" in text

    def test_catalog_sectors_resource_normalizes_labels(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = tmp_path / "sectors.db"
        monkeypatch.setenv("DATA_GOV_CATALOG_DB", str(db))
        conn = _connect(db)
        try:
            _init_cache(conn)
            _upsert_entries_stats(
                conn,
                [
                    CatalogEntry(
                        resource_id="s1",
                        title="D1",
                        sector="Health, Family Welfare, health",
                        source="api",
                    ),
                    CatalogEntry(resource_id="s2", title="D2", sector="Health", source="api"),
                    CatalogEntry(resource_id="s3", title="D3", sector="All", source="api"),
                    CatalogEntry(resource_id="s4", title="D4", sector="", source="api"),
                ],
            )
        finally:
            conn.close()

        payload = json.loads(server.catalog_sectors_resource())
        assert payload["total_datasets"] == 4
        assert payload["unlabeled_count"] == 1
        assert payload["all_tag_count"] == 1
        sector_map = {item["sector"].lower(): item["count"] for item in payload["sectors"]}
        assert sector_map["health"] == 2
        assert sector_map["family welfare"] == 1

    async def test_dataset_schema_resource_cached_and_keyless(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server._clear_metadata_cache()
        monkeypatch.delenv("DATA_GOV_API_KEY", raising=False)
        token = _request_api_key.set("")
        try:
            # Keyless returns clear JSON message instead of raising
            keyless_raw = await server.dataset_schema_resource("res-w4-schema")
            keyless = json.loads(keyless_raw)
            assert keyless["error"] == "api_key_required"

            # Warm the real cache with an authenticated lookup, then drop credentials.
            with patch.object(server.client, "fetch_resource_info", new=AsyncMock(
                return_value={"total": 42, "records": [{"value": "sample"}]}
            )) as fetch:
                key = _request_api_key.set("mock-tenant")
                try:
                    schema = await server.inspect_schema("res-w4-schema")
                    assert schema["sample_rows"] == [{"value": "sample"}]
                finally:
                    _request_api_key.reset(key)
                assert (await server.inspect_schema("res-w4-schema")) == keyless
                assert json.loads(await server.dataset_schema_resource("res-w4-schema")) == keyless
                fetch.assert_awaited_once()
        finally:
            _request_api_key.reset(token)
            server._clear_metadata_cache()


class TestSynonymExpansionAndFiltersWave4:
    def test_two_pass_synonym_expansion_and_sector_ministry_filters(
        self, tmp_path: Path
    ) -> None:
        db = tmp_path / "syn.db"
        conn = _connect(db)
        try:
            _init_cache(conn)
            _upsert_entries_stats(
                conn,
                [
                    CatalogEntry(
                        resource_id="exact-1",
                        title="Education Spending Report",
                        description="Direct spending figures",
                        ministry="Ministry of Education",
                        sector="Education",
                        source="api",
                    ),
                    CatalogEntry(
                        resource_id="syn-1",
                        title="Union Ministry Capital Expenditure",
                        description="Annual outlay and allocation summary",
                        ministry="Ministry of Finance",
                        sector="Finance",
                        source="api",
                    ),
                    CatalogEntry(
                        resource_id="other-1",
                        title="Mandi APMC Commodity Prices",
                        description="Wholesale agriculture rates",
                        ministry="Ministry of Agriculture",
                        sector="Agriculture",
                        source="api",
                    ),
                ],
            )
        finally:
            conn.close()

        # Pass 1 exact hit ranks first, Pass 2 synonym ("spending" -> "expenditure") fills limit
        hits = search_local("spending", limit=5, db_path=db)
        ids = [h.resource_id for h in hits]
        assert ids[0] == "exact-1"
        assert "syn-1" in ids
        assert "other-1" not in ids

        # Sector filter narrows synonym hits
        filtered = search_local("spending", limit=5, sector="Finance", db_path=db)
        assert [h.resource_id for h in filtered] == ["syn-1"]

        # Ministry filter
        min_filtered = search_local("farm", limit=5, ministry="Agriculture", db_path=db)
        assert [h.resource_id for h in min_filtered] == ["other-1"]


class TestTimeSeriesSummaryWave4:
    def test_fy_parsing_missing_periods_and_zero_division(self) -> None:
        rows = [
            {"Year": "2020-21", "State": "A", "Revenue": "0"},
            {"Year": "2021-22", "State": "A", "Revenue": "100"},
            {"Year": "2021-22", "State": "B", "Revenue": "50"},
            {"Year": "2023-24", "State": "A", "Revenue": "225"},
        ]
        res = compute_time_series_summary(rows, period_column="Year", metric_column="Revenue", agg="sum")
        assert res["period_kind"] == "fy"
        assert res["missing_periods"] == ["2022-23"]
        assert res["periods_count"] == 3
        assert res["summary"]["min"] == 0.0
        assert res["summary"]["max"] == 225.0
        assert res["summary"]["avg"] == 125.0

        # Period 0 -> 150 must not divide by zero
        by_p = {r["period"]: r for r in res["series"]}
        assert by_p["2020-21"]["pct_change"] is None
        assert by_p["2021-22"]["value"] == 150.0
        assert by_p["2021-22"]["delta"] == 150.0
        assert by_p["2021-22"]["pct_change"] is None
        assert by_p["2023-24"]["delta"] == 75.0
        assert by_p["2023-24"]["pct_change"] == 50.0

    async def test_time_series_tool_handles_missing_api_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("DATA_GOV_API_KEY", raising=False)
        token = _request_api_key.set("")
        try:
            res = await server.time_series_summary("res-ts", "year", "value")
            assert res["error"] == "api_key_required"
        finally:
            _request_api_key.reset(token)


class TestIndexerWave4:
    async def test_indexer_uses_default_timeout_and_sector_weighted_dedupes(
        self, tmp_path: Path
    ) -> None:
        db = tmp_path / "weighted.db"
        captured_timeouts: list[Any] = []

        async def fake_api(query: str, *, offset: int = 0, limit: int = 100, retries: int = 0, **kwargs: Any) -> dict[str, Any]:
            captured_timeouts.append(kwargs.get("timeout"))
            return {
                "total": 2,
                "records": [
                    {"resource_id": "shared-1", "title": f"Shared {query}", "sector": "Agriculture"},
                    {"resource_id": f"uniq-{query}", "title": f"Unique {query}", "sector": query},
                ],
            }

        with patch.object(indexer, "search_catalog_api", side_effect=fake_api):
            stats = await sync_sector_weighted(
                db_path=db,
                queries=[("mandi", 1), ("rainfall", 1)],
                resume=False,
            )

        # No hardcoded timeout=12.0 override passed
        assert all(t is None for t in captured_timeouts)
        assert stats["inserted"] == 3  # shared-1 + uniq-mandi + uniq-rainfall
        assert stats["updated"] == 1   # shared-1 updated on second query

        # Finalize strips sync_state, exits WAL, and VACUUMs
        fin = finalize_snapshot(db)
        assert fin["row_count"] >= 3
        assert fin["file_size_bytes"] > 0

        conn = sqlite3.connect(str(db))
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        finally:
            conn.close()

        assert "sync_state" not in tables
        assert mode.lower() == "delete"
        assert not Path(f"{db}-wal").exists()
        assert not Path(f"{db}-shm").exists()
