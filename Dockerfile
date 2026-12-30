# syntax=docker/dockerfile:1
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_GOV_CATALOG_DB=/app/data/catalog_snapshot.db

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/

RUN pip install ".[http]" \
    && useradd --system --create-home appuser \
    && install -d -o appuser -g appuser /app/data

USER appuser
ARG CATALOG_SNAPSHOT_URL=""
ARG CATALOG_SNAPSHOT_SHA256=""
RUN python - <<'PY'
import hashlib
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx

source = os.environ.get("CATALOG_SNAPSHOT_URL", "")
expected = os.environ.get("CATALOG_SNAPSHOT_SHA256", "").lower()
if not source:
    if expected:
        raise SystemExit("Checksum supplied without a snapshot URL")
    raise SystemExit(0)

target = Path(os.environ["DATA_GOV_CATALOG_DB"])
pending = target.with_suffix(".part")
digest = hashlib.sha256()
asset_hosts = {"release-assets.githubusercontent.com", "objects.githubusercontent.com",
               "github-releases.githubusercontent.com"}
with httpx.Client(timeout=30, follow_redirects=False) as client:
    url = httpx.URL(source)
    for hop in range(5):
        release = url.host == "github.com" and re.fullmatch(
            r"/[\w.-]+/[\w.-]+/releases/(?:latest/)?download/.+", url.path
        )
        if (url.scheme != "https" or url.port not in (None, 443) or url.userinfo
                or not (release or (hop and url.host in asset_hosts))):
            raise SystemExit("Expected an HTTPS GitHub release asset")
        with client.stream("GET", url) as response:
            if response.has_redirect_location:
                url = url.join(response.headers["location"])
                continue
            response.raise_for_status()
            with pending.open("xb") as output:
                for chunk in response.iter_bytes():
                    digest.update(chunk)
                    output.write(chunk)
            break
    else:
        raise SystemExit("Too many snapshot redirects")

if expected and digest.hexdigest() != expected:
    raise SystemExit("Catalog SHA-256 mismatch")
with closing(sqlite3.connect(pending.as_uri() + "?mode=ro", uri=True)) as db:
    if db.execute("PRAGMA integrity_check;").fetchall() != [("ok",)]:
        raise SystemExit("Catalog integrity check failed")
    db.execute("SELECT 1 FROM catalog LIMIT 1")
pending.replace(target)
PY

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import urllib.request; from datagov_mcp.server_http import _env_int; urllib.request.urlopen('http://127.0.0.1:%d/health' % _env_int('PORT', 8000, 1, 65535), timeout=3).close()"]

CMD ["python", "-m", "datagov_mcp.server_http"]
