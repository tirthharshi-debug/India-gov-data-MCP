export const LINKS = {
  mcpUrl: "https://india-gov-data-mcp.onrender.com/mcp",
  healthUrl: "https://india-gov-data-mcp.onrender.com/health",
  github: "https://github.com/tirthharshi-debug/India-gov-data-MCP",
  pypi: "https://pypi.org/project/india-gov-data-mcp/",
  dataGov: "https://www.data.gov.in/",
  license: "https://github.com/tirthharshi-debug/India-gov-data-MCP/blob/main/LICENSE",
};

export const VERSION = "0.2.1";

export const ARCHITECTURE_CARDS = [
  {
    id: "fts5",
    title: "SQLite FTS5 catalog discovery",
    tool: "search_catalog",
    description:
      "data.gov.in hides datasets behind UUID resource IDs. A local SQLite FTS5 index searches curated datasets immediately and falls back to the live catalog API when needed.",
  },
  {
    id: "filters",
    title: "Smart filter resolution",
    tool: "find_filter_values",
    description:
      "API filters are case-sensitive and include parenthetical names like Bengal Gram(Gram)(Whole). Fuzzy lookup and single-match fallback keep queries from returning empty rows.",
  },
  {
    id: "duckdb",
    title: "In-memory DuckDB analytics",
    tool: "aggregate_dataset",
    description:
      "Filtered rows load into a transient in-memory DuckDB instance to compute sum, avg, min, max, count, and state or district joins without bloating the model context.",
  },
  {
    id: "citations",
    title: "Verifiable citations",
    tool: "get_citation",
    description:
      "Every citation block records the dataset title, resource_id, direct data.gov.in URL, applied filters, and ISO-8601 UTC retrieval timestamp.",
  },
];

export const TOOLS = [
  { name: "search_catalog", summary: "Keyword search across local FTS5 seed/cache and live API" },
  { name: "inspect_schema", summary: "Sample rows, inferred types, and categorical casing" },
  { name: "find_filter_values", summary: "Exact, substring, and fuzzy filter string lookup" },
  { name: "query_records", summary: "Auto-paginated fetch with snake_case and geo normalization" },
  { name: "aggregate_dataset", summary: "Exact sum, avg, min, max, and count via DuckDB" },
  { name: "join_on_geography", summary: "State or district inner join across normalized variants" },
  { name: "time_series_summary", summary: "Summarize values by period and identify gaps" },
  { name: "export_dataset", summary: "Remote HTTP supports inline CSV and JSON only. Parquet exports require local stdio." },
  { name: "get_citation", summary: "Official portal URL, filters, and UTC timestamp" },
];

export const PROMPTS = [
  { name: "compare_states", summary: "Compare two states on a topic" },
  { name: "mandi_price_check", summary: "Check commodity prices in a state" },
  { name: "dataset_audit", summary: "Review a dataset’s schema and data quality" },
];

export const RESOURCES = [
  { name: "datagov://geography/states", summary: "Canonical state and union territory names" },
  { name: "datagov://catalog/featured", summary: "Featured datasets" },
  { name: "datagov://catalog/sectors", summary: "Catalog sectors" },
  { name: "datagov://dataset/{id}/schema", summary: "Schema for a dataset ID" },
];

export const REMOTE_TABS = [
  {
    id: "claude",
    label: "Claude",
    hint: "Add via Claude Code CLI or paste the Server URL into Claude custom connector settings.",
    code: `claude mcp add --transport http india-gov-data-mcp \\
  https://india-gov-data-mcp.onrender.com/mcp \\
  --header "Authorization: Bearer YOUR_DATA_GOV_API_KEY"`,
    note: "You can also pass X-API-Key instead of Authorization: Bearer.",
  },
  {
    id: "chatgpt",
    label: "ChatGPT",
    hint: "Open Settings, Connectors (Developer Mode), and create a custom MCP connector.",
    code: `Server URL:      https://india-gov-data-mcp.onrender.com/mcp
Authentication:  No authentication (keyless seed catalog search)
Live API header: Authorization: Bearer YOUR_DATA_GOV_API_KEY
                 or X-API-Key: YOUR_DATA_GOV_API_KEY`,
    note: "No authentication lets ChatGPT browse the built-in SQLite FTS5 seed catalog. Live record queries require your free DATA_GOV_API_KEY.",
  },
  {
    id: "cursor",
    label: "Cursor",
    hint: "Add to ~/.cursor/mcp.json (or %USERPROFILE%\\.cursor\\mcp.json on Windows).",
    code: `{
  "mcpServers": {
    "india-gov-data-mcp": {
      "url": "https://india-gov-data-mcp.onrender.com/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_DATA_GOV_API_KEY"
      }
    }
  }
}`,
    note: "Restart Cursor after saving mcp.json. Retry once if the Render free tier is waking up.",
  },
  {
    id: "antigravity",
    label: "Antigravity",
    hint: "Add to ~/.gemini/config/mcp_config.json (or %USERPROFILE%\\.gemini\\config\\mcp_config.json on Windows).",
    code: `{
  "mcpServers": {
    "india-gov-data-mcp": {
      "serverUrl": "https://india-gov-data-mcp.onrender.com/mcp",
      "headers": {
        "X-API-Key": "YOUR_DATA_GOV_API_KEY"
      }
    }
  }
}`,
    note: "Both X-API-Key and Authorization: Bearer headers are accepted by the HTTP server.",
  },
];

export const LOCAL_INSTALL_CODE = `pip install india-gov-data-mcp`;

export const LOCAL_CONFIG_CODE = `{
  "mcpServers": {
    "india-gov-data-mcp": {
      "command": "india-gov-data-mcp",
      "env": {
        "DATA_GOV_API_KEY": "YOUR_DATA_GOV_API_KEY"
      }
    }
  }
}`;

export const LOCAL_SYNC_CODE = `datagov-sync-catalog --pages 15`;

export const EXAMPLE_PROMPTS = [
  {
    category: "Road safety",
    prompt:
      "Search data.gov.in for state-wise road accident datasets, inspect the schema, summarize recent figures for Gujarat, and include the official citation.",
    tools: ["search_catalog", "inspect_schema", "get_citation"],
  },
  {
    category: "Census 2011 literacy",
    prompt:
      "Find the State-wise Literacy Rate (Census 2011) dataset, compare Kerala and Bihar across total, male, and female rates, and cite the source.",
    tools: ["search_catalog", "aggregate_dataset", "get_citation"],
  },
  {
    category: "Mandi prices",
    prompt:
      "Using the daily mandi prices dataset, resolve the exact commodity name for gram in Gujarat, compute average modal_price by district, and include a citation.",
    tools: ["find_filter_values", "aggregate_dataset", "get_citation"],
  },
  {
    category: "CPCB air quality",
    prompt:
      "Search for real-time CPCB Air Quality Index data, inspect the schema, filter stations in Maharashtra and Karnataka, and export the cleaned rows to exports/aqi.csv.",
    tools: ["search_catalog", "query_records", "export_dataset"],
  },
];
