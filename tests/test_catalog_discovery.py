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
