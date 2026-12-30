"""HTTP admission, resource limits and data accuracy regression tests."""

import asyncio
import sqlite3
import threading
from contextlib import closing
from unittest.mock import patch

import httpx
import pytest
from starlette.requests import Request
from starlette.responses import Response

from datagov_mcp import analytics, catalog, client, normalizer, server, server_http as gateway


def test_forwarded_chain_and_socket_fallback(monkeypatch):
    for name in ("RENDER", "RENDER_SERVICE_ID", "DATA_GOV_TRUSTED_PROXIES"):
        monkeypatch.delenv(name, raising=False)
    scope = {
        "client": ("127.0.0.1", 1234),
        "headers": [(b"x-forwarded-for", b"192.0.2.1, 192.0.2.2"), (b"x-forwarded-for", b"10.0.0.1")],
    }
    assert gateway._extract_client_ip(scope) == "127.0.0.1"
    monkeypatch.setenv("RENDER", "true")
    assert gateway._extract_client_ip(scope) == "10.0.0.1"
    monkeypatch.setenv("DATA_GOV_TRUSTED_PROXIES", "2")
    assert gateway._extract_client_ip(scope) == "192.0.2.2"
    scope["headers"] = [(b"x-forwarded-for", b"invalid, 10.0.0.1")]
    assert gateway._extract_client_ip(scope) == "127.0.0.1"
    scope["headers"] = [(b"x-forwarded-for", b"10.0.0.1")]
    assert gateway._extract_client_ip(scope) == "127.0.0.1"
    monkeypatch.setenv("DATA_GOV_TRUSTED_PROXIES", "0")
    assert gateway._extract_client_ip(scope) == "127.0.0.1"


def test_limiter_evicts_least_recently_used():
    limiter = gateway.RateLimiter(max_clients=2, max_requests=2)
    for key in ("first", "second", "first", "third"):
        assert limiter.allow(key)[0]
    assert list(limiter._buckets) == ["first", "third"]
    assert not limiter.allow("first")[0]


@pytest.mark.parametrize("value", ["-1", "0", "bad", "999999", "nan"])
def test_invalid_configuration_defaults(monkeypatch, value):
    for name in ("PORT", "DATA_GOV_RATE_LIMIT", "DATA_GOV_RATE_WINDOW"):
        monkeypatch.setenv(name, value)
    limiter = gateway.create_app().rate_limiter
    assert limiter.max_requests == 60
    assert limiter.window_seconds == 60.0
    with patch("uvicorn.run") as run, patch.object(gateway, "configure_http_logging"):
        gateway.main()
        assert run.call_args.kwargs["port"] == 8000
        assert run.call_args.kwargs["proxy_headers"] is False


async def test_allowed_hosts_and_cors(monkeypatch):
    monkeypatch.setenv("DATA_GOV_CORS_ORIGINS", "https://one.test, https://two.test")
    monkeypatch.setenv("DATA_GOV_ALLOWED_HOSTS", "data.test, other.test")
    app = gateway.create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://data.test") as c:
        origin = "https://two.test"
        for response in (await c.get("/health", headers={"Origin": origin}),
                         await c.options("/mcp", headers={"Origin": origin})):
            assert response.is_success
            assert response.headers["access-control-allow-origin"] == origin
            assert "Origin" in response.headers["vary"]
            assert response.headers["cache-control"] == "no-store"
            assert response.headers["x-content-type-options"] == "nosniff"
        denied = await c.options("/mcp", headers={"Origin": "https://unlisted.test"})
        assert "access-control-allow-origin" not in denied.headers
        assert "Origin" in denied.headers["vary"]
        assert "access-control-allow-origin" not in (await c.get("/health")).headers
        # Keep the ASGI server address fixed. FastMCP also trusts the bound server.
        assert (await c.get("/health", headers={"Host": "unlisted.test"})).status_code == 421


async def test_concurrent_mcp_key_isolation():
    overlap = asyncio.Barrier(2)

    async def probe(scope, receive, send):
        before = client._request_api_key.get()
        await overlap.wait()
        assert client._in_http_request.get()
        assert client._request_api_key.get() == before
        await Response(before)(scope, receive, send)

    transport = httpx.ASGITransport(app=gateway.HttpGatewayMiddleware(probe))
    async with httpx.AsyncClient(transport=transport, base_url="https://test") as session:
        async def request(headers):
            previous = client._request_api_key.get()
            response = await session.post("/mcp", headers=headers)
            assert response.status_code == 200
            assert client._request_api_key.get() == previous
            assert not client._in_http_request.get()
            return response.text

        async with asyncio.timeout(5):
            assert await asyncio.gather(
                request({"Authorization": "Bearer first"}),
                request({"X-API-Key": "second"}),
            ) == ["first", "second"]


