"""Regression coverage for pagination gaps, analytical accuracy and sync failure."""

import asyncio
import json
from unittest.mock import patch

import pytest

from datagov_mcp import analytics, client, indexer, normalizer, server


@pytest.fixture
def upstream(monkeypatch):
    monkeypatch.setenv("DATA_GOV_API_KEY", "mock")
    with patch.object(client, "_build_client"), patch.object(client, "_request_with_retry") as request:
        yield request


async def test_partial_page_coverage_and_cursor_gap(upstream, monkeypatch):
    monkeypatch.setattr(client, "PAGE_SIZE", 2)

    async def page(http, path, params):
        start = params["offset"]
        if start == 2:
            raise RuntimeError("page unavailable")
        return {"total": 6, "records": [
            {"state": "Goa", "year": str(2000 + i), "value": i} for i in range(start, start + 2)
        ]}

    upstream.side_effect = page
    aggregate = await server.aggregate_dataset("one", "state", "value")
    series = await server.time_series_summary("one", "year", "value", limit=6)
    join = await server.join_on_geography("one", "two")
    for data in (aggregate, series, *join["sources"].values()):
        assert data["complete"] is False and data["truncated"] is True
        assert data["requested_rows"] == (6 if data is series else 5000)
        assert data["received_rows"] == 4
        assert data["total_available"] == 6
        assert data["failed_page_count"] == 1
    assert not join["complete"] and join["failed_page_count"] == 2
    cursor = await server.query_records("one")
    assert cursor["next_offset"] == 2
    assert [r["value"] for r in cursor["records"]] == [0, 1]


async def test_deadline_reported_even_before_first_row(upstream, monkeypatch):
    monkeypatch.setattr(client, "PAGINATION_TIMEOUT", 0.01)

    async def stalled(*args):
        await asyncio.Event().wait()

    upstream.side_effect = stalled
    result = await server.aggregate_dataset("one", "state", "value")
    assert result["deadline_reached"] and not result["complete"]
    assert result["truncated"] and result["received_rows"] == 0
    assert result["total_available"] is None and result["failed_page_count"] == 1


async def test_failed_first_page_does_not_write_empty_export(upstream, tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_GOV_EXPORT_DIR", str(tmp_path))
    upstream.side_effect = RuntimeError("offline")
    dest = tmp_path / "existing.csv"
    dest.write_text("original")
    result = await server.export_dataset("one", output_path=str(dest), format="csv")
    assert result["error"] == "fetch_incomplete"
    assert dest.read_text() == "original"


async def test_cursor_beyond_5000_and_no_empty_loop(upstream):
    upstream.return_value = {"total": 6000, "records": [{"id": 5010}, {"id": 5011}]}
    result = await server.query_records("one", offset=5010, max_rows=2)
    assert upstream.await_args.args[2]["offset"] == 5010
    assert result["has_more"] and result["next_offset"] == 5012
    upstream.return_value = {"total": 6000, "records": []}
    empty = await server.query_records("one", offset=result["next_offset"])
    assert not empty["has_more"] and empty["next_offset"] is None
    assert not empty["complete"]


def test_null_metrics_stay_null():
    rows = [{"year": "2020", "value": v} for v in (None, "NA", "Infinity", "bad")]
    assert analytics.aggregate(rows, "year", "value", "sum") == [{"year": "2020", "result": None}]
    result = analytics.compute_time_series_summary(rows, "year", "value")
    assert result["summary"]["avg"] is None
    assert result["series"][0]["value"] is None


def test_district_requires_matching_state():
    rows = [{"state": state, "district": "Central"} for state in ("Goa", "Delhi", None)]
    result = analytics.geographic_join_with_diagnostics(rows, rows, "district")
    assert len(result["joined_records"]) == 2
    assert all(r["state_a"] == r["state_b"] for r in result["joined_records"])
    with pytest.raises(ValueError, match="state"):
        analytics.geographic_join(rows, [{"district": "Central"}], "district")


def test_nonfinite_inline_json():
    rows = [{"value": float("inf"), "nested": [{"data": [float("-inf"), float("nan"), 1]}]}]
    content = analytics.render_records_inline(rows, fmt="json")["content"]
    assert json.loads(content, parse_constant=pytest.fail) == [
        {"value": None, "nested": [{"data": [None, None, 1]}]}
    ]


@pytest.mark.parametrize("suffix", ["Z", "+05:30", "-04:00"])
def test_iso_timestamp_uses_source_date(suffix):
    timestamp = "2024-02-29T00:01:02.123" + suffix
    assert normalizer.infer_column_type([timestamp]) == "date"
    assert analytics._normalize_period(timestamp) == ("2024-02-29", "date", None)


@pytest.mark.parametrize("mode", [[], ["--sector-weighted"]])
def test_total_failure_exits_before_finalization(tmp_path, mode):
    with patch.object(indexer, "search_catalog_api", side_effect=RuntimeError("offline")), \
         patch.object(indexer, "finalize_snapshot") as finalize, \
         patch.object(indexer, "SECTOR_WEIGHTED_QUERIES", [("test", 1)]):
        with pytest.raises(SystemExit) as error:
            indexer.main([*mode, "--db-path", str(tmp_path / "test.db"), "--pages", "1", "--finalize"])
        assert error.value.code not in (None, 0)
        finalize.assert_not_called()
