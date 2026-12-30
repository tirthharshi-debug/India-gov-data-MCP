"""Tests for Wave 1 engineering audit fixes."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from datagov_mcp import client, server
from datagov_mcp.analytics import _coerce_numeric, aggregate
from datagov_mcp.client import (
    MissingApiKeyError,
    _api_key,
    _redact_secrets,
    _request_api_key,
    _request_with_retry,
    fetch_all_records,
)
from datagov_mcp.normalizer import (
    build_column_mapping,
    normalize_records_keys,
    to_snake_case,
)


# ---------------------------------------------------------------------------
# 1. client.py hardening
# ---------------------------------------------------------------------------


class StreamMock:
    def __init__(self):
        self.get = AsyncMock()

    @asynccontextmanager
    async def stream(self, method, path, params):
        yield await self.get(path, params=params)


def _make_response(
    status_code: int,
    url: str,
    *,
    json_data: Any = None,
    text: str | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    req = httpx.Request("GET", url)
    if json_data is not None:
        return httpx.Response(status_code, json=json_data, headers=headers, request=req)
    return httpx.Response(status_code, text=text or "", headers=headers, request=req)


class TestClientHardening:
    def test_redact_secrets(self) -> None:
        raw = "Client error '403 Forbidden' for url 'https://api.data.gov.in/resource/abc?api-key=secret123&format=json'"
        redacted = _redact_secrets(raw)
        assert "secret123" not in redacted
        assert "api-key=REDACTED" in redacted

    def test_contextvar_precedence_and_missing_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("DATA_GOV_API_KEY", raising=False)
        token = _request_api_key.set("")
        try:
            with pytest.raises(MissingApiKeyError):
                _api_key()
            monkeypatch.setenv("DATA_GOV_API_KEY", "env-key")
            assert _api_key() == "env-key"
            token2 = _request_api_key.set("req-key")
            try:
                assert _api_key() == "req-key"
            finally:
                _request_api_key.reset(token2)
            assert _api_key() == "env-key"
        finally:
            _request_api_key.reset(token)

    @pytest.mark.parametrize("status_code", [400, 401, 403, 404])
    async def test_non_retryable_4xx_fails_fast_and_redacts(self, status_code: int) -> None:
        secret = "SUPER_SECRET_KEY_XYZ"
        url = f"https://api.data.gov.in/resource/r1?api-key={secret}&format=json"
        mock_http = StreamMock()
        mock_http.get.return_value = _make_response(status_code, url, text="err")

        with pytest.raises(RuntimeError) as exc_info:
            await _request_with_retry(
                mock_http, "/resource/r1", {"api-key": secret, "format": "json"}, retries=2
            )

        assert mock_http.get.call_count == 1
        assert secret not in str(exc_info.value)
        assert f"HTTP {status_code}" in str(exc_info.value)

    async def test_429_respects_retry_after(self) -> None:
        url = "https://api.data.gov.in/resource/r1?api-key=k&format=json"
        mock_http = StreamMock()
        mock_http.get.side_effect = [
            _make_response(429, url, text="rate limited", headers={"Retry-After": "0.25"}),
            _make_response(200, url, json_data={"records": [{"a": 1}], "total": 1}),
        ]

        with patch("datagov_mcp.client.asyncio.sleep", new=AsyncMock()) as sleep_mock:
            data = await _request_with_retry(mock_http, "/resource/r1", {"api-key": "k"}, retries=1)

        assert data["total"] == 1
        assert mock_http.get.call_count == 2
        sleep_mock.assert_awaited_once_with(0.25)

    async def test_non_json_html_200_response_raises_clean_error(self) -> None:
        url = "https://api.data.gov.in/resource/r1?api-key=secret&format=json"
        mock_http = StreamMock()
        mock_http.get.return_value = _make_response(
            200,
            url,
            text="<html><body>WAF block</body></html>",
            headers={"content-type": "text/html"},
        )

        with pytest.raises(RuntimeError, match="Non-JSON response"):
            await _request_with_retry(mock_http, "/resource/r1", {"api-key": "secret"}, retries=0)

    async def test_blank_timeout_exception_includes_class_name(self) -> None:
        mock_http = StreamMock()
        mock_http.get.side_effect = httpx.ReadTimeout("")

        with pytest.raises(RuntimeError, match="ReadTimeout"):
            await _request_with_retry(mock_http, "/lists", {"api-key": "secret"}, retries=0)

    async def test_search_catalog_api_default_lists_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DATA_GOV_API_KEY", "test-key")
        captured: dict[str, Any] = {}

        class DummyCM:
            async def __aenter__(self) -> Any:
                return object()

            async def __aexit__(self, *args: Any) -> None:
                return None

        def fake_build_client(timeout: Any = None) -> DummyCM:
            captured["timeout"] = timeout
            return DummyCM()

        with (
            patch.object(client, "_build_client", side_effect=fake_build_client),
            patch.object(client, "_request_with_retry", new=AsyncMock(return_value={"records": []})),
        ):
            await client.search_catalog_api("agri", limit=100)

        assert captured["timeout"].read == 45.0

    async def test_fetch_all_records_concurrent_and_preserves_partial(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DATA_GOV_API_KEY", "test-key")

        async def fake_request(
            http_client: Any,
            path: str,
            params: dict[str, Any],
            *,
            retries: int = 1,
        ) -> dict[str, Any]:
            offset = int(params["offset"])
            if offset == 100:
                raise RuntimeError("transient page 2 failure")
            return {
                "total": 300,
                "records": [{"id": offset + i} for i in range(100)],
            }

        with patch.object(client, "_request_with_retry", side_effect=fake_request):
            records, total = await fetch_all_records("r1", max_rows=300, max_concurrency=2)

        assert total == 300
        # Preserved page 0 (0..99) and page 2 (200..299) in order despite page 1 failing
        assert len(records) == 200
        assert records[0]["id"] == 0
        assert records[99]["id"] == 99
        assert records[100]["id"] == 200
        assert records[-1]["id"] == 299


# ---------------------------------------------------------------------------
# 2. normalizer.py & analytics.py hardening
# ---------------------------------------------------------------------------


class TestNormalizerAndAnalyticsHardening:
    def test_numeric_leading_header_in_snake_case_and_aggregate(self) -> None:
        assert to_snake_case("2023-24") == "col_2023_24"
        rows = [
            {"State": "Kerala", "2023-24": "₹1,200.50"},
            {"State": "Kerala", "2023-24": "Rs. 799.50"},
            {"State": "Gujarat", "2023-24": "NA"},
        ]
        result = aggregate(rows, group_by="state", metric_column="col_2023_24", operation="sum")
        by_state = {r["state"]: r["result"] for r in result}
        assert by_state["Kerala"] == 2000.0
        assert by_state["Gujarat"] is None

    def test_coerce_numeric_does_not_mutate_and_parses_markers(self) -> None:
        original = [
            {"val": "₹1,500"},
            {"val": "12.5%"},
            {"val": "N/A"},
            {"val": "-"},
            {"val": "nil"},
            {"val": float("nan")},
        ]
        snapshot = [dict(r) for r in original]
        coerced = _coerce_numeric(original, "val")

        # Original untouched
        assert original[0]["val"] == snapshot[0]["val"]
        assert original[1]["val"] == snapshot[1]["val"]
        assert original[2]["val"] == snapshot[2]["val"]

        assert [r["val"] for r in coerced] == [1500.0, 12.5, None, None, None, None]

    def test_union_keys_across_rows_in_aggregate(self) -> None:
        rows = [
            {"State": "Kerala"},  # sparse row 0 missing metric column
            {"State": "Kerala", "Amount": "42"},
        ]
        res = aggregate(rows, group_by="state", metric_column="amount", operation="sum")
        assert res[0]["result"] == 42.0

    def test_header_collisions_deduplicated_and_reported(self) -> None:
        key_map, collisions = build_column_mapping(["Price (Rs)", "Price (Rs.)", "State"])
        assert key_map == {
            "Price (Rs)": "price_rs",
            "Price (Rs.)": "price_rs_2",
            "State": "state",
        }
        assert len(collisions) == 1
        assert collisions[0]["resolved_name"] == "price_rs_2"

        norm_rows, _, row_collisions = normalize_records_keys(
            [{"Price (Rs)": "10", "Price (Rs.)": "20", "State": "Goa"}]
        )
        assert norm_rows[0] == {"price_rs": "10", "price_rs_2": "20", "state": "Goa"}
        assert len(row_collisions) == 1


# ---------------------------------------------------------------------------
# 3. server.py snake_case filter mapping & keyless error message
# ---------------------------------------------------------------------------


class TestServerErgonomics:
    async def test_snake_case_filter_key_maps_back_to_original_key(self) -> None:
        sample_rows = [
            {"State Name": "Kerala", "Modal Price": "3000"},
            {"State Name": "Gujarat", "Modal Price": "2500"},
        ]

        async def fake_fetch_all(
            resource_id: str,
            *,
            filters: dict[str, str] | None = None,
            max_rows: int = 500,
            **kwargs: Any,
        ) -> server.client.FetchResult:
            if filters == {"state_name": "kerala"}:
                return server.client.FetchResult([], 0, max_rows)
            if filters is None:
                return server.client.FetchResult(sample_rows, len(sample_rows), max_rows)
            if filters == {"State Name": "Kerala"}:
                return server.client.FetchResult([sample_rows[0]], 1, max_rows)
            return server.client.FetchResult([], 0, max_rows)

        with patch.object(server.client, "fetch_all_records", side_effect=fake_fetch_all):
            res = await server.query_records(
                resource_id="res-1",
                filters={"state_name": "kerala"},
                max_rows=10,
            )

        assert res["rows_returned"] == 1
        assert res["records"][0]["state_name"] == "Kerala"
        assert res["resolved_filters"]["state_name"] == {
            "original": "kerala",
            "resolved": "Kerala",
            "original_column": "state_name",
            "resolved_column": "State Name",
        }

    async def test_inspect_schema_reports_union_keys_and_collisions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DATA_GOV_API_KEY", "mock-schema")
        server._clear_metadata_cache()
        payload = {
            "total": 2,
            "records": [
                {"Price (Rs)": "10", "State": "Goa"},
                {"Price (Rs)": "15", "Price (Rs.)": "20", "State": "Kerala"},
            ],
        }
        with patch.object(server.client, "fetch_resource_info", new=AsyncMock(return_value=payload)):
            res = await server.inspect_schema("res-1")

        snake_names = [c["snake_name"] for c in res["columns"]]
        assert snake_names == ["price_rs", "state", "price_rs_2"]
        assert len(res["column_collisions"]) == 1
        server._clear_metadata_cache()

    async def test_missing_api_key_returns_actionable_message(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("DATA_GOV_API_KEY", raising=False)
        token = _request_api_key.set("")
        try:
            for coro in (
                server.inspect_schema("res-1"),
                server.query_records("res-1"),
                server.aggregate_dataset("res-1", "state", "val"),
                server.join_on_geography("res-1", "res-2"),
                server.find_filter_values("res-1", "state", "guj"),
                server.export_dataset("res-1", "exports/out.csv"),
            ):
                res = await coro
                assert res["error"] == "api_key_required"
                assert "search_catalog" in res["message"]
                assert "DATA_GOV_API_KEY" in res["message"]
        finally:
            _request_api_key.reset(token)
