export const LINKS = {
  mcpUrl: "https://india-gov-data-mcp.onrender.com/mcp",
  healthUrl: "https://india-gov-data-mcp.onrender.com/health",
  github: "https://github.com/tirthharshi-debug/India-gov-data-MCP",
  pypi: "https://pypi.org/project/india-gov-data-mcp/",
  dataGov: "https://data.gov.in",
  license: "https://github.com/tirthharshi-debug/India-gov-data-MCP/blob/main/LICENSE",
};

export const WHY_LAYER_CARDS = [
  {
    id: "fts5",
    index: "01",
    category: "Dataset Discovery",
    tag: "FTS5",
    tool: "search_catalog",
    withLayer: {
      title: "Finds the right dataset",
      description:
        "Translates plain questions into exact government catalogs without memorizing IDs.",
    },
    withoutLayer: {
      title: "Guesses wrong datasets",
      description:
        "AI hallucinates resource IDs or picks outdated files from memory.",
    },
  },
  {
    id: "filters",
    index: "02",
    category: "Name & Filter Matching",
    tag: "Alias map",
    tool: "find_filter_values",
    withLayer: {
      title: "Understands real spelling",
      description:
        "Handles state, district, and name variants so queries don't come back empty.",
    },
    withoutLayer: {
      title: "Breaks on typos & aliases",
      description:
        "Minor spelling differences silently return zero rows or incomplete answers.",
    },
  },
  {
    id: "duckdb",
    index: "03",
    category: "Safe Analytics",
    tag: "DuckDB",
    tool: "aggregate_dataset",
    withLayer: {
      title: "Summarizes big files safely",
      description:
        "Analyzes only the slice you need in memory instead of choking on huge tables.",
    },
    withoutLayer: {
      title: "Overloads on raw CSVs",
      description:
        "Truncates rows mid-file or produces rough, inaccurate mental math.",
    },
  },
  {
    id: "citations",
    index: "04",
    category: "Verifiable Citations",
    tag: "Citations",
    tool: "get_citation",
    withLayer: {
      title: "Receipts on every claim",
      description:
        "Attaches official data.gov.in links and source metadata to every number.",
    },
    withoutLayer: {
      title: "Unverifiable claims",
      description:
        "Delivers confident summaries with no traceable link back to official data.",
    },
  },
];

export const TOOL_BANDS = [
  {
    id: "find",
    label: "Find & Match",
    columns: 3,
    items: [
      {
        name: "search_catalog",
        title: "Find a dataset",
        description: "Search public datasets by topic without IDs.",
      },
      {
        name: "inspect_schema",
        title: "Preview columns",
        description: "See fields, dates, and categories before asking.",
      },
      {
        name: "find_filter_values",
        title: "Match exact spellings",
        description: "Resolve state, district, and item names cleanly.",
      },
    ],
  },
  {
    id: "analyze",
    label: "Read & Compare",
    columns: 2,
    items: [
      {
        name: "query_records",
        title: "Fetch matching rows",
        description: "Read paginated records with clean column names.",
      },
      {
        name: "aggregate_dataset",
        title: "Summarize totals",
        description: "Compute exact sums, averages, ranges, and counts.",
      },
      {
        name: "join_on_geography",
        title: "Compare by place",
        description: "Join two datasets by normalized state or district.",
      },
      {
        name: "time_series_summary",
        title: "Track trends over time",
        description: "Group values by period and flag missing years.",
      },
    ],
  },
  {
    id: "verify",
    label: "Verify & Export",
    columns: 2,
    items: [
      {
        name: "get_citation",
        title: "Cite the source",
        description: "Attach the official link, filters, and timestamp.",
      },
      {
        name: "export_dataset",
        title: "Download your slice",
        description: "Output CSV or JSON online, or Parquet locally.",
      },
    ],
  },
];

export const EXAMPLE_ITEMS = [
  {
    id: "compare_states",
    category: "Education & health",
    title: "Compare two states",
    description:
      "Compare literacy, public health, or education indicators across two states with citations.",
    example:
      "Compare literacy rates and public health indicators between Kerala and Gujarat using data.gov.in, and cite the sources.",
  },
  {
    id: "spending_gaps",
    category: "Public spending",
    title: "Track public spending & gaps",
    description:
      "Check allocated vs. utilized healthcare or drinking-water funds and flag missing years.",
    example:
      "Track allocated vs. utilized healthcare or drinking-water funds across recent years on data.gov.in, and flag missing periods.",
  },
  {
    id: "dataset_audit",
    category: "Data quality",
    title: "Audit a dataset",
    description:
      "Check column coverage, freshness, and caveats before relying on a dataset's numbers.",
    example:
      "Audit the latest education or health dataset on data.gov.in: summarize columns, coverage, freshness, and caveats.",
  },
];

export const RESOURCE_ITEMS = [
  {
    name: "datagov://geography/states",
    title: "State & UT directory",
    description:
      "Standard names and spelling variants for all 36 Indian states and union territories.",
  },
  {
    name: "datagov://catalog/featured",
    title: "Featured datasets",
    description:
      "Curated starter list of high-demand public datasets from data.gov.in.",
  },
  {
    name: "datagov://catalog/sectors",
    title: "Topic categories",
    description: "Normalized sector counts across the indexed catalog.",
  },
  {
    name: "datagov://dataset/{resource_id}/schema",
    title: "Saved column layout",
    description: "Cached or live column structure for any dataset ID.",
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
