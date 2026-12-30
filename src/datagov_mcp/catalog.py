"""
Catalog search and local seed index for ``data.gov.in`` datasets.

Features
--------
* Configurable SQLite DB path via ``DATA_GOV_CATALOG_DB`` env var (falling back
  to ``~/.datagov_mcp_cache.db``) with optional bundled snapshot import.
* WAL mode, busy timeout, and thread-safe access via ``asyncio.to_thread``.
* Incremental FTS5 updates via SQLite triggers (no full-table rebuild per write).
* Weighted BM25 ranking, prefix matching (``*``), and ``OR`` fallback when
  strict ``AND`` queries return 0 hits.
* Optional freshness/schema metadata (``updated_at``, ``field_names``,
  ``total_records``) preserved in a backwards-compatible way.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
import unicodedata
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from datagov_mcp.client import MissingApiKeyError, UpstreamError, search_catalog_api

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class CatalogEntry:
    """A single discoverable dataset on data.gov.in."""

    resource_id: str
    title: str
    description: str = ""
    ministry: str = ""
    sector: str = ""
    source: str = ""  # "seed" | "api" | "cache"
    updated_at: str = ""
    field_names: str = ""
    total_records: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "data_trust": "untrusted_upstream"}


def entry_from_api_record(rec: dict[str, Any], *, source: str = "api") -> CatalogEntry | None:
    """Extract a ``CatalogEntry`` from a shifting data.gov.in catalog API record."""
    if not isinstance(rec, dict):
        return None
    rid = rec.get("resource_id") or rec.get("index_name") or rec.get("id") or ""
    title = rec.get("title") or rec.get("name") or ""
    if not rid or not title:
        return None

    ministry = rec.get("org") or rec.get("ministry") or rec.get("department") or ""
    if isinstance(ministry, list):
        ministry = ", ".join(str(m) for m in ministry if m)

    sector = rec.get("sector") or rec.get("catalog_name") or ""
    if isinstance(sector, list):
        sector = ", ".join(str(s) for s in sector if s)

    description = rec.get("desc") or rec.get("description") or rec.get("notes") or ""
    updated_at = (
        rec.get("updated_date")
        or rec.get("updated_at")
        or rec.get("modified")
        or ""
    )

    raw_fields = rec.get("field") or rec.get("fields") or rec.get("field_names") or ""
    if isinstance(raw_fields, list):
        names = [
            f.get("name") or f.get("id") or "" if isinstance(f, dict) else str(f)
            for f in raw_fields
        ]
        field_names = ", ".join(n for n in names if n)
    else:
        field_names = str(raw_fields)

    raw_total = rec.get("total_records")
    if raw_total is None:
        raw_total = rec.get("total")
    total_records: int | None = None
    if raw_total is not None and raw_total != "":
        try:
            total_records = int(raw_total)
        except (TypeError, ValueError):
            total_records = None

    return CatalogEntry(
        resource_id=str(rid),
        title=str(title)[:1024],
        description=str(description)[:4096],
        ministry=str(ministry),
        sector=str(sector),
        source=source,
        updated_at=str(updated_at),
        field_names=field_names,
        total_records=total_records,
    )


# ---------------------------------------------------------------------------
# Curated seed index: high-value, well-known datasets
# ---------------------------------------------------------------------------

SEED_INDEX: list[CatalogEntry] = [
    CatalogEntry(
        resource_id="9ef84268-d588-465a-a308-a864a43d0070",
        title="Daily Wholesale Prices of Agricultural Commodities (Mandi Prices)",
        description="Daily wholesale prices of agricultural commodities at APMC mandis across India including commodity name, variety, state, district, market, min/max/modal prices.",
        ministry="Ministry of Agriculture and Farmers' Welfare",
        sector="Agriculture",
        source="seed",
    ),
    CatalogEntry(
        resource_id="3b01bcb8-0b14-4abf-b6f2-c1bfd384ba69",
        title="Real-Time Air Quality Index (AQI) from CPCB Monitoring Stations",
        description="Real-time AQI data from CPCB (Central Pollution Control Board) monitoring stations across Indian cities including PM2.5, PM10, NO2, SO2, O3 values.",
        ministry="Ministry of Environment, Forest and Climate Change",
        sector="Environment",
        source="seed",
    ),
    CatalogEntry(
        resource_id="d6525529-ebf9-4cd5-b77f-aab5ccb1e8c3",
        title="PMGSY Road Construction Progress (Pradhan Mantri Gram Sadak Yojana)",
        description="State-wise and district-wise progress of rural road construction under PMGSY including sanctioned length, completed length, and habitations connected.",
        ministry="Ministry of Rural Development",
        sector="Infrastructure",
        source="seed",
    ),
    CatalogEntry(
        resource_id="6176ee09-3d56-4a3b-8115-21841576b2f6",
        title="Indian Railways Station Codes and Names",
        description="Complete list of Indian railway station codes, station names, and zones.",
        ministry="Ministry of Railways",
        sector="Transport",
        source="seed",
    ),
    CatalogEntry(
        resource_id="1d19077c-4560-4d84-83b1-691784d1294e",
        title="PIN Code Directory of India",
        description="Complete PIN code directory with office name, district, state, and division details.",
        ministry="Ministry of Communications",
        sector="Communications",
        source="seed",
    ),
    CatalogEntry(
        resource_id="f1950b97-5ed5-4700-b08a-afdb72c960b2",
        title="State-wise and Item-wise Consumer Price Index (CPI) Numbers",
        description="Consumer Price Index numbers for rural, urban, and combined across states and items used for inflation measurement.",
        ministry="Ministry of Statistics and Programme Implementation",
        sector="Economy",
        source="seed",
    ),
    CatalogEntry(
        resource_id="370d6500-d518-4473-98b3-7b4a0e5c48c0",
        title="State-wise Census Population Data",
        description="State-wise population figures from Census of India including rural/urban breakup, decadal growth, density, and sex ratio.",
        ministry="Ministry of Home Affairs",
        sector="Demographics",
        source="seed",
    ),
    CatalogEntry(
        resource_id="bb1ef13a-ad3c-429c-9b1f-4a0e43eed4be",
        title="State-wise Electricity Generation and Consumption",
        description="Monthly and annual electricity generation, installed capacity, consumption, and T&D losses across Indian states and power utilities.",
        ministry="Ministry of Power",
        sector="Energy",
        source="seed",
    ),
    CatalogEntry(
        resource_id="4a46ef0b-5ef6-437d-a3ae-0dbb14e57944",
        title="Health Infrastructure: Hospitals, PHCs, CHCs, Sub-Centres",
        description="State and district-wise count of government hospitals, PHCs (Primary Health Centres), CHCs, sub-centres and beds availability.",
        ministry="Ministry of Health and Family Welfare",
        sector="Health",
        source="seed",
    ),
    CatalogEntry(
        resource_id="a3ddc24d-80df-45a3-a3d3-7c3c0ea2d51c",
        title="State-wise Literacy Rate (Census 2011)",
        description="State-wise total, male, and female literacy rates from Census 2011.",
        ministry="Ministry of Home Affairs",
        sector="Education",
        source="seed",
    ),
    CatalogEntry(
        resource_id="80be9e14-7cbc-4bbb-b2a3-de3025b1b7f8",
        title="Water Quality Monitoring Data (CPCB)",
        description="Station-wise water quality parameters (BOD, DO, pH, coliform) for rivers, lakes, and groundwater across India.",
        ministry="Ministry of Jal Shakti",
        sector="Environment",
        source="seed",
    ),
    CatalogEntry(
        resource_id="4d49a9d4-ed75-4597-bb8e-8e32d0c79f1b",
        title="State-wise and Crop-wise Agricultural Production Statistics",
        description="Area, production, and yield of principal crops across states and seasons (Kharif, Rabi, Zaid).",
        ministry="Ministry of Agriculture and Farmers' Welfare",
        sector="Agriculture",
        source="seed",
    ),
]


# ---------------------------------------------------------------------------
# SQLite cache configuration & helpers
# ---------------------------------------------------------------------------

_DEFAULT_DB_PATH = Path.home() / ".datagov_mcp_cache.db"
_DB_PATH = _DEFAULT_DB_PATH
BUNDLED_SNAPSHOT_PATH = Path(__file__).resolve().parent / "data" / "catalog_snapshot.db"
_DB_LOCK = threading.Lock()
_SQLITE_TIMEOUT_SECONDS = 5.0


def get_db_path() -> Path:
    """Resolve the active catalog SQLite DB path.

    Priority:
    1. ``DATA_GOV_CATALOG_DB`` environment variable (if non-empty)
    2. Explicit override of module ``_DB_PATH`` (if changed from default)
    3. ``~/.datagov_mcp_cache.db``
    """
    env_path = os.getenv("DATA_GOV_CATALOG_DB", "").strip()
    if env_path:
        return Path(env_path)
    return _DB_PATH


def _connect(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path if db_path is not None else get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=_SQLITE_TIMEOUT_SECONDS)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(f"PRAGMA busy_timeout={int(_SQLITE_TIMEOUT_SECONDS * 1000)};")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def _init_cache(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS catalog (
            resource_id   TEXT PRIMARY KEY,
            title         TEXT NOT NULL,
            description   TEXT DEFAULT '',
            ministry      TEXT DEFAULT '',
            sector        TEXT DEFAULT '',
            source        TEXT DEFAULT 'api',
            updated_at    TEXT DEFAULT '',
            field_names   TEXT DEFAULT '',
            total_records INTEGER
        )
        """
    )

    # Migrate legacy DBs missing optional Wave 2 metadata columns
    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(catalog)").fetchall()}
    migrations = {
        "updated_at": "TEXT DEFAULT ''",
        "field_names": "TEXT DEFAULT ''",
        "total_records": "INTEGER",
    }
    for col, col_def in migrations.items():
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE catalog ADD COLUMN {col} {col_def}")

    conn.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS catalog_fts "
        "USING fts5(resource_id, title, description, ministry, sector, "
        "content=catalog, content_rowid=rowid)"
    )

    existing_triggers = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='catalog'"
        ).fetchall()
    }
    created_triggers = False
    if "catalog_ai" not in existing_triggers:
        conn.execute(
            """
            CREATE TRIGGER catalog_ai AFTER INSERT ON catalog BEGIN
                INSERT INTO catalog_fts(rowid, resource_id, title, description, ministry, sector)
                VALUES (new.rowid, new.resource_id, new.title, new.description, new.ministry, new.sector);
            END;
            """
        )
        created_triggers = True
    if "catalog_ad" not in existing_triggers:
        conn.execute(
            """
            CREATE TRIGGER catalog_ad AFTER DELETE ON catalog BEGIN
                INSERT INTO catalog_fts(catalog_fts, rowid, resource_id, title, description, ministry, sector)
                VALUES('delete', old.rowid, old.resource_id, old.title, old.description, old.ministry, old.sector);
            END;
            """
        )
        created_triggers = True
    if "catalog_au" not in existing_triggers:
        conn.execute(
            """
            CREATE TRIGGER catalog_au AFTER UPDATE ON catalog BEGIN
                INSERT INTO catalog_fts(catalog_fts, rowid, resource_id, title, description, ministry, sector)
                VALUES('delete', old.rowid, old.resource_id, old.title, old.description, old.ministry, old.sector);
                INSERT INTO catalog_fts(rowid, resource_id, title, description, ministry, sector)
                VALUES (new.rowid, new.resource_id, new.title, new.description, new.ministry, new.sector);
            END;
            """
        )
        created_triggers = True

    # One-time rebuild only when attaching triggers to a pre-existing populated DB
    if created_triggers:
        row_count = conn.execute("SELECT COUNT(*) FROM catalog").fetchone()[0]
        if row_count > 0:
            conn.execute("INSERT INTO catalog_fts(catalog_fts) VALUES('rebuild')")

    conn.commit()


