"""Unit tests for Bearer deduplication, catalog quality ranking, and 0-row diagnostics."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

from datagov_mcp import catalog, client, indexer, server
from datagov_mcp.server_http import _extract_api_key


class TestBearerDeduplication:
    def test_single_bearer_prefix(self) -> None:
        headers = [(b"authorization", b"Bearer my-secret-key")]
        assert _extract_api_key(headers) == "my-secret-key"

    def test_duplicate_bearer_prefix_case_insensitive(self) -> None:
        headers = [(b"authorization", b"Bearer bearer  my-secret-key ")]
        assert _extract_api_key(headers) == "my-secret-key"

    def test_triple_bearer_prefix(self) -> None:
        headers = [(b"authorization", b"bearer Bearer BEARER abc123")]
        assert _extract_api_key(headers) == "abc123"

    def test_empty_after_duplicate_bearer_falls_back(self) -> None:
        headers = [
            (b"authorization", b"Bearer Bearer   "),
            (b"x-api-key", b"fallback-key"),
        ]
        assert _extract_api_key(headers) == "fallback-key"


class TestCatalogQualityFilteringAndRanking:
    def test_is_junk_entry_filters_obvious_junk_without_false_positives(self) -> None:
        junk = [
            catalog.CatalogEntry("zak0o6qp5pncnqjawk6n2ggo50waenqo", "test"),
            catalog.CatalogEntry("2tubi79gtxb8n9uisvqjpo0o38dd6ycz", "Sample Data11111"),
            catalog.CatalogEntry("vs17a72ll20a48i57culugq2gbkr8rcw", "Sample Data for Stacked Chart"),
            catalog.CatalogEntry("jhtjhy3nxk3epyrzo4jga21t1319lksx", "dummy"),
            catalog.CatalogEntry("rch82h333xq8p9fx2a8g16qmveueui3i", "ASDFGH"),
            catalog.CatalogEntry("4t8py827fr5s46evvkgcyeqde50mhinr", "my test data"),
            catalog.CatalogEntry("t90jczeh0xxf665u9yj7xzkcntzw90gc", "save test"),
        ]
        legit = [
            catalog.CatalogEntry("crime", "sample-data-crime"),
            catalog.CatalogEntry("interviews", "Sample data from household health interviews"),
            catalog.CatalogEntry(
                "9184571c-ad14-40c9-919a-72f2c4b9a2ee",
                "Basic Literacy Assessment Test under Saakshar Bharat",
                ministry="Rajya Sabha",
                sector="Education",
            ),
            catalog.CatalogEntry(
                "2f0d2ce7-6fe2-4222-92b2-7c6e9004a31e",
                "Details of National Eligibility Test (NET) Qualified candidates",
                ministry="Rajya Sabha",
                sector="Education",
            ),
            catalog.CatalogEntry(
                "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                "Sample Registration System (SRS) Statistical Report",
                ministry="Ministry of Home Affairs",
                sector="Health",
            ),
            catalog.CatalogEntry(
                "nw7ukbub2c8cgkegb5gbr2p5cghd2ev3",
                "Drinking Water Facility - Based on Sample Survey",
            ),
        ]
        for entry in junk:
            assert catalog.is_junk_entry(entry), f"Expected junk: {entry.title!r}"
        for entry in legit:
            assert not catalog.is_junk_entry(entry), f"False positive: {entry.title!r}"

    def test_search_local_drops_junk_and_ranks_official_uuid_first(self, tmp_path: Path) -> None:
        db = tmp_path / "catalog.db"
        entries = [
            catalog.CatalogEntry(
                "j5zx3alaxs8y63r2jh0w97b4yyqcat0r",
                "literacy",
                ministry="",
                sector="",
                source="api",
            ),
            catalog.CatalogEntry(
                "nsj64f5okvjkiwgn0fsicqtn18w6c1l3",
                "State-wise Literacy Rate - 2011",
                ministry="",
                sector="",
                source="api",
            ),
            catalog.CatalogEntry(
                "zak0o6qp5pncnqjawk6n2ggo50waenqo",
                "test literacy sample data",
                ministry="",
                sector="",
                source="api",
            ),
            catalog.CatalogEntry(
                "a3ddc24d-80df-45a3-a3d3-7c3c0ea2d51c",
                "State-wise Literacy Rate (Census 2011)",
                ministry="Ministry of Home Affairs",
                sector="Education",
                source="api",
            ),
        ]
        catalog._cache_entries(entries, db_path=db)

        results = catalog.search_local("literacy rate", limit=5, db_path=db)
        titles = [r.title for r in results]
        assert "test literacy sample data" not in titles
        assert results[0].resource_id == "a3ddc24d-80df-45a3-a3d3-7c3c0ea2d51c"

    def test_indexer_extract_entries_skips_junk(self) -> None:
        payload = {
            "records": [
                {"index_name": "abc123", "title": "test 2"},
                {"index_name": "def456", "title": "Sample Data for Bar Chart 1"},
                {
                    "index_name": "a3ddc24d-80df-45a3-a3d3-7c3c0ea2d51c",
                    "title": "State-wise Literacy Rate (Census 2011)",
                    "org": ["Ministry of Home Affairs"],
                    "sector": ["Education"],
                },
            ]
        }
        entries = indexer._extract_entries(payload)
        assert [e.resource_id for e in entries] == ["a3ddc24d-80df-45a3-a3d3-7c3c0ea2d51c"]

    def test_sector_weighted_queries_include_srs_nfhs_literacy(self) -> None:
        queries = " ".join(q.lower() for q, _ in indexer.SECTOR_WEIGHTED_QUERIES)
        assert "literacy" in queries
        assert "census" in queries
        assert "nfhs" in queries
        assert "srs" in queries


class TestEmptyResultDiagnostics:
    def test_query_records_filter_no_match_includes_samples(self) -> None:
        empty_page = client.FetchResult([], 0, 500, 0, 0, False)
        sample_page = client.FetchResult(
            [
                {"state": "Kerala", "literacy_rate": 94.0},
                {"state": "Gujarat", "literacy_rate": 78.0},
            ],
            2,
            300,
            0,
            0,
            False,
        )

        async def run() -> dict:
            with patch.object(
                server.client,
                "fetch_all_records",
                new=AsyncMock(side_effect=[empty_page, sample_page]),
            ):
                return await server.query_records(
                    "a3ddc24d-80df-45a3-a3d3-7c3c0ea2d51c",
                    filters={"state": "Atlantis"},
                )

        res = asyncio.run(run())
        assert res["rows_returned"] == 0
        assert res["reason"] == "filter_no_match"
        assert res["available_filter_values"] == {"state": ["Gujarat", "Kerala"]}

    def test_query_records_dataset_empty_unfiltered(self) -> None:
        empty_page = client.FetchResult([], 0, 500, 0, 0, False)

        async def run() -> dict:
            with patch.object(
                server.client,
                "fetch_all_records",
                new=AsyncMock(return_value=empty_page),
            ):
                return await server.query_records("a3ddc24d-80df-45a3-a3d3-7c3c0ea2d51c")

        res = asyncio.run(run())
        assert res["rows_returned"] == 0
        assert res["reason"] == "dataset_empty"
        assert "search_catalog" in res["note"]

    def test_aggregate_dataset_dataset_empty_after_empty_sample(self) -> None:
        empty_page = client.FetchResult([], 0, 5000, 0, 0, False)
        empty_sample = client.FetchResult([], 0, 300, 0, 0, False)

        async def run() -> dict:
            with patch.object(
                server.client,
                "fetch_all_records",
                new=AsyncMock(side_effect=[empty_page, empty_sample]),
            ):
                return await server.aggregate_dataset(
                    "a3ddc24d-80df-45a3-a3d3-7c3c0ea2d51c",
                    group_by="state",
                    metric_column="literacy_rate",
                    filters={"state": "Kerala"},
                )

        res = asyncio.run(run())
        assert res["rows_aggregated"] == 0
        assert res["reason"] == "dataset_empty"
        assert "search_catalog" in res["note"]
