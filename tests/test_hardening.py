"""Regression checks for credential isolation, parsing, and file boundaries."""

import csv
import io
import json
import logging
import sqlite3
import stat
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from datagov_mcp import analytics, catalog, client, indexer, server, server_http


@pytest.mark.parametrize("dump", [
    "api-key=sample123", "API%2DKey=sample123", "Api_Key=sample123",
    "Authorization: Bearer sample123", "{'Authorization': 'Bearer sample123'}",
    '{"X-API-Key": "sample123"}', "[(b'x-data-gov-api-key', b'sample123')]",
])
def test_redaction(dump):
    text = client._redact_secrets(dump)
    assert "sample123" not in text
    assert "REDACTED" in text


def test_transport_logging(monkeypatch):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    monkeypatch.setattr(logging.getLogger(), "handlers", [handler])
    for name in ("httpx", "httpcore"):
        transport = logging.getLogger(name)
        monkeypatch.setattr(transport, "filters", [])
        monkeypatch.setattr(transport, "level", logging.INFO)
    client.configure_http_logging()
    client.configure_http_logging()
    for name in ("httpx", "httpcore"):
        transport = logging.getLogger(name)
        assert transport.level == logging.WARNING
        assert transport.filters == [client._SECRET_FILTER]
    logging.getLogger("httpx").warning("GET https://example.test/?api-key=%s", "sample123")
    assert "api-key=REDACTED" in stream.getvalue()
    try:
        raise ValueError("X-API-Key: " + "sample123")
    except ValueError:
        logging.getLogger("httpcore.http11").exception("GET ?api%%2DKey=%s&offset=2", "sample123")
    assert "sample123" not in stream.getvalue()
    assert "REDACTED&offset=2" in stream.getvalue()
    assert "ValueError: X-API-Key: REDACTED" in stream.getvalue()


async def test_http_byok_and_cache_isolation(monkeypatch):
    monkeypatch.setenv("DATA_GOV_API_KEY", "local-only")
    monkeypatch.delenv("DATA_GOV_ALLOW_ENV_KEY_OVER_HTTP", raising=False)
    server._clear_metadata_cache()

    async def app(scope, receive, send):
        results.append(await server.inspect_schema("catalog-1"))

    results = []
    gateway = server_http.HttpGatewayMiddleware(app)

    async def lookup(headers=()):
        receive = AsyncMock(return_value={"type": "http.request", "body": b""})
        await gateway({"type": "http", "headers": headers}, receive, None)
        return results.pop()

    async def metadata(resource_id):
        return {"records": [{"sample": client._api_key()}]}

    try:
        with patch.object(client, "fetch_resource_info", side_effect=metadata) as fetch:
            for value in (b"first", b"second", b"first"):
                data = await lookup([(b"x-api-key", value)])
                assert data["sample_rows"] == [{"sample": value.decode()}]
            assert fetch.await_count == 2
            assert (await lookup())["error"] == "api_key_required"
            monkeypatch.setenv("DATA_GOV_ALLOW_ENV_KEY_OVER_HTTP", "true")
            assert (await lookup())["error"] == "api_key_required"
            monkeypatch.setenv("DATA_GOV_ALLOW_ENV_KEY_OVER_HTTP", "1")
            assert (await lookup())["sample_rows"] == [{"sample": "local-only"}]
            assert client._api_key() == "local-only"
            assert not client._in_http_request.get()
    finally:
        server._clear_metadata_cache()


async def test_citation_fallback(monkeypatch):
    monkeypatch.delenv("DATA_GOV_API_KEY", raising=False)
    assert (await server.get_citation("no-title"))["title_status"] == "api_key_required"
    monkeypatch.setenv("DATA_GOV_API_KEY", "mock")
    with patch.object(client, "fetch_resource", new=AsyncMock(side_effect=RuntimeError)):
        assert (await server.get_citation("no-title"))["title_status"] == "unavailable"


async def test_disabled_tls_warns(monkeypatch, caplog):
    monkeypatch.setenv("DATA_GOV_VERIFY_SSL", "0")
    async with client._build_client():
        assert "DATA_GOV_VERIFY_SSL" in caplog.text


def test_prompt_arguments():
    arg = "one\ntwo\r\x00\t" + "x" * 300
    for prompt in (server.compare_states(arg, arg, arg), server.mandi_price_check(arg, arg),
                   server.dataset_audit(arg)):
        assert "one two" in prompt
        assert "one\ntwo" not in prompt and "x" * 257 not in prompt
        assert not any(c in prompt for c in "\r\x00\t")