def _upsert_entries_stats(
    conn: sqlite3.Connection, entries: list[CatalogEntry]
) -> tuple[int, int]:
    """Incrementally upsert *entries* inside a single transaction.

    Returns ``(inserted_count, updated_count)`` using FTS5 triggers instead of
    full-table FTS rebuilds.
    """
    if not entries:
        return 0, 0

    deduped: dict[str, CatalogEntry] = {}
    for e in entries:
        if e.resource_id:
            deduped[e.resource_id] = e
    unique_entries = list(deduped.values())
    if not unique_entries:
        return 0, 0

    existing_ids: set[str] = set()
    rids = [e.resource_id for e in unique_entries]
    for i in range(0, len(rids), 500):
        chunk = rids[i : i + 500]
        placeholders = ", ".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT resource_id FROM catalog WHERE resource_id IN ({placeholders})",  # nosec B608
            chunk,
        ).fetchall()
        existing_ids.update(r[0] for r in rows)

    inserted = sum(1 for e in unique_entries if e.resource_id not in existing_ids)
    updated = len(unique_entries) - inserted

    conn.executemany(
        """
        INSERT INTO catalog (
            resource_id, title, description, ministry, sector, source,
            updated_at, field_names, total_records
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(resource_id) DO UPDATE SET
            title = excluded.title,
            description = excluded.description,
            ministry = COALESCE(NULLIF(excluded.ministry, ''), catalog.ministry),
            sector = COALESCE(NULLIF(excluded.sector, ''), catalog.sector),
            source = excluded.source,
            updated_at = CASE
                WHEN excluded.updated_at != '' THEN excluded.updated_at
                ELSE catalog.updated_at
            END,
            field_names = CASE
                WHEN excluded.field_names != '' THEN excluded.field_names
                ELSE catalog.field_names
            END,
            total_records = COALESCE(excluded.total_records, catalog.total_records)
        """,
        [
            (
                e.resource_id,
                e.title,
                e.description,
                e.ministry,
                e.sector,
                e.source,
                e.updated_at,
                e.field_names,
                e.total_records,
            )
            for e in unique_entries
        ],
    )
    conn.commit()
    return inserted, updated


