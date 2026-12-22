FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_GOV_CATALOG_DB=/app/data/catalog_snapshot.db

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/

RUN mkdir -p /app/data && pip install --upgrade pip && pip install ".[http]"

EXPOSE 8000

CMD ["python", "-m", "datagov_mcp.server_http"]
