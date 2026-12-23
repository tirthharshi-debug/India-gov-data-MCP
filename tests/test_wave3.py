"""Tests for Wave 3 analytics, server caching/remote-mode, and HTTP gateway upgrades."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from datagov_mcp import server
from datagov_mcp.analytics import (
    _connect_duckdb,
    aggregate,
    geographic_join_with_diagnostics,
)
from datagov_mcp.client import _in_http_request
from datagov_mcp.server_http import RateLimiter, create_app


# ---------------------------------------------------------------------------
# 1. DuckDB limits, normalized aggregate, group_by list, top_n, order
# ---------------------------------------------------------------------------


class TestAnalyticsWave3:
    def test_duckdb_memory_and_thread_limits(self) -> None:
        con = _connect_duckdb()
        try:
            mem = con.execute(
                "SELECT value FROM duckdb_settings() WHERE name = 'memory_limit'"
            ).fetchone()[0]
            threads = con.execute(
                "SELECT value FROM duckdb_settings() WHERE name = 'threads'"
            ).fetchone()[0]
            assert "256" in str(mem) or "244" in str(mem)
            assert int(threads) == 2
        finally:
            con.close()

    def test_aggregate_normalizes_geography_before_grouping(self) -> None:
        rows = [
            {"State": "Orissa", "District": "Bangalore", "Amount": "100"},
            {"State": "Odisha", "District": "Bengaluru", "Amount": "150"},
            {"State": "Kerala", "District": "Ernakulam", "Amount": "50"},
        ]
        by_state = aggregate(rows, group_by="state", metric_column="amount", operation="sum")
        state_map = {r["state"]: r["result"] for r in by_state}
        assert len(state_map) == 2
        assert state_map["Odisha"] == 250.0
        assert state_map["Kerala"] == 50.0

        by_dist = aggregate(rows, group_by="district", metric_column="amount", operation="sum")
        dist_map = {r["district"]: r["result"] for r in by_dist}
        assert dist_map["Bengaluru"] == 250.0

    def test_aggregate_group_by_list_comma_optional_metric_top_n_order(self) -> None:
        rows = [
            {"State": "Gujarat", "Crop": "Wheat", "Price": "100"},
            {"State": "Gujarat", "Crop": "Wheat", "Price": "200"},
            {"State": "Gujarat", "Crop": "Rice", "Price": "50"},
            {"State": "Kerala", "Crop": "Rice", "Price": "400"},
        ]
        # List group_by + optional metric_column on count
        counted = aggregate(
            rows,
            group_by=["state", "crop"],
            metric_column=None,
            operation="count",
            top_n=2,
            order="desc",
        )
        assert len(counted) == 2
        assert counted[0] == {"state": "Gujarat", "crop": "Wheat", "result": 2}

        # Comma-separated group_by + asc + top_n
        asc_res = aggregate(
            rows,
            group_by="state, crop",
            metric_column="price",
            operation="sum",
            top_n=1,
            order="asc",
        )
        assert asc_res == [{"state": "Gujarat", "crop": "Rice", "result": 50.0}]

    def test_geographic_join_caps_cartesian_and_reports_unmatched(self) -> None:
        rows_a = [{"State": "Odisha", "Val": str(i)} for i in range(4)] + [
            {"State": "Assam", "Val": "99"}
        ]
        rows_b = [{"State": "Orissa", "Score": str(i)} for i in range(4)] + [
            {"State": "Goa", "Score": "77"}
        ]
        diag = geographic_join_with_diagnostics(
            rows_a, rows_b, geo_level="state", max_output_rows=5
        )
        assert diag["truncated"] is True
        assert len(diag["joined_records"]) == 5
        assert diag["matched_keys"] == ["Odisha"]
        assert diag["unmatched_a"] == ["Assam"]
        assert diag["unmatched_b"] == ["Goa"]
        assert diag["unmatched_a_count"] == 1
        assert diag["unmatched_b_count"] == 1


# ---------------------------------------------------------------------------
# 2. Server TTL cache, projection/offset, inline remote export
# ---------------------------------------------------------------------------


class TestServerWave3:
    async def test_ttl_cache_reuses_schema_and_citation_title(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DATA_GOV_API_KEY", "mock-cache")
        server._clear_metadata_cache()
        schema_mock = AsyncMock(
            return_value={
                "title": "Cached Mandi Dataset",
                "total": 100,
                "records": [{"State": "Gujarat", "Price": "1200"}],
            }
        )
        cite_mock = AsyncMock(side_effect=AssertionError("should reuse cached title"))

        with (
            patch.object(server.client, "fetch_resource_info", new=schema_mock),
            patch.object(server.client, "fetch_resource", new=cite_mock),
        ):
            s1 = await server.inspect_schema("res-cache-1")
            s2 = await server.inspect_schema("res-cache-1")
            cit = await server.get_citation("res-cache-1")

        assert s1 == s2
        assert schema_mock.await_count == 1
        assert cit["title"] == "Cached Mandi Dataset"
        assert cite_mock.await_count == 0
        server._clear_metadata_cache()

    async def test_query_records_offset_and_column_projection(self) -> None:
        sample = [
            {"State": "Gujarat", "District": f"D{i}", "Price": str(i * 10)}
            for i in range(5)
        ]
        with patch.object(
            server.client,
            "fetch_all_records",
            new=AsyncMock(return_value=server.client.FetchResult(sample[2:4], 10, 2, offset=2)),
        ):
            res = await server.query_records(
                resource_id="res-proj",
                max_rows=2,
                offset=2,
                columns=["state", "Price"],
            )

        assert res["offset"] == 2
        assert res["rows_returned"] == 2
        assert res["has_more"] is True
        assert list(res["records"][0].keys()) == ["state", "price"]
        assert res["records"][0]["price"] == "20"
        assert res["records"][1]["price"] == "30"

    async def test_export_dataset_inline_in_remote_http_mode(self, tmp_path: Path) -> None:
        server._clear_metadata_cache()
        out_path = tmp_path / "should_not_exist.csv"
        rows = [{"State": "Orissa", "Price": "1200"}]

        token = _in_http_request.set(True)
        try:
            with (
                patch.object(server.client, "fetch_all_records", new=AsyncMock(return_value=server.client.FetchResult(rows, 1, 500))),
                patch.object(server.client, "fetch_resource", new=AsyncMock(return_value={})),
            ):
                res = await server.export_dataset(
                    resource_id="res-remote",
                    output_path=str(out_path),
                    format="csv",
                )
                with pytest.raises(ValueError, match="Remote HTTP mode"):
                    await server.export_dataset(
                        resource_id="res-remote",
                        output_path=str(tmp_path / "bad.parquet"),
                        format="parquet",
                    )
        finally:
            _in_http_request.reset(token)
            server._clear_metadata_cache()

        assert res["mode"] == "inline"
        assert "Odisha,1200" in res["content"]
        assert not out_path.exists()

    async def test_aggregate_dataset_tool_accepts_optional_metric_and_top_n(self) -> None:
        rows = [
            {"State": "Orissa", "Price": "10"},
            {"State": "Odisha", "Price": "20"},
            {"State": "Kerala", "Price": "30"},
        ]
        with patch.object(
            server.client,
            "fetch_all_records",
            new=AsyncMock(return_value=server.client.FetchResult(rows, 3, 500)),
        ):
            res = await server.aggregate_dataset(
                resource_id="res-agg",
                group_by="state",
                operation="count",
                top_n=1,
                order="desc",
            )
        assert res["results"] == [{"state": "Odisha", "result": 2}]


# ---------------------------------------------------------------------------
# 3. HTTP gateway CORS/OPTIONS and per-IP rate limiting
# ---------------------------------------------------------------------------


class TestHttpGatewayWave3:
    async def test_cors_options_and_rate_limiting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DATA_GOV_TRUSTED_PROXIES", "1")
        monkeypatch.setenv("DATA_GOV_CORS_ORIGINS", "*")
        limiter = RateLimiter(max_requests=2, window_seconds=60.0)
        test_app = create_app(rate_limiter=limiter)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=test_app), base_url="http://test"
        ) as c:
            # Preflight OPTIONS returns 204 + CORS headers
            opt = await c.options("/mcp")
            assert opt.status_code == 204
            assert opt.headers["access-control-allow-origin"] == "*"
            assert "X-API-Key" in opt.headers["access-control-allow-headers"]

            # 1st & 2nd non-health requests succeed
            r1 = await c.get("/", headers={"X-Forwarded-For": "1.2.3.4"})
            r2 = await c.get("/", headers={"X-Forwarded-For": "1.2.3.4"})
            assert r1.status_code == 200
            assert r2.status_code == 200
            assert r1.headers["access-control-allow-origin"] == "*"

            # 3rd request from same IP is rate limited with Retry-After
            r3 = await c.get("/", headers={"X-Forwarded-For": "1.2.3.4"})
            assert r3.status_code == 429
            assert int(r3.headers["retry-after"]) >= 1

            # Different IP still allowed
            r_other = await c.get("/", headers={"X-Forwarded-For": "5.6.7.8"})
            assert r_other.status_code == 200

            # /health is exempt from rate limiting
            h = await c.get("/health", headers={"X-Forwarded-For": "1.2.3.4"})
            assert h.status_code == 200