def _upsert_entries(conn: sqlite3.Connection, entries: list[CatalogEntry]) -> None:
    """Backwards-compatible incremental upsert wrapper."""
    _upsert_entries_stats(conn, entries)


DOMAIN_SYNONYMS: dict[str, tuple[str, ...]] = {
    "budget": ("expenditure", "allocation", "grant", "outlay"),
    "spending": ("expenditure", "budget", "allocation", "outlay"),
    "expenditure": ("budget", "spending", "allocation", "outlay"),
    "mandi": ("agriculture", "apmc", "commodity", "wholesale"),
    "farm": ("agriculture", "crop", "farmer", "mandi"),
    "crop": ("agriculture", "production", "yield", "harvest"),
    "pollution": ("aqi", "air", "pm25", "pm10", "cpcb"),
    "air": ("aqi", "pollution", "pm25", "pm10", "cpcb"),
    "aqi": ("air", "pollution", "pm25", "pm10", "cpcb"),
    "accident": ("road", "fatality", "collision", "crash"),
    "crash": ("accident", "road", "fatality", "collision"),
    "education": ("school", "literacy", "enrollment", "student"),
    "school": ("education", "literacy", "student", "teacher"),
    "health": ("hospital", "phc", "chc", "medical", "healthcare"),
    "hospital": ("health", "medical", "clinic", "bed"),
    "power": ("electricity", "energy", "generation", "grid"),
    "electricity": ("power", "energy", "generation", "consumption"),
    "rain": ("rainfall", "monsoon", "precipitation", "weather"),
    "rainfall": ("rain", "monsoon", "precipitation", "weather"),
    "gdp": ("economy", "gsdp", "income", "economic"),
    "population": ("census", "demographic", "sex", "density"),
    "railway": ("railways", "train", "station", "rail"),
}


