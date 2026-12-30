from unittest.mock import AsyncMock

import pytest

from datagov_mcp import catalog, client, indexer


@pytest.mark.parametrize(("query", "title"), [
    ("NFHS-5", "National Family Health Survey 5"),
    ("NFHS-5 nonexistent", "National Family Health Survey 5"),
    ("National Family Health Survey 5", "NFHS-5"),
    ("SRS", "Sample Registration System"),
    ("Sample Registration System", "SRS"),
    ("IMR", "Infant Mortality Rate"),
    ("Infant Mortality Rate", "IMR"),
    ("स्वास्थ्य", "स्वास्थ्य विभाग"),
])
def test_index_terms(tmp_path, query, title):
    db = tmp_path / "index.db"
    catalog._cache_entries([catalog.CatalogEntry("target", title),
                            catalog.CatalogEntry("other", "Ward 5 population")], db)
    assert [e.resource_id for e in catalog.search_local(query, db_path=db)] == ["target"]


def test_or_fallback_after_rejected_and_match(tmp_path):
    db = tmp_path / "index.db"
    catalog._cache_entries([catalog.CatalogEntry("junk", "test", description="health outcomes"),
                            catalog.CatalogEntry("real", "Public health survey")], db)
    assert [e.resource_id for e in catalog.search_local("health outcomes", db_path=db)] == ["real"]


