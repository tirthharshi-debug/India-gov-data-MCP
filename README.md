# Kynes (`india-gov-data-mcp`)

[![PyPI version](https://img.shields.io/pypi/v/india-gov-data-mcp.svg)](https://pypi.org/project/india-gov-data-mcp/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![MCP Compatible](https://img.shields.io/badge/MCP-Compatible-purple.svg)](https://modelcontextprotocol.io/)

Connect any AI assistant to India's Open Government Data portal (`data.gov.in`) to discover, inspect, query, aggregate, and cite public datasets without guessing UUIDs or doing shaky mental math.

**[Live Site](https://kynes.vercel.app/) · [PyPI](https://pypi.org/project/india-gov-data-mcp/) · [data.gov.in](https://www.data.gov.in/) · [GitHub](https://github.com/tirthharshi-debug/India-gov-data-MCP)**

---

## Quick Start

First, grab a free API key from [data.gov.in](https://www.data.gov.in/) (**My Account -> API Key**). You'll use it as `DATA_GOV_API_KEY` locally or as a header over remote HTTPS.

### Remote HTTPS (no install needed)

For **Claude Web & Desktop**, **ChatGPT**, **Cursor**, and **Antigravity**, use the guided setup at **[kynes.vercel.app](https://kynes.vercel.app/#setup)** or point your MCP client at:

```text
https://india-gov-data-mcp.onrender.com/mcp
```

Pass your key in either header for live API queries:

- `Authorization: Bearer YOUR_DATA_GOV_API_KEY`
- `X-API-Key: YOUR_DATA_GOV_API_KEY`

*(Free-tier hosting can sleep when idle. If the first call times out, check [health](https://india-gov-data-mcp.onrender.com/health) and retry.)*

### Local install (`uvx` or `pip`)

Run directly with [`uvx`](https://docs.astral.sh/uv/):

```bash
uvx india-gov-data-mcp
```

Or install globally with `pip`:

```bash
pip install india-gov-data-mcp
python -m datagov_mcp.server
```

### Claude Desktop (`claude_desktop_config.json`)

- **Windows:** `%APPDATA%\Claude\claude_desktop_config.json`
- **macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`

```json
{
  "mcpServers": {
    "india-gov-data-mcp": {
      "command": "uvx",
      "args": ["india-gov-data-mcp"],
      "env": {
        "DATA_GOV_API_KEY": "your_data_gov_api_key_here"
      }
    }
  }
}
```

### Cursor, Antigravity, Windsurf, Gemini CLI & VS Code

Most local MCP clients accept the same `mcpServers` block above:

- **Cursor:** `~/.cursor/mcp.json`
- **Antigravity:** `~/.gemini/config/mcp_config.json`
- **Windsurf:** `~/.codeium/windsurf/mcp_config.json`
- **Gemini CLI:** `~/.gemini/settings.json`

If `uvx` is not installed, swap `"command": "uvx"` and `"args": ["india-gov-data-mcp"]` for `"command": "python"` and `"args": ["-m", "datagov_mcp.server"]`.

---

## Tools

Version `0.2.1` exposes **9 tools**, **3 prompts**, and **4 resources** over both local stdio and remote Streamable HTTP.

| Tool | What it does |
| :--- | :--- |
| `search_catalog` | Find datasets by keyword with recency-first default ranking, strict year/range filtering (`only 2020`, `2019-2024`), `latest`/`till now` gap detection, and `freshness` / `coverage_warning` metadata. |
| `inspect_schema` | Fetch sample rows, infer column types (`numeric`, `date`, `state`, `district`, `text`), and show example values before querying. |
| `find_filter_values` | Match exact, substring, and fuzzy values in a column so filters don't miss due to casing or parenthetical labels (e.g., `Bengal Gram(Gram)(Whole)`). |
| `query_records` | Auto-paginate past the 100-row API cap, normalize column names to `snake_case`, canonicalize Indian state/district names, and explain 0-row results (`filter_no_match` with sample values or `dataset_empty`). |
| `aggregate_dataset` | Run deterministic `sum`, `avg`, `min`, `max`, or `count` queries in DuckDB with grouping, `top_n`, and sort order. |
| `join_on_geography` | Normalize state/district spelling variants (`Orissa` / `Odisha`, `Bangalore` / `Bengaluru`) across two datasets and inner-join them in DuckDB. |
| `time_series_summary` | Pre-aggregate values by period (FY, annual, monthly, date), compute deltas and percent changes, and flag missing periods. |
| `export_dataset` | Return CSV or JSON inline over HTTPS; write CSV, JSON, or Parquet locally in stdio mode (with path-traversal guards). |
| `get_citation` | Generate a structured citation with dataset title, `resource_id`, portal URL, applied filters, and ISO-8601 UTC retrieval timestamp. |

**Prompts:** `compare_states`, `mandi_price_check`, `dataset_audit`  
**Resources:** `datagov://geography/states`, `datagov://catalog/featured`, `datagov://catalog/sectors`, `datagov://dataset/{resource_id}/schema`

### Example questions to try

- *"Compare literacy rates and public health indicators between Kerala and Gujarat using data.gov.in, and cite the sources."*
- *"Find the newest state-level secondary dropout rate dataset, summarize the top and bottom 5 states in DuckDB, and flag any missing years."*
- *"Check wholesale mandi prices for Wheat in Punjab and Haryana, normalize state names, and export the table to `exports/wheat_mandi.csv`."*

---

## How It Works (Live API + Local Snapshot)

Every `search_catalog` call uses a dual-path design so discovery stays fast, current, and resilient:

1. **Live `data.gov.in` API:** Queries `/lists` directly using `filters[title]` + `sort[updated_date]=desc` (the live `/lists` endpoint ignores `?search=` and otherwise returns oldest records first).
2. **Local FTS5 SQLite snapshot:** Searches the bundled `catalog_snapshot.db` (**3,317 rows**, refreshed through December 2026, with 2,760 datasets updated in 2023-2026 across health, education, finance, agriculture, water, economy, census, NFHS, UDISE+, Ayushman Bharat, budget, employment, and more).

Results from both paths are merged, deduplicated, filtered for obvious placeholder/test uploads, and re-ranked by relevance, verified ministry/sector UUID provenance, and recency. If the live API times out, rate-limits, or has no API key on a request, the server still returns local snapshot matches tagged with `discovery_status`.

### Refreshing the snapshot yourself

```bash
datagov-sync-catalog --sector-weighted --fresh --atomic-swap --db-path src/datagov_mcp/data/catalog_snapshot.db
```

This pulls recent datasets politely with `--page-delay`, builds into a temporary DB, runs `PRAGMA integrity_check` and FTS5 count checks, prints year-bucket freshness stats, and swaps the file in cleanly.

---

## Configuration & Security

| Env var | Purpose |
| :--- | :--- |
| `DATA_GOV_API_KEY` | Your `data.gov.in` API key (used automatically in local stdio mode). |
| `DATA_GOV_ALLOW_ENV_KEY_OVER_HTTP` | Disabled by default so remote HTTP callers must send their own key header. Set to `1` only if you intentionally want the server key shared across HTTP requests. |
| `DATA_GOV_CATALOG_DB` | Optional path override for the SQLite catalog database. |

- DuckDB identifiers are validated against `^[a-zA-Z_][a-zA-Z0-9_]*$` and quoted; SQLite FTS5 queries sanitize operators before matching.
- Local `export_dataset` blocks `..` traversal, protected dotfiles, and mismatched extensions.
- Remote HTTP logs redact API keys and auth headers; duplicate leading `Bearer ` prefixes are stripped safely.

---

## Local Development

```bash
git clone https://github.com/tirthharshi-debug/India-gov-data-MCP
cd India-gov-data-mcp
python -m venv .venv
source .venv/bin/activate  # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[dev,http]"
pytest -q
bandit -r src/
```

CI runs `pytest`, `bandit`, and `pip-audit` on Python 3.11 through 3.13, plus builds the frontend under `web/`.

---

## Data Source, Freshness & Affiliation

All data comes from [data.gov.in](https://www.data.gov.in/) (Open Government Data Platform India, NIC / MeitY) under each dataset's published license (typically GODL-India). "Latest" only reflects what respective ministries have published on `data.gov.in` as structured APIs; delayed censuses or PDF-only releases on PIB, MoSPI, or ministry sites won't appear here until uploaded to the portal. Always check the `freshness` and `coverage_warning` fields before citing results.

Kynes (`india-gov-data-mcp`) is an independent open-source project released under the [MIT License](LICENSE). It is not affiliated with, endorsed by, or maintained by the Government of India or NIC.

## Links

- **Live site & setup guide:** [https://kynes.vercel.app/](https://kynes.vercel.app/)
- **PyPI package:** [https://pypi.org/project/india-gov-data-mcp/](https://pypi.org/project/india-gov-data-mcp/)
- **Source & issues:** [https://github.com/tirthharshi-debug/India-gov-data-MCP](https://github.com/tirthharshi-debug/India-gov-data-MCP)
- **Data portal:** [https://www.data.gov.in/](https://www.data.gov.in/)