@pytest.mark.parametrize("rid", ["", "../bad", "../../lists", "x/y", "x?y", "x#y", "x\n", "x" * 129])
async def test_invalid_resource_id_rejected_before_request(rid):
    with patch.object(client, "_build_client") as build:
        for fn in (client.fetch_resource, client.fetch_all_records, server.get_citation):
            with pytest.raises(ValueError, match="resource_id"):
                await fn(rid)
        build.assert_not_called()


def test_valid_catalog_ids():
    for rid in ("a" * 32, "9ef84268-d588-465a-a308-a864a43d0070", "abc_123-xyz", "b" * 128):
        assert client.validate_resource_id(rid) == rid


def test_retry_after_dates_and_limits():
    with patch.object(client, "datetime") as clock:
        clock.now.return_value = datetime(2025, 1, 1, tzinfo=timezone.utc)
        assert client._parse_retry_after("Wed, 01 Jan 2025 00:00:04 GMT", 1) == 4
        assert client._parse_retry_after("Tue, 31 Dec 2024 23:59:59 GMT", 1) == 0
    for invalid in ("nan", "inf", "-Infinity", "invalid", None):
        assert client._parse_retry_after(invalid, 1.5) == 1.5
    assert client._parse_retry_after("-7", 1) == 0
    assert client._parse_retry_after("1000000", 1) == client.MAX_RETRY_AFTER


def test_export_root_and_csv_text(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_GOV_EXPORT_DIR", str(tmp_path / "exports"))
    values = ["=1", "+2", "-3", "@name", "\ttext", "\rtext"]
    rows = [{"value": value} for value in values + [-3, "plain"]]
    info = analytics.export_records(rows, "nested/test.csv")
    path = tmp_path / "exports" / "nested" / "test.csv"
    assert Path(info["output_path"]) == path
    inline = analytics.render_records_inline(rows)["content"]
    assert path.read_bytes() == inline.encode()
    parsed = list(csv.DictReader(io.StringIO(inline, newline="")))
    assert [row["value"] for row in parsed] == ["'" + v for v in values] + ["-3", "plain"]
    assert json.loads(analytics.render_records_inline(rows, "json")["content"]) == rows
    with pytest.raises(ValueError, match="outside"):
        analytics.export_records(rows, str(tmp_path / "out.csv"))
    for unc in (r"\\server\share\out.csv", "//server/share/out.csv"):
        with pytest.raises(ValueError, match="UNC"):
            analytics.export_records(rows, unc)
    monkeypatch.delenv("DATA_GOV_EXPORT_DIR")
    monkeypatch.chdir(tmp_path)
    assert analytics._validate_export_path("test.csv", "csv") == tmp_path / "exports" / "test.csv"


@pytest.mark.parametrize("where", ["parent", "file", "sidecar"])
def test_reject_links_before_file_access(tmp_path, monkeypatch, where):
    # Simulate lstat on systems where symlink creation requires special privileges.
    monkeypatch.setenv("DATA_GOV_EXPORT_DIR", str(tmp_path))
    path = tmp_path / "export" / "data.csv"
    target = {"parent": path.parent, "file": path, "sidecar": Path(f"{path}-wal")}[where]
    original = Path.lstat

    def lstat(p):
        if p == target:
            return SimpleNamespace(st_mode=stat.S_IFLNK)
        return original(p)

    monkeypatch.setattr(Path, "lstat", lstat)
    if where != "sidecar":
        with pytest.raises(ValueError, match="Symlink"):
            analytics.export_records([], str(path))
    with pytest.raises(ValueError, match="Symlink"):
        indexer.finalize_snapshot(path)
    assert not path.parent.exists()


def test_busy_checkpoint_preserves_sidecars(tmp_path):
    db = tmp_path / "catalog.db"
    sidecar = Path(f"{db}-wal")
    sidecar.write_bytes(b"fixture")
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = (1, 8, 4)
    with patch.object(indexer.sqlite3, "connect", return_value=conn):
        with pytest.raises(RuntimeError, match="checkpoint"):
            indexer.finalize_snapshot(db)
    conn.close.assert_called_once()
    assert sidecar.read_bytes() == b"fixture"


def test_literal_like_metadata_and_fallback():
    literal = r"rate\10%_"
    with closing(sqlite3.connect(":memory:")) as conn:
        catalog._init_cache(conn)
        catalog._upsert_entries(conn, [
            catalog.CatalogEntry("one", literal, ministry=literal, sector=literal),
            catalog.CatalogEntry("two", r"rate\1000", ministry=r"rate\1000", sector=r"rate\1000"),
        ])
        for name in ("sector", "ministry"):
            hits = catalog._search_cache(conn, "rate", 5, **{name: literal})
            assert [hit.resource_id for hit in hits] == ["one"]
        conn.execute("DROP TABLE catalog_fts")
        hits = catalog._search_cache(conn, literal, 5)
        assert [hit.resource_id for hit in hits] == ["one"]