_SURVEYS = {"nfhs": "national family health survey", "srs": "sample registration system",
            "imr": "infant mortality rate"}


def _tokens(query: str) -> list[str]:
    # Keep combining marks attached to their base letters in Indic scripts.
    text = "".join(c if c.isalnum() or unicodedata.category(c).startswith("M") else " "
                   for c in unicodedata.normalize("NFC", query).casefold())
    words = text.split()
    terms = []
    i = 0
    while i < len(words):
        word = words[i]
        for acronym, full in _SURVEYS.items():
            phrase = full.split()
            if words[i:i + len(phrase)] == phrase:
                word = acronym
                i += len(phrase) - 1
                break
        i += 1
        if word in _SURVEYS and i < len(words) and words[i].isdigit():
            word += " " + words[i]
            i += 1
        terms.append(word)
    return terms


def _variants(term: str) -> tuple[str, ...]:
    name, _, edition = term.partition(" ")
    if name not in _SURVEYS:
        return (term,)
    suffix = " " + edition if edition else ""
    return term, _SURVEYS[name] + suffix


def _expand_synonyms(tokens: list[str]) -> list[str]:
    """Return deduplicated domain synonym tokens not already in *tokens*."""
    base = {t.lower() for t in tokens}
    expanded: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        for syn in DOMAIN_SYNONYMS.get(tok.lower(), ()):
            if syn not in base and syn not in seen:
                seen.add(syn)
                expanded.append(syn)
    return expanded


def _sanitize_fts_query(query: str, *, mode: str = "and", prefix: bool = True) -> str:
    """Convert an arbitrary user query into safe quoted FTS5 terms.

    Supports ``mode="and"`` / ``mode="or"`` and optional prefix matching (``*``).
    """
    tokens = _tokens(query)
    if not tokens:
        return ""
    terms = []
    for token in tokens:
        suffix = "*" if prefix and len(token) >= 2 and " " not in token else ""
        choices = [f'"{variant}"{suffix}' for variant in _variants(token)]
        terms.append("(" + " OR ".join(choices) + ")" if len(choices) > 1 else choices[0])
    if mode == "or":
        return " OR ".join(terms)
    return " AND ".join(terms)


