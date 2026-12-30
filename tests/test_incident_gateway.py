from contextlib import asynccontextmanager
import json

import httpx
import pytest

from datagov_mcp import analytics, catalog, client, server, server_http


@pytest.fixture
def incident_gateway(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_GOV_CATALOG_DB", str(tmp_path / "incident.db"))
    monkeypatch.setattr(catalog, "BUNDLED_SNAPSHOT_PATH", tmp_path / "no-snapshot.db")
    monkeypatch.setattr(client, "PAGE_SIZE", 1)
    monkeypatch.setattr(client, "MAX_PAGE_BYTES", 2048)
    health = "12345678-abcd-4321-aaaa-123456789012"

    def upstream(request):
        key = request.url.params["api-key"]
        if key != "valid":
            return httpx.Response(403)
        if request.url.path == "/lists":
            return httpx.Response(200, json={"records": [
                {"id": "sandbox", "title": "Sample data for health dashboard", "sector": "Health"},
                {"id": health, "title": "State health indicators", "org": "Health ministry",
                 "total_records": 2},
            ]})
        if request.url.path.endswith("/wide"):
            return httpx.Response(200, json={"records": [{"value": "x" * 4096}]})
        if not request.url.path.endswith(health):
            return httpx.Response(404)
        offset = int(request.url.params["offset"])
        rows = [{"state": s} for s in ("Kerala", "Gujarat")][offset:offset + 1]
        return httpx.Response(200, json={"count": len(rows), "records": rows})

    monkeypatch.setattr(client, "_build_client", lambda *args, **kwargs: httpx.AsyncClient(
        base_url=client.BASE_URL, transport=httpx.MockTransport(upstream)))
    app = server_http.create_app()
    @asynccontextmanager
    async def connect():
        async with app.app.router.lifespan_context(app.app), httpx.AsyncClient(
            base_url="http://test", transport=httpx.ASGITransport(app=app)
        ) as gateway:
            async def call(name, key="valid", **arguments):
                response = await gateway.post("/mcp", headers={
                    "Authorization": f"Bearer Bearer {key}", "Accept": "application/json, text/event-stream",
                }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": name, "arguments": arguments}})
                response.raise_for_status()
                payload = (response.json() if "application/json" in response.headers["content-type"]
                           else json.loads(next(s[6:] for s in response.text.splitlines() if s.startswith("data: "))))
                result = payload["result"]
                assert not result.get("isError"), result
                structured = result["structuredContent"]
                return structured.get("result", structured)
            yield call, health
    return connect


async def test_two_indicator_incident(incident_gateway):
    async with incident_gateway() as (call, health):
        hits = await call("search_catalog", query="state health indicators")
        assert hits[0]["resource_id"] == health
        rejected = await call("query_records", key="invalid", resource_id=health)
        assert rejected["reason"] == "auth_error"
        page = await call("query_records", resource_id=health)
        assert [r["state"] for r in page["records"]] == ["Kerala", "Gujarat"]
        assert page["total_available"] is None
        assert (await call("query_records", resource_id=health, offset=2))["reason"] == "end_of_results"
        assert (await call("query_records", resource_id="wide"))["error"] == "size_limit"
        comparison = await call("join_on_geography", resource_id_a=health, resource_id_b="literacy")
        assert comparison["empty_inputs"]["b"]["reason"] == "resource_unavailable"
        assert comparison["joined_rows"] == 0

        exported = await call("export_dataset", resource_id=health, format="json",
                              output_path="unused.json", filters={"state": "Kerala"})
        citation = exported["citation_metadata"]
        assert citation["effective_filters"] == {"state": "Kerala"}
        assert citation["retrieved_at"] <= citation["citation_generated_at"]
        assert citation["metadata_lookup_at"] and citation["title_status"] == "unavailable"
        assert (await call("get_citation", resource_id=health))["retrieved_at"] is None


def test_many_to_many_requires_shared_repetition():
    rows = [{"state": "Kerala"}, {"state": "Kerala"}]
    assert analytics.geographic_join_with_diagnostics(rows, rows)["many_to_many_keys"] == [("Kerala",)]
    assert not analytics.geographic_join_with_diagnostics(rows, rows[:1])["many_to_many_keys"]


async def test_schema_cache_budget(monkeypatch):
    monkeypatch.setenv("DATA_GOV_API_KEY", "cache-budget-fixture")

    async def wide_schema(resource_id):
        return {"records": [{"value": "x" * 70000}]}

    monkeypatch.setattr(client, "fetch_resource_info", wide_schema)
    assert (await server.inspect_schema("wide-schema"))["error"] == "size_limit"
    assert server._METADATA_CACHE.get("schema:" + server._metadata_scope("wide-schema")) is None