async def test_body_caps_replay_and_header_bounds(monkeypatch):
    monkeypatch.setattr(gateway, "MAX_BODY_BYTES", 8)
    calls = []

    async def echo(scope, receive, send):
        data = await Request(scope, receive).body()
        calls.append(data)
        await Response(data, headers={"Vary": "Accept"})(scope, receive, send)

    async def chunks(last):
        yield b"1234"
        yield last

    app = gateway.HttpGatewayMiddleware(echo)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as c:
        good = await c.post("/mcp", content=chunks(b"5678"), headers={"Authorization": "Bearer " + "x" * 512})
        assert good.content == b"12345678"
        assert good.headers["vary"] == "Accept, Origin"
        for data in (chunks(b"56789"), b"123456789"):
            too_big = await c.post("/mcp", content=data)
            assert too_big.status_code == 413
            assert too_big.headers["cache-control"] == "no-store"
        for name in ("Authorization", "X-API-Key", "X-Data-Gov-API-Key"):
            prefix = "Bearer " if name == "Authorization" else ""
            response = await c.post("/mcp", headers={name: prefix + "x" * 513})
            assert response.status_code == 431
            assert response.headers["x-content-type-options"] == "nosniff"
        assert calls == [b"12345678"]


async def test_overload_keeps_health_available(monkeypatch):
    slots = asyncio.Semaphore(1)
    monkeypatch.setattr(gateway, "_MCP_POST_SLOTS", slots)
    app = gateway.create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        async with slots:
            assert (await c.post("/mcp")).status_code == 503
            assert (await c.get("/health")).status_code == 200


@pytest.mark.parametrize(("value", "kind"), [
    ("2023-04", "month"), ("2003-04", "month"), ("2003-2004", "fy"), ("2023-24", "fy"),
    ("2023-25", "text"), ("2023-2124", "text"), ("2024-02-29", "date"),
    ("2023-02-29", "text"), ("2024-02-31", "text"), ("31/04/2024", "text"), ("29/02/2024", "date"),
])
def test_period_kinds(value, kind):
    assert analytics._normalize_period(value)[1] == kind


def test_monthly_gap_and_sparse_geography():
    rows = [{"month": "2023-04", "amount": 1}, {"month": "2023-06", "amount": 2}]
    result = analytics.compute_time_series_summary(rows, "month", "amount")
    assert result["missing_periods"] == ["2023-05"]
    rows = [{} for _ in range(99)] + [{"state": "Orissa", "district": "Bangalore"}]
    assert normalizer.normalize_geo_in_records(rows)[99] == {"state": "Odisha", "district": "Bengaluru", "state_original": "Orissa", "district_original": "Bangalore"}


async def test_remote_worker_uses_smaller_duckdb_settings():
    main_thread = threading.get_ident()

    def settings():
        assert threading.get_ident() != main_thread
        with closing(analytics._connect_duckdb()) as conn:
            return conn.execute("SELECT current_setting('threads'), current_setting('memory_limit')").fetchone()

    token = client._in_http_request.set(True)
    try:
        threads, memory = await server._run_analytics(settings)
        assert threads == 1
        assert str(memory).startswith(("122", "128"))
    finally:
        client._in_http_request.reset(token)


async def test_worker_cancellation_keeps_analytics_slot(monkeypatch):
    slots = asyncio.Semaphore(1)
    monkeypatch.setattr(server, "_ANALYTICS_SLOT", slots)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()

    def blocking_work():
        loop.call_soon_threadsafe(started.set)
        release.wait(timeout=5)

    task = asyncio.create_task(server._run_analytics(blocking_work))
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        assert slots.locked()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not slots.locked()


async def test_short_pages_fill_ranges_without_skips(monkeypatch):
    monkeypatch.setenv("DATA_GOV_API_KEY", "mock")
    calls = []

    async def page(http_client, path, params):
        offset = params["offset"]
        calls.append(offset)
        count = min(params["limit"], 24 if not offset else 13, 277 - offset)
        await asyncio.sleep(0)
        return {"total": 277, "records": [{"id": i} for i in range(offset, offset + count)]}

    with patch.object(client, "_request_with_retry", side_effect=page):
        records, total = await client.fetch_all_records("dataset", max_rows=251, max_concurrency=2)
    assert total == 277 and [r["id"] for r in records] == list(range(251))
    assert 24 in calls and 37 in calls


async def test_page_deadline_retains_completed_ranges(monkeypatch):
    monkeypatch.setenv("DATA_GOV_API_KEY", "mock")
    monkeypatch.setattr(client, "PAGINATION_TIMEOUT", 0.1)
    cancelled = asyncio.Event()

    async def page(http_client, path, params):
        offset = params["offset"]
        if offset == 100:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return {"total": 300, "records": [{"id": offset + i} for i in range(100)]}

    with patch.object(client, "_build_client"), patch.object(client, "_request_with_retry", side_effect=page):
        rows, total = await asyncio.wait_for(client.fetch_all_records("dataset"), 2)
    assert total == 300 and cancelled.is_set()
    assert [r["id"] for r in rows] == [*range(100), *range(200, 300)]


def test_snapshot_uri_is_read_only(tmp_path):
    path = tmp_path / "catalog #1.db"
    with closing(sqlite3.connect(path)) as source:
        catalog._init_cache(source)
        catalog._upsert_entries(source, [catalog.CatalogEntry("id", "Test")])
    connect = sqlite3.connect
    with closing(connect(":memory:")) as target, patch.object(sqlite3, "connect", wraps=connect) as opened:
        catalog._init_cache(target)
        assert catalog._load_bundled_snapshot(target, path) == 1
        assert opened.call_args.args[0] == path.resolve().as_uri() + "?mode=ro"
        assert opened.call_args.kwargs["uri"] is True