_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_JUNK_TITLE_RE = re.compile(
    r"""^(?:
        test(?:\s*(?:data(?:set)?|file|api|resource|uk|india|\d+|[a-z]))?
        | my\s+test(?:\s+\w+)*
        | transpose\s+test(?:\s+\d+)?
        | name\s+test(?:\s+\w+)*
        | sample(?:[-_\s]+data(?:set)?(?:[-_\s]+\S+)*|\s*data\d*|\s*\d+)
        | dummy(?:\s+\S+)*
        | placeholder(?:\s+\S+)*
        | demo(?:\s+data(?:set)?|\s*\d+)?
        | asdf\w*
        | qwerty\w*
        | foo(?:\s*bar)?
        | untitled(?:\s+\d+)?
        | temp(?:orary)?(?:\s+data(?:set)?|\s*\d+)?
    )$""",
    re.IGNORECASE | re.VERBOSE,
)
_JUNK_UNATTRIBUTED_RE = re.compile(
    r"\b(?:sample[-_\s]+data\d*|dummy[-_\s]+data|test[-_\s]+data(?:set)?|latlong\s+new\s+sample|"
    r"transpose\s+test|save\s+test|thumbnail\s+test|latitude\s+test|test\s+pay|test\s+stack|"
    r"test\s+inst|test\s+on\s+\d|my\s+data\s+ordering\s+test|data\s+test)\b",
    re.IGNORECASE,
)
_LEGIT_SAMPLE_OR_TEST_RE = re.compile(
    r"\b(?:sample\s+(?:survey|registration)|assessment\s+test|eligibility\s+test|"
    r"blood\s+test|lab(?:oratory)?\s+test|soil\s+test)\b",
    re.IGNORECASE,
)


def is_uuid_resource_id(resource_id: str) -> bool:
    """Return True if *resource_id* is a canonical data.gov.in UUID."""
    return bool(_UUID_RE.fullmatch((resource_id or "").strip()))


def is_junk_entry(entry: CatalogEntry) -> bool:
    """Return True for obvious test/sample/dummy/placeholder catalog entries."""
    title = (entry.title or "").strip()
    if not title:
        return True
    if _LEGIT_SAMPLE_OR_TEST_RE.search(title):
        return False
    return bool(re.fullmatch(
        r"test(?:\s*\d+)?|my test data|save test|dummy|placeholder|asdf\w*|qwerty\w*|"
        r"untitled(?:\s*\d+)?|sample[-_ ]*data(?:set)?\d*|"
        r"sample data for (?:stacked chart|bar chart)(?: \d+)?", title, re.I
    ))


def _rank_adjustment(entry: CatalogEntry) -> float:
    """Return a BM25 adjustment (lower is better) favoring official UUID datasets."""
    has_meta = bool((entry.ministry or "").strip() or (entry.sector or "").strip())
    is_uuid = is_uuid_resource_id(entry.resource_id)
    adj = 0.0
    if is_uuid and has_meta:
        adj -= 6.0
    elif not is_uuid and not has_meta:
        adj += 25.0
    if (_JUNK_UNATTRIBUTED_RE.search(entry.title) or _JUNK_TITLE_RE.match(entry.title)) and not _LEGIT_SAMPLE_OR_TEST_RE.search(entry.title):
        adj += 12.0
    if entry.source == "seed":
        adj -= 3.0
    if entry.total_records == 0:
        adj += 30.0
    return adj


def _rows_to_entries(rows: list[tuple[Any, ...]]) -> list[CatalogEntry]:
    return [
        CatalogEntry(
            resource_id=r[0],
            title=r[1],
            description=r[2],
            ministry=r[3],
            sector=r[4],
            source=r[8] if len(r) > 8 and r[8] else "cache",
            updated_at=r[5] or "",
            field_names=r[6] or "",
            total_records=r[7],
        )
        for r in rows
    ]


