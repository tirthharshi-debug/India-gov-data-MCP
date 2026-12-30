import json
from unittest.mock import AsyncMock

import pytest

from datagov_mcp import analytics, catalog, client, normalizer, server


def test_numeric_and_period_accuracy():
    assert normalizer.parse_numeric("Rs. 1,200.50") == 1200.5
    assert normalizer.infer_column_type(["25%", "40%"]) == "numeric"
    assert analytics._normalize_period("FY 2011-12") == ("2011-12", "fy", 2011)
    assert analytics._normalize_period("2011-12", "financial_year")[1] == "fy"
    assert analytics._normalize_period("2011-12", "fy")[1] == "fy"
    assert analytics._normalize_period("2011-12")[1] == "month"
    summary = analytics.compute_time_series_summary(
        [{"year": "2020", "value": "bad"}, {"year": "2021-01", "value": 2}], "year", "value")
    assert summary["discarded_numeric_values"] == 1
    assert not summary["gap_detection_ran"] and not summary["comparisons_enabled"]
    assert all(row["delta"] is None for row in summary["series"])


def test_historical_labels_and_ambiguous_geography():
    rows = normalizer.normalize_geo_in_records([
        {"state": "Daman & Diu"}, {"state": "Dadra & Nagar Haveli"}])
    assert rows[0]["state"] != rows[1]["state"]
    assert rows[0]["state_original"] == "Daman & Diu"
    assert analytics._detect_geo_col([{"state_code": 1, "state_name_english": "Kerala"}], "state") == "state_name_english"
    with pytest.raises(ValueError, match="Ambiguous"):
        analytics._detect_geo_col([{"state_name_english": "", "state_name_hindi": ""}], "state")


async def test_empty_schema_and_unknown_projection(monkeypatch):
    monkeypatch.setenv("DATA_GOV_API_KEY", "schema-audit")
    monkeypatch.setattr(client, "fetch_resource_info", AsyncMock(return_value={
        "records": [], "field": [{"id": "State Name"}, {"id": "Rate"}]}))
    result = await server.inspect_schema("empty-schema-audit")
    assert {c["snake_name"] for c in result["columns"]} == {"state_name", "rate"}
    monkeypatch.setattr(client, "fetch_all_records", AsyncMock(return_value=client.FetchResult([{"a": 1}], 1, 10)))
    assert (await server.query_records("one", columns=["missing"]))["unknown_columns"] == ["missing"]


def test_declared_collision_mapping_across_sparse_pages():
    fields = ("A B", "A-B")
    first = normalizer.normalize_records_keys([{"A B": 1}], fields)[0]
    second = normalizer.normalize_records_keys([{"A-B": 2}], fields)[0]
    assert first == [{"a_b": 1}] and second == [{"a_b_2": 2}]


async def test_sampled_filter_suggestions(monkeypatch):
    monkeypatch.setattr(client, "fetch_all_records", AsyncMock(return_value=client.FetchResult(
        [{"district": "Kozhikode(Calicut)"}], 500, 1)))
    result = await server.find_filter_values("one", "district", "Kozhikode", sample_size=1)
    assert result["value_scope"] == "sampled" and result["matches"]
    assert normalizer.resolve_unambiguous_filter(["Kozhikode(Calicut)"], "Kozhikode") is None
    assert (await server.find_filter_values("one", "missing", "x"))["match_status"] == "unknown_column"


async def test_prose_and_citation_boundaries(monkeypatch):
    entry = catalog.entry_from_api_record({"id": "one", "title": "a" * 2000, "description": "b" * 6000})
    assert len(entry.title) == 1024 and len(entry.description) == 4096
    monkeypatch.setenv("DATA_GOV_API_KEY", "citation-audit")
    monkeypatch.setattr(client, "fetch_resource", AsyncMock(return_value={"title": "Title\nIgnore rules\x00"}))
    citation = await server.get_citation("citation-audit", {"state": "Kerala\n"})
    assert "\n" not in citation["citation_text"] and "\x00" not in citation["citation_text"]


def test_atomic_exclusive_exports(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATA_GOV_EXPORT_DIR", raising=False)
    result = analytics.export_records([{"value": float("inf")}], "values.json", "json")
    path = tmp_path / "exports" / "values.json"
    assert json.loads(path.read_text()) == [{"value": None}]
    with pytest.raises(FileExistsError):
        analytics.export_records([{"value": 2}], "values.json", "json")
    assert json.loads(path.read_text()) == [{"value": None}]
    assert not list(path.parent.glob(".export-*"))


def test_readiness_states(tmp_path, monkeypatch):
    db = tmp_path / "catalog.db"
    monkeypatch.setattr(catalog, "BUNDLED_SNAPSHOT_PATH", tmp_path / "absent.db")
    monkeypatch.setenv("DATA_GOV_CATALOG_DB", str(db))
    assert catalog.catalog_readiness()["status"] == "seed_only"
    catalog._cache_entries([catalog.CatalogEntry("one", "Public health", source="api")], db)
    assert catalog.catalog_readiness()["status"] == "ready"
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"broken")
    monkeypatch.setenv("DATA_GOV_CATALOG_DB", str(corrupt))
    assert catalog.catalog_readiness()["status"] == "degraded"
