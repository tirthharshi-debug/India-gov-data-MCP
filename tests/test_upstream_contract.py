import httpx
import pytest

from datagov_mcp import client, server, server_http


@pytest.fixture
def mock_api(monkeypatch):
    monkeypatch.setenv("DATA_GOV_API_KEY", "fixture")

    def install(handler):
        monkeypatch.setattr(client, "_build_client", lambda: httpx.AsyncClient(
            base_url=client.BASE_URL, transport=httpx.MockTransport(handler),
        ))

    return install


@pytest.mark.parametrize(("status", "body", "reason"), [
    (200, {"status": "error", "records": []}, "upstream_error"),
    (403, {}, "auth_error"),
    (200, {"status_code": 429, "records": []}, "rate_limited"),
    (200, {"status": "error", "code": 504, "records": []}, "timeout"),
    (404, {}, "resource_unavailable"),
    (200, {"records": [None]}, "malformed_response"),
])
async def test_failure_is_not_empty(mock_api, status, body, reason):
    mock_api(lambda request: httpx.Response(status, json=body))
    result = await server.query_records("fixture")
    assert result["reason"] == reason
    assert not result["complete"] and result["total_available"] is None


async def test_unknown_total_cursor(mock_api):
    offsets = []

    def page(request):
        offset = int(request.url.params["offset"])
        offsets.append(offset)
        rows = [{"id": offset}] if offset < 3 else []
        return httpx.Response(200, json={"status": "ok", "count": len(rows), "records": rows})

    mock_api(page)
    first = await server.query_records("fixture", max_rows=2)
    assert first["total_available"] is None and not first["complete"]
    assert first["next_offset"] == 2
    last = await server.query_records("fixture", offset=2)
    assert last["complete"] and not last["has_more"]
    empty = await server.query_records("fixture", offset=3)
    assert empty["reason"] == "end_of_results"
    assert offsets == [0, 1, 2, 3, 3]


async def test_join_reports_empty_sides(mock_api):
    def page(request):
        if request.url.path.endswith("/a"):
            return httpx.Response(403)
        return httpx.Response(200, json={"records": [], "total": 0})

    mock_api(page)
    result = await server.join_on_geography("a", "b")
    assert result["empty_inputs"]["a"]["reason"] == "auth_error"
    assert result["empty_inputs"]["b"]["reason"] == "dataset_empty"


@pytest.mark.parametrize("headers", [
    [("X-API-Key", "first"), ("X-API-Key", "second")],
    [("Authorization", "Bearer one two")],
    [("X-Data-Gov-Api-Key", "one,two")],
])
async def test_invalid_credentials(headers):
    transport = httpx.ASGITransport(app=server_http.create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as gateway:
        response = await gateway.get("/health", headers=headers)
    assert response.status_code == 400