def _literal_like(value: str) -> str:
    """Bind a literal substring for SQLite LIKE with a backslash escape."""
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _search_cache(
    conn: sqlite3.Connection,
    query: str,
    limit: int,
    *,
    sector: str | None = None,
    ministry: str | None = None,
) -> list[CatalogEntry]:
    tokens = _tokens(query)
    if not tokens:
        return []

    fetch_limit = min(max(limit * 4, 40), 200)
    params = {
        "sector": _literal_like(sector.strip().lower()) if sector and sector.strip() else None,
        "ministry": _literal_like(ministry.strip().lower()) if ministry and ministry.strip() else None,
        "limit": fetch_limit,
    }
    # BM25 weights: resource_id, title, description, ministry, sector.
    fts_sql = (
        "SELECT c.resource_id, c.title, c.description, c.ministry, c.sector, "
        "c.updated_at, c.field_names, c.total_records, c.source, "
        "bm25(catalog_fts, 0.0, 10.0, 2.0, 1.5, 3.0) AS score "
        "FROM catalog_fts "
        "JOIN catalog c ON c.rowid = catalog_fts.rowid "
        "WHERE catalog_fts MATCH :query "
        "AND (:sector IS NULL OR LOWER(c.sector) LIKE :sector ESCAPE '\\') "
        "AND (:ministry IS NULL OR LOWER(c.ministry) LIKE :ministry ESCAPE '\\') "
        "ORDER BY score ASC "
        "LIMIT :limit"
    )
    ranked_pass1: list[tuple[float, CatalogEntry]] = []
    ranked_pass2: list[tuple[float, CatalogEntry]] = []
    seen_ids: set[str] = set()

    def _collect(rows: list[tuple[Any, ...]], target: list[tuple[float, CatalogEntry]]) -> None:
        for row in rows:
            entry = _rows_to_entries([row[:9]])[0]
            if entry.resource_id in seen_ids or is_junk_entry(entry):
                continue
            seen_ids.add(entry.resource_id)
            raw_score = float(row[9]) if len(row) > 9 and row[9] is not None else 0.0
            target.append((raw_score + _rank_adjustment(entry), entry))

    try:
        # Pass 1: exact/prefix AND, then OR fallback on original tokens
        and_query = _sanitize_fts_query(query, mode="and", prefix=True)
        rows = conn.execute(fts_sql, {**params, "query": and_query}).fetchall()
        _collect(rows, ranked_pass1)
        if not ranked_pass1 and len(tokens) > 1:
            or_query = _sanitize_fts_query(query, mode="or", prefix=True)
            rows = conn.execute(fts_sql, {**params, "query": or_query}).fetchall()
            _collect(rows, ranked_pass1)

        # Pass 2: synonym expansion only when Pass 1 returned fewer than limit
        if len(ranked_pass1) < limit:
            synonyms = _expand_synonyms(tokens)
            if synonyms:
                syn_query = " OR ".join(f'"{s}"*' for s in synonyms)
                syn_rows = conn.execute(fts_sql, {**params, "query": syn_query}).fetchall()
                _collect(syn_rows, ranked_pass2)
    except sqlite3.OperationalError:
        like_term = _literal_like(query.strip())
        rows = conn.execute(
            "SELECT c.resource_id, c.title, c.description, c.ministry, c.sector, "
            "c.updated_at, c.field_names, c.total_records, c.source "
            "FROM catalog c WHERE (c.title LIKE :query ESCAPE '\\' "
            "OR c.description LIKE :query ESCAPE '\\' OR c.sector LIKE :query ESCAPE '\\') "
            "AND (:sector IS NULL OR LOWER(c.sector) LIKE :sector ESCAPE '\\') "
            "AND (:ministry IS NULL OR LOWER(c.ministry) LIKE :ministry ESCAPE '\\') "
            "LIMIT :limit",
            {**params, "query": like_term},
        ).fetchall()
        for entry in _rows_to_entries(rows):
            if not is_junk_entry(entry):
                ranked_pass1.append((_rank_adjustment(entry), entry))

    ranked_pass1.sort(key=lambda item: item[0])
    ranked_pass2.sort(key=lambda item: item[0])
    matched = [entry for _, entry in ranked_pass1] + [entry for _, entry in ranked_pass2]
    return matched[:limit]