async def test_remote_outscores_full_weak_local_page(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    monkeypatch.setenv("DATA_GOV_CATALOG_DB", str(db))
    catalog._cache_entries([catalog.CatalogEntry("empty", "Literacy rate", total_records=0)], db)
    remote = AsyncMock(return_value={"records": [
        {"id": "weak", "title": "Sample data for literacy dashboard"},
        {"id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "title": "State literacy rate",
         "sector": "Education", "total_records": 12},
    ]})
    monkeypatch.setattr(catalog, "search_catalog_api", remote)
    results = await catalog.search("literacy", limit=1)
    assert results[0]["title"] == "State literacy rate"
    assert remote.await_args.kwargs["limit"] > 1


async def test_rejected_page_advances_checkpoint(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    upstream = AsyncMock(side_effect=[
        {"records": [{"id": "junk", "title": "test 2"}], "total": 2},
        {"records": [{"id": "real", "title": "Health outcomes"}], "total": 2},
    ])
    monkeypatch.setattr(indexer, "search_catalog_api", upstream)
    stats = await indexer.sync_catalog_with_stats(pages=2, query="health", db_path=db)
    assert [c.kwargs["offset"] for c in upstream.await_args_list] == [0, 1]
    assert stats["rejected_entries"] == 1 and stats["raw_records_seen"] == 2
    assert stats["next_offset"] == 2 and stats["inserted"] == 1


@pytest.mark.parametrize(("error", "reason"), [
    (TimeoutError(), "timeout"), (client.UpstreamError("auth_error", "Denied"), "auth_error"),
])
async def test_degraded_search(tmp_path, monkeypatch, error, reason):
    monkeypatch.setenv("DATA_GOV_CATALOG_DB", str(tmp_path / "index.db"))
    monkeypatch.setattr(catalog, "search_catalog_api", AsyncMock(side_effect=error))
    assert (await catalog.search("mandi"))[0]["discovery_status"]["reason"] == reason
    with pytest.raises(client.UpstreamError, match=reason):
        await catalog.search("zzzzunmatched")


async def test_default_search_prefers_recent_verified_and_warns_when_stale(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    monkeypatch.setenv("DATA_GOV_CATALOG_DB", str(db))
    monkeypatch.setattr(catalog, "search_catalog_api", AsyncMock(return_value={"records": []}))
    catalog._cache_entries([
        catalog.CatalogEntry(
            "11111111-1111-1111-1111-111111111111",
            "District literacy statistics",
            ministry="Ministry of Education",
            sector="Education",
            updated_at="2018-04-10T00:00:00Z",
        ),
        catalog.CatalogEntry(
            "22222222-2222-2222-2222-222222222222",
            "District literacy statistics",
            ministry="Ministry of Education",
            sector="Education",
            updated_at="2025-09-01T00:00:00Z",
        ),
        catalog.CatalogEntry(
            "unattributed-legacy-upload-id-0001",
            "District literacy statistics",
            updated_at="2026-01-01T00:00:00Z",
        ),
    ], db)

    results = await catalog.search("district literacy statistics", current_year=2026)
    assert results[0]["resource_id"] == "22222222-2222-2222-2222-222222222222"
    assert results[0]["freshness"]["status"] == "current"
    assert "coverage_warning" not in results[0]
    older = next(r for r in results if r["resource_id"].startswith("11111111"))
    assert older["freshness"]["status"] == "stale"
    assert "stale" in older["coverage_warning"].lower()


async def test_exact_year_strictly_filters_and_ignores_reuploaded_old_data(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    monkeypatch.setenv("DATA_GOV_CATALOG_DB", str(db))
    monkeypatch.setattr(catalog, "search_catalog_api", AsyncMock(return_value={"records": []}))
    catalog._cache_entries([
        catalog.CatalogEntry(
            "11111111-1111-1111-1111-111111111111",
            "State Literacy Rate (Census 2011)",
            ministry="Ministry of Home Affairs",
            sector="Education",
            updated_at="2020-05-01T00:00:00Z",
        ),
        catalog.CatalogEntry(
            "22222222-2222-2222-2222-222222222222",
            "Annual Literacy Survey 2020",
            ministry="Ministry of Education",
            sector="Education",
            updated_at="2021-01-10T00:00:00Z",
        ),
    ], db)

    matched = await catalog.search("literacy only 2020", current_year=2026)
    assert [r["resource_id"] for r in matched] == ["22222222-2222-2222-2222-222222222222"]
    assert matched[0]["freshness"]["requested_period"] == {
        "mode": "exact",
        "start_year": 2020,
        "end_year": 2020,
    }
    assert await catalog.search("literacy only 2024", current_year=2026) == []


async def test_year_range_filters_and_flags_partial_coverage(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    monkeypatch.setenv("DATA_GOV_CATALOG_DB", str(db))
    monkeypatch.setattr(catalog, "search_catalog_api", AsyncMock(return_value={"records": []}))
    catalog._cache_entries([
        catalog.CatalogEntry(
            "11111111-1111-1111-1111-111111111111",
            "Road accidents summary 2016",
            ministry="MoRTH",
            sector="Transport",
            updated_at="2017-01-01T00:00:00Z",
        ),
        catalog.CatalogEntry(
            "22222222-2222-2222-2222-222222222222",
            "Road accidents report 2019-2021",
            ministry="MoRTH",
            sector="Transport",
            updated_at="2022-02-01T00:00:00Z",
        ),
    ], db)

    results = await catalog.search("road accidents 2019-2024", current_year=2026)
    assert [r["resource_id"] for r in results] == ["22222222-2222-2222-2222-222222222222"]
    assert "partial coverage" in results[0]["coverage_warning"].lower()
    assert "2021" in results[0]["coverage_warning"]


async def test_till_now_maximizes_recency_and_flags_gap(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    monkeypatch.setenv("DATA_GOV_CATALOG_DB", str(db))
    monkeypatch.setattr(catalog, "search_catalog_api", AsyncMock(return_value={"records": []}))
    catalog._cache_entries([
        catalog.CatalogEntry(
            "11111111-1111-1111-1111-111111111111",
            "State health indicators 2017",
            description="health indicators health indicators",
            ministry="MoHFW",
            sector="Health",
            updated_at="2018-01-01T00:00:00Z",
        ),
        catalog.CatalogEntry(
            "22222222-2222-2222-2222-222222222222",
            "National health profile 2022",
            ministry="MoHFW",
            sector="Health",
            updated_at="2023-03-01T00:00:00Z",
        ),
    ], db)

    results = await catalog.search("health till now", current_year=2026)
    assert results[0]["resource_id"] == "22222222-2222-2222-2222-222222222222"
    assert results[0]["freshness"]["requested_period"]["mode"] == "latest"
    assert "2022" in results[0]["coverage_warning"]
    assert "4 years behind 2026" in results[0]["coverage_warning"]


def test_entry_from_api_record_falls_back_to_created_date():
    entry = catalog.entry_from_api_record({
        "resource_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "title": "Sample survey indicators",
        "created_date": "2024-06-15T00:00:00Z",
    })
    assert entry is not None
    assert entry.updated_at == "2024-06-15T00:00:00Z"