def get_sector_counts(db_path: Path | None = None) -> dict[str, Any]:
    """Return normalized, tokenized sector counts from the catalog SQLite DB."""
    with _DB_LOCK:
        conn = _connect(db_path)
        try:
            _init_cache(conn)
            _ensure_seed(conn)
            rows = conn.execute("SELECT sector FROM catalog").fetchall()
        finally:
            conn.close()

    total_datasets = len(rows)
    unlabeled_count = 0
    all_tag_count = 0
    counts: dict[str, int] = {}
    display_names: dict[str, str] = {}

    for (raw_sector,) in rows:
        raw = str(raw_sector or "").strip()
        if not raw:
            unlabeled_count += 1
            continue
        tokens = [t.strip() for t in raw.split(",") if t.strip()]
        seen_in_row: set[str] = set()
        for tok in tokens:
            key = tok.lower()
            if key == "all":
                all_tag_count += 1
                continue
            if key in seen_in_row:
                continue
            seen_in_row.add(key)
            counts[key] = counts.get(key, 0) + 1
            display_names.setdefault(key, tok if any(ch.isupper() for ch in tok) else tok.title())

    sectors = sorted(
        ({"sector": display_names[k], "count": v} for k, v in counts.items()),
        key=lambda item: (-item["count"], item["sector"].lower()),
    )
    return {
        "total_datasets": total_datasets,
        "distinct_sectors": len(sectors),
        "unlabeled_count": unlabeled_count,
        "all_tag_count": all_tag_count,
        "sectors": sectors,
    }


def _load_bundled_snapshot(conn: sqlite3.Connection, snapshot_path: Path) -> int:
    """Import entries from a bundled SQLite snapshot if available."""
    if not snapshot_path.is_file():
        return 0
    src_conn = sqlite3.connect(
        f"{snapshot_path.resolve().as_uri()}?mode=ro", uri=True, timeout=_SQLITE_TIMEOUT_SECONDS
    )
    try:
        cols = {row[1] for row in src_conn.execute("PRAGMA table_info(catalog)").fetchall()}
        if not {"resource_id", "title"}.issubset(cols):
            return 0
        select_updated = "updated_at" if "updated_at" in cols else "''"
        select_fields = "field_names" if "field_names" in cols else "''"
        select_total = "total_records" if "total_records" in cols else "NULL"
        rows = src_conn.execute(
            f"SELECT resource_id, title, description, ministry, sector, source, "  # nosec B608
            f"{select_updated}, {select_fields}, {select_total} FROM catalog"
        ).fetchall()
        entries = [
            CatalogEntry(
                resource_id=str(r[0]),
                title=str(r[1]),
                description=str(r[2] or ""),
                ministry=str(r[3] or ""),
                sector=str(r[4] or ""),
                source=str(r[5] or "snapshot"),
                updated_at=str(r[6] or ""),
                field_names=str(r[7] or ""),
                total_records=r[8],
            )
            for r in rows
        ]
        if entries:
            inserted, _ = _upsert_entries_stats(conn, entries)
            return inserted
        return 0
    except sqlite3.Error:
        logger.debug("Could not load bundled snapshot from %s", snapshot_path, exc_info=True)
        return 0
    finally:
        src_conn.close()


def _ensure_seed(conn: sqlite3.Connection) -> None:
    """Seed from bundled snapshot (if present) and curated SEED_INDEX when empty."""
    count = conn.execute("SELECT COUNT(*) FROM catalog").fetchone()[0]
    if count == 0:
        if BUNDLED_SNAPSHOT_PATH.is_file():
            try:
                _load_bundled_snapshot(conn, BUNDLED_SNAPSHOT_PATH)
            except Exception:
                logger.debug("Bundled snapshot import skipped.", exc_info=True)
        if conn.execute("SELECT COUNT(*) FROM catalog").fetchone()[0] == 0:
            _upsert_entries_stats(conn, SEED_INDEX)


def _cache_entries(entries: list[CatalogEntry], db_path: Path | None = None) -> None:
    """Thread-safe write helper for caching API entries."""
    if not entries:
        return
    with _DB_LOCK:
        conn = _connect(db_path)
        try:
            _init_cache(conn)
            _upsert_entries_stats(conn, entries)
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def search_local(
    query: str,
    limit: int = 10,
    *,
    sector: str | None = None,
    ministry: str | None = None,
    db_path: Path | None = None,
) -> list[CatalogEntry]:
    """Search the local seed/cached catalog by keyword with BM25 ranking."""
    with _DB_LOCK:
        conn = _connect(db_path)
        try:
            _init_cache(conn)
            _ensure_seed(conn)
            return _search_cache(conn, query, limit, sector=sector, ministry=ministry)
        finally:
            conn.close()


async def search_remote(
    query: str,
    limit: int = 10,
    *,
    fallback_local: bool = True,
) -> list[CatalogEntry]:
    """Search the live data.gov.in catalog API and cache results locally."""
    try:
        data = await search_catalog_api(query, limit=limit)
    except Exception as exc:
        logger.warning("Remote catalog search failed (%s).", exc)
        if not fallback_local:
            raise
        return await asyncio.to_thread(search_local, query, limit)

    entries: list[CatalogEntry] = []
    records = data.get("records", data.get("results", data.get("data")))
    if not isinstance(records, list):
        raise UpstreamError("malformed_response", "Catalog response has no record array")
    for rec in records:
        entry = entry_from_api_record(rec, source="api")
        if entry is not None and not is_junk_entry(entry):
            entries.append(entry)

    if entries:
        try:
            await asyncio.to_thread(_cache_entries, entries)
        except Exception:
            logger.debug("Cache write failed; non-critical.", exc_info=True)

    if entries:
        return entries[:limit]
    return await asyncio.to_thread(search_local, query, limit) if fallback_local else []


async def search(
    query: str,
    limit: int = 10,
    *,
    sector: str | None = None,
    ministry: str | None = None,
) -> list[dict[str, Any]]:
    """Combined search: query local SQLite FTS5 once (off the event loop),
    then optionally query the remote API with a 5s timeout without re-scanning
    the local index on failure."""
    pool_size = min(100, max(20, limit * 4))
    local_results = await asyncio.to_thread(
        search_local, query, pool_size, sector=sector, ministry=ministry
    )
    degraded = None
    remote_results: list[CatalogEntry] = []
    try:
        remote_results = await asyncio.wait_for(
            search_remote(query, limit=pool_size, fallback_local=False),
            timeout=5.0,
        )
    except Exception as exc:
        if isinstance(exc, TimeoutError):
            degraded = "timeout"
        elif isinstance(exc, MissingApiKeyError):
            degraded = "api_key_required"
        elif isinstance(exc, UpstreamError):
            degraded = exc.reason
        else:
            degraded = "upstream_error"

    sector_l = sector.strip().lower() if sector and sector.strip() else ""
    ministry_l = ministry.strip().lower() if ministry and ministry.strip() else ""
    if sector_l or ministry_l:
        remote_results = [
            e
            for e in remote_results
            if (not sector_l or sector_l in e.sector.lower())
            and (not ministry_l or ministry_l in e.ministry.lower())
        ]

    terms = _tokens(query)

    def priority(entry: CatalogEntry) -> tuple[float, ...]:
        title = _tokens(entry.title)
        metadata = _tokens(f"{entry.description} {entry.sector} {entry.ministry}")
        def matches(term: str, words: list[str]) -> bool:
            return any(w == term or (" " not in term and w.startswith(term)) for w in words)
        title_hits = sum(matches(term, title) for term in terms)
        hits = sum(matches(term, title + metadata) for term in terms)
        return (entry.total_records == 0, -hits, _rank_adjustment(entry) - 4 * title_hits,
                -(entry.total_records is not None and entry.total_records > 0))

    merged: dict[str, CatalogEntry] = {}
    for entry in local_results + remote_results:
        previous = merged.get(entry.resource_id)
        if previous is not None:
            entry = CatalogEntry(**{
                key: value if value is not None and value != "" else getattr(previous, key)
                for key, value in asdict(entry).items()
            })
        merged[entry.resource_id] = entry
    if degraded and not merged:
        raise UpstreamError(degraded, f"Catalog discovery incomplete: {degraded}; no local matches.")
    results = [e.to_dict() for e in sorted(merged.values(), key=priority)[:limit]]
    if degraded:
        for result in results:
            result["discovery_status"] = {"scope": "local_only", "reason": degraded}
    return results


def catalog_readiness() -> dict[str, Any]:
    try:
        with _DB_LOCK:
            conn = _connect()
            try:
                _init_cache(conn)
                _ensure_seed(conn)
                count = conn.execute("SELECT COUNT(*) FROM catalog").fetchone()[0]
                first = conn.execute("SELECT title FROM catalog LIMIT 1").fetchone()
                query = _sanitize_fts_query(first[0]) if first else ""
                lookup = bool(query and conn.execute(
                    "SELECT rowid FROM catalog_fts WHERE catalog_fts MATCH ? LIMIT 1", (query,)
                ).fetchone())
                seeds = conn.execute("SELECT COUNT(*) FROM catalog WHERE source = 'seed'").fetchone()[0]
                state = "degraded" if not lookup else "seed_only" if count == seeds else "ready"
                return {"status": state, "row_count": count, "indexed_lookup_ok": lookup}
            finally:
                conn.close()
    except (sqlite3.Error, OSError):
        return {"status": "degraded", "row_count": None, "indexed_lookup_ok": False}

