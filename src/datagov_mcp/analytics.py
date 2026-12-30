"""
In-memory DuckDB analytics engine for deterministic aggregations.

Loads a list of records into a transient DuckDB table, runs exact
``SUM``, ``AVG``, ``MIN``, ``MAX``, or ``COUNT`` queries grouped by
one or more columns, and returns structured results.  Also supports
geographic joins across two datasets using normalized state/district
columns.
"""

from __future__ import annotations

from collections import Counter
import csv
import tempfile
import json
import logging
import math
import os
import re
from datetime import date
from pathlib import Path
from typing import Any, Literal, TextIO

import duckdb

from datagov_mcp._paths import reject_links
from datagov_mcp.client import MAX_OUTPUT_BYTES, SIZE_HINT, UpstreamError, _is_remote_http_mode
from datagov_mcp.normalizer import (
    parse_numeric, iso_timestamp_date, normalize_geo_in_records, normalize_records_keys, to_snake_case,
)

logger = logging.getLogger(__name__)

ALLOWED_OPS = {"sum", "avg", "min", "max", "count"}
OperationType = Literal["sum", "avg", "min", "max", "count"]
DUCKDB_MEMORY_LIMIT = "256MB"
DUCKDB_THREADS = 2
REMOTE_DUCKDB_MEMORY_LIMIT = "128MB"
REMOTE_DUCKDB_THREADS = 1
MAX_JOIN_OUTPUT_ROWS = 5000
MAX_DIAGNOSTIC_KEYS = 50


def _connect_duckdb() -> duckdb.DuckDBPyConnection:
    """Open an in-memory DuckDB connection bounded for 512 MB containers."""
    remote = _is_remote_http_mode()
    return duckdb.connect(":memory:", config={
        "memory_limit": REMOTE_DUCKDB_MEMORY_LIMIT if remote else DUCKDB_MEMORY_LIMIT,
        "threads": REMOTE_DUCKDB_THREADS if remote else DUCKDB_THREADS,
    })


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------



def _coerce_numeric(records: list[dict[str, Any]], column: str) -> list[dict[str, Any]]:
    """Return new record dicts with *column* coerced to finite float or None.

    Does not mutate caller-supplied dicts. Strips commas, currency symbols,
    and trailing ``%`` signs, and converts common NA markers to ``None``.
    """
    return [{**rec, column: parse_numeric(rec.get(column))} for rec in records]


_IDENTIFIER_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


def _safe_identifier(name: str, *, strict: bool = True) -> str:
    """Validate and quote an identifier for use in DuckDB SQL."""
    if strict and not _IDENTIFIER_RE.match(name):
        raise ValueError(
            f"Invalid SQL identifier {name!r}: must match ^[a-zA-Z_][a-zA-Z0-9_]*$"
        )
    return '"' + name.replace('"', '""') + '"'


def _infer_duckdb_type(values: list[Any]) -> str:
    """Infer a DuckDB column type from sample Python values."""
    non_null = [v for v in values if v is not None]
    if not non_null:
        return "VARCHAR"
    if all(isinstance(v, bool) for v in non_null):
        return "BOOLEAN"
    if all(isinstance(v, int) and not isinstance(v, bool) for v in non_null):
        return "BIGINT"
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in non_null):
        return "DOUBLE"
    return "VARCHAR"


def _load_table(
    con: duckdb.DuckDBPyConnection,
    table_name: str,
    records: list[dict[str, Any]],
    *,
    numeric_column: str | None = None,
) -> list[str]:
    """Create a DuckDB table from *records* and return its column names."""
    cols: list[str] = list(dict.fromkeys(k for r in records for k in r.keys()))
    col_types: dict[str, str] = {}
    for col in cols:
        col_types[col] = "DOUBLE" if col == numeric_column else _infer_duckdb_type([r.get(col) for r in records])

    col_defs = ", ".join(f"{_safe_identifier(c)} {col_types[c]}" for c in cols)
    safe_table = _safe_identifier(table_name)
    con.execute(f"CREATE TABLE {safe_table} ({col_defs})")

    placeholders = ", ".join("?" for _ in cols)
    rows: list[tuple[Any, ...]] = []
    for rec in records:
        row_vals = []
        for col in cols:
            val = rec.get(col)
            if val is not None and col_types[col] == "VARCHAR" and not isinstance(val, str):
                val = str(val)
            row_vals.append(val)
        rows.append(tuple(row_vals))

    con.executemany(f"INSERT INTO {safe_table} VALUES ({placeholders})", rows)  # nosec B608
    return cols


def _fetch_dicts(cur: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    """Fetch all rows from the executed DuckDB cursor as JSON-safe dicts."""
    if not cur.description:
        return []
    cols = [desc[0] for desc in cur.description]
    rows: list[dict[str, Any]] = []
    budget = MAX_OUTPUT_BYTES
    for row in iter(cur.fetchone, None):
        clean_row = {
            c: (None if isinstance(v, float) and not math.isfinite(v) else v)
            for c, v in zip(cols, row)
        }
        budget -= len(json.dumps(clean_row, ensure_ascii=False).encode("utf-8")) + 2
        if budget < 0:
            raise UpstreamError("size_limit", SIZE_HINT)
        rows.append(clean_row)
    return rows


# ---------------------------------------------------------------------------
# Core analytics
# ---------------------------------------------------------------------------


def aggregate(
    records: list[dict[str, Any]],
    group_by: str | list[str],
    metric_column: str | None = None,
    operation: OperationType = "sum",
    *,
    top_n: int | None = None,
    order: Literal["asc", "desc"] = "desc",
) -> list[dict[str, Any]]:
    """Load *records* into DuckDB and compute an aggregation.

    Normalizes column keys and Indian State/District names before grouping so
    variants like ``"Orissa"`` / ``"Odisha"`` or ``"Bangalore"`` / ``"Bengaluru"``
    merge into the same group.
    """
    op = operation.lower().strip()
    if op not in ALLOWED_OPS:
        raise ValueError(f"Unsupported operation '{operation}'. Use one of: {ALLOWED_OPS}")

    order_sql = order.lower().strip()
    if order_sql not in {"asc", "desc"}:
        raise ValueError(f"Unsupported order '{order}'. Use 'asc' or 'desc'.")

    if isinstance(group_by, str):
        group_cols = [c.strip() for c in group_by.split(",") if c.strip()]
    else:
        group_cols = [c.strip() for c in group_by if c and c.strip()]

    if not group_cols:
        raise ValueError("group_by must contain at least one column name.")

    if not records:
        return []

    # Normalize keys consistently across all rows, then canonicalize geography
    records, _, _ = normalize_records_keys(records)
    records = normalize_geo_in_records(records)

    metric_col = metric_column.strip() if metric_column else None

    # Validate columns exist across all rows (not just row 0)
    sample_keys = {k for r in records for k in r.keys()}
    for col in group_cols:
        if col not in sample_keys:
            raise ValueError(
                f"group_by column '{col}' not found. Available: {sorted(sample_keys)}"
            )
    if op != "count":
        if not metric_col:
            raise ValueError(f"metric_column is required for operation '{op}'.")
        if metric_col not in sample_keys:
            raise ValueError(
                f"metric_column '{metric_col}' not found. Available: {sorted(sample_keys)}"
            )
        records = _coerce_numeric(records, metric_col)

    limit_clause = ""
    sql_params: list[Any] = []
    if top_n is not None:
        limit_val = int(top_n)
        if limit_val < 1:
            raise ValueError("top_n must be >= 1.")
        limit_clause = " LIMIT ?"
        sql_params.append(limit_val)

    # Build DuckDB query with container-safe memory/thread limits
    con = _connect_duckdb()
    try:
        _load_table(con, "data", records, numeric_column=metric_col if op != "count" else None)

        group_cols_sql = ", ".join(_safe_identifier(c) for c in group_cols)
        if op == "count":
            agg_expr = "COUNT(*)"
        else:
            agg_expr = f"{op.upper()}({_safe_identifier(metric_col or '')})"

        sql = (
            f"SELECT {group_cols_sql}, {agg_expr} AS result "  # nosec B608
            f"FROM data "
            f"GROUP BY {group_cols_sql} "
            f"ORDER BY result {order_sql.upper()} NULLS LAST"
            f"{limit_clause}"
        )
        logger.debug("DuckDB SQL: %s", sql)
        cur = con.execute(sql, sql_params) if sql_params else con.execute(sql)
        return _fetch_dicts(cur)
    finally:
        con.close()


def geographic_join_with_diagnostics(
    records_a: list[dict[str, Any]],
    records_b: list[dict[str, Any]],
    geo_level: str = "state",
    *,
    max_output_rows: int = MAX_JOIN_OUTPUT_ROWS,
) -> dict[str, Any]:
    """Join two datasets on normalized geography with Cartesian row caps and
    unmatched-key diagnostics."""
    if not records_a or not records_b:
        return {
            "joined_records": [],
            "truncated": False,
            "max_output_rows": max_output_rows,
            "matched_keys": [],
            "unmatched_a": [],
            "unmatched_b": [],
            "unmatched_a_count": 0,
            "unmatched_b_count": 0,
        }

    records_a, _, _ = normalize_records_keys(records_a)
    records_b, _, _ = normalize_records_keys(records_b)
    geo_level = geo_level.lower().strip()
    if geo_level not in {"state", "district"}:
        raise ValueError("geo_level must be state or district")
    levels = ["state", "district"] if geo_level == "district" else ["state"]

    def prepare(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
        columns = []
        for level in levels:
            column = _detect_geo_col(rows, level)
            if not column:
                raise ValueError(f"Could not detect a '{level}' column in one or both datasets.")
            columns.append(column)
        normalize_geo_in_records(rows, state_col=columns[0],
                                 district_col=columns[1] if len(columns) == 2 else None)
        valid = [row for row in rows if all(row.get(c) and str(row[c]).strip() for c in columns)]
        return valid, columns

    def keys(rows: list[dict[str, Any]], columns: list[str]) -> set[str | tuple[str, str]]:
        if len(columns) == 1:
            return {str(row[columns[0]]) for row in rows}
        return {(str(row[columns[0]]), str(row[columns[1]])) for row in rows}

    records_a, columns_a = prepare(records_a)
    records_b, columns_b = prepare(records_b)
    keys_a = keys(records_a, columns_a)
    keys_b = keys(records_b, columns_b)
    matched_all = sorted(keys_a & keys_b)
    unmatched_a_all = sorted(keys_a - keys_b)
    unmatched_b_all = sorted(keys_b - keys_a)

    if not matched_all:
        return {
            "joined_records": [], "truncated": False, "max_output_rows": max_output_rows,
            "matched_keys": [], "unmatched_a": unmatched_a_all[:MAX_DIAGNOSTIC_KEYS],
            "unmatched_b": unmatched_b_all[:MAX_DIAGNOSTIC_KEYS],
            "unmatched_a_count": len(unmatched_a_all), "unmatched_b_count": len(unmatched_b_all),
        }

    counts_a = Counter(tuple(row[c] for c in columns_a) for row in records_a)
    counts_b = Counter(tuple(row[c] for c in columns_b) for row in records_b)
    repeated = sorted(k for k in counts_a if counts_a[k] > 1 and counts_b[k] > 1)
    cap = max(1, int(max_output_rows))
    con = _connect_duckdb()
    try:
        cols_a = _load_table(con, "a", records_a)
        cols_b = _load_table(con, "b", records_b)

        overlap = set(cols_a) & set(cols_b)
        select_parts = [
            f"a.{_safe_identifier(c)} AS {_safe_identifier(c + '_a' if c in overlap else c)}"
            for c in cols_a
        ] + [
            f"b.{_safe_identifier(c)} AS {_safe_identifier(c + '_b' if c in overlap else c)}"
            for c in cols_b
        ]
        select_sql = ", ".join(select_parts)

        condition = " AND ".join(
            f"a.{_safe_identifier(left)} = b.{_safe_identifier(right)}"
            for left, right in zip(columns_a, columns_b, strict=True)
        )

        sql = (
            f"SELECT {select_sql} FROM a "  # nosec B608
            f"INNER JOIN b ON {condition} "
            f"LIMIT ?"
        )
        logger.debug("DuckDB join SQL: %s", sql)
        cur = con.execute(sql, [cap + 1])
        rows = _fetch_dicts(cur)
        truncated = len(rows) > cap
        if truncated:
            rows = rows[:cap]
        return {
            "many_to_many_keys": repeated[:MAX_DIAGNOSTIC_KEYS],
            "joined_records": rows,
            "truncated": truncated,
            "max_output_rows": cap,
            "matched_keys": matched_all[:MAX_DIAGNOSTIC_KEYS],
            "unmatched_a": unmatched_a_all[:MAX_DIAGNOSTIC_KEYS],
            "unmatched_b": unmatched_b_all[:MAX_DIAGNOSTIC_KEYS],
            "unmatched_a_count": len(unmatched_a_all),
            "unmatched_b_count": len(unmatched_b_all),
        }
    finally:
        con.close()


def geographic_join(
    records_a: list[dict[str, Any]],
    records_b: list[dict[str, Any]],
    geo_level: str = "state",
    *,
    max_output_rows: int = MAX_JOIN_OUTPUT_ROWS,
) -> list[dict[str, Any]]:
    """Join two datasets on normalized geographic columns and return rows."""
    return geographic_join_with_diagnostics(
        records_a, records_b, geo_level=geo_level, max_output_rows=max_output_rows
    )["joined_records"]


def _detect_geo_col(records: list[dict[str, Any]], level: str) -> str | None:
    """Find the best column name matching *level* ('state' or 'district')."""
    keys = list(dict.fromkeys(k for r in records for k in r.keys())) if records else []

    # Exact matches first
    for k in keys:
        if k == level:
            return k
    # Name hints
    hints = {
        "state": ["state", "state_name", "state_ut", "state_or_ut", "statename"],
        "district": ["district", "district_name", "districtname"],
    }
    candidates = [k for k in keys if k in hints.get(level, []) or (
        k.startswith(level + "_") and "name" in k and not k.endswith("_original"))]
    if len(candidates) > 1:
        raise ValueError(f"Ambiguous {level} columns: {candidates}")
    return candidates[0] if candidates else None


ALLOWED_EXPORT_FORMATS = {"csv", "json", "parquet"}
_SENSITIVE_PATH_PREFIXES = (
    "/etc",
    "/usr",
    "/bin",
    "/sbin",
    "/var",
    "/sys",
    "/proc",
    "c:\\windows",
    "c:\\program files",
    "c:\\program files (x86)",
    "c:\\programdata",
)


def _validate_export_path(output_path: str, fmt_clean: str) -> Path:
    """Validate *output_path* against traversal, sensitive dirs, and extension."""
    if not output_path or not output_path.strip():
        raise ValueError("output_path must be a non-empty file path.")

    root_dir = os.getenv("DATA_GOV_EXPORT_DIR") or str(Path.cwd() / "exports")
    if any(p.replace("\\", "/").startswith("//") for p in (output_path, root_dir)):
        raise ValueError("UNC paths are not allowed for exports.")
    raw_path = Path(output_path)
    if raw_path.anchor and not raw_path.is_absolute():
        raise ValueError("Drive-relative or rooted paths without a drive are not allowed.")
    if ".." in raw_path.parts:
        raise ValueError(
            f"Directory traversal ('..') is not allowed in output_path: {output_path!r}"
        )

    expected_ext = f".{fmt_clean}"
    if raw_path.suffix.lower() != expected_ext:
        raise ValueError(
            f"output_path extension {raw_path.suffix!r} does not match format "
            f"{fmt_clean!r} (expected {expected_ext!r})."
        )

    root = Path(root_dir).absolute()
    destination = root / raw_path
    reject_links(destination)
    resolved = destination.resolve()
    resolved_lower = str(resolved).lower()
    for prefix in _SENSITIVE_PATH_PREFIXES:
        if resolved_lower == prefix or resolved_lower.startswith(prefix + "\\") or resolved_lower.startswith(prefix + "/"):
            raise ValueError(
                f"Refusing to write to sensitive system path: {resolved}"
            )

    allowed_root = root.resolve()
    if not resolved.is_relative_to(allowed_root) or resolved == allowed_root:
        raise ValueError("Destination is outside the allowed export directory.")
    if resolved.name.lower() in {".env", ".gitignore"} or any(p.lower() == ".git" for p in resolved.parts):
        raise ValueError(f"Refusing to overwrite protected file/directory: {resolved}")

    return resolved


def _write_csv(stream: TextIO, records: list[dict[str, Any]]) -> None:
    """Prefix spreadsheet formula-like text with an apostrophe. Keep numbers numeric."""
    fields = list(dict.fromkeys(k for row in records for k in row))
    if not fields:
        return
    writer = csv.DictWriter(stream, fieldnames=fields)
    writer.writeheader()
    prefixes = ("=", "+", "-", "@", "\t", "\r")
    for row in records:
        writer.writerow({
            k: "'" + v if isinstance(v, str) and v.startswith(prefixes) else v
            for k, v in row.items()
        })


def export_records(
    records: list[dict[str, Any]],
    output_path: str,
    fmt: str = "csv",
) -> dict[str, Any]:
    """Export *records* (normalized to snake_case) to CSV, JSON, or Parquet.

    Paths are confined to DATA_GOV_EXPORT_DIR (default: ./exports).
    CSV text starting with =, +, -, @, tab, or CR gets a leading apostrophe
    to prevent spreadsheet formula interpretation. JSON and Parquet retain raw text.
    """
    fmt_clean = fmt.lower().strip()
    if fmt_clean not in ALLOWED_EXPORT_FORMATS:
        raise ValueError(
            f"Unsupported export format '{fmt}'. Use one of: {sorted(ALLOWED_EXPORT_FORMATS)}"
        )

    path = _validate_export_path(output_path, fmt_clean)

    normalized, _, _ = normalize_records_keys(records)
    normalized = normalize_geo_in_records(normalized)

    path.parent.mkdir(parents=True, exist_ok=True)
    reject_links(path)

    if path.exists():
        raise FileExistsError(f"Export already exists: {path.name}")
    fd, temporary = tempfile.mkstemp(prefix=".export-", suffix=path.suffix, dir=path.parent)
    os.close(fd)
    pending = Path(temporary)
    try:
        if fmt_clean in {"csv", "json"}:
            with pending.open("w", encoding="utf-8", newline="") as stream:
                if fmt_clean == "csv":
                    _write_csv(stream, normalized)
                else:
                    json.dump(_json_safe(normalized), stream, ensure_ascii=False, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
        else:
            if not normalized:
                raise ValueError("Cannot export 0 records to Parquet format.")
            con = _connect_duckdb()
            try:
                _load_table(con, "export_data", normalized)
                escaped = str(pending).replace("'", "''")
                con.execute(f"COPY export_data TO '{escaped}' (FORMAT PARQUET)")
            finally:
                con.close()
        reject_links(path)
        # Publishing a hard link is atomic and fails if the destination exists.
        os.link(pending, path)
    finally:
        pending.unlink(missing_ok=True)

    return {
        "output_path": str(path.resolve()),
        "format": fmt_clean,
        "rows_exported": len(normalized),
        "file_size_bytes": path.stat().st_size,
    }


def _json_safe(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def render_records_inline(
    records: list[dict[str, Any]],
    fmt: str = "csv",
) -> dict[str, Any]:
    """Serialize normalized *records* as inline CSV or JSON (for remote HTTP mode)."""
    import io

    fmt_clean = fmt.lower().strip()
    if fmt_clean not in {"csv", "json"}:
        raise ValueError(
            "Remote HTTP mode only supports inline 'csv' or 'json' exports (not 'parquet')."
        )

    normalized, _, _ = normalize_records_keys(records)
    normalized = normalize_geo_in_records(normalized)

    class BoundedBuffer(io.StringIO):
        size = 0

        def write(self, value: str) -> int:
            self.size += len(value.encode("utf-8"))
            if self.size > MAX_OUTPUT_BYTES:
                raise UpstreamError("size_limit", SIZE_HINT)
            return super().write(value)

    with BoundedBuffer() as buf:
        if fmt_clean == "csv":
            _write_csv(buf, normalized)
        else:
            json.dump(_json_safe(normalized), buf, indent=2, ensure_ascii=False,
                      default=str, allow_nan=False)
        content = buf.getvalue()

    return {
        "mode": "inline",
        "format": fmt_clean,
        "rows_exported": len(normalized),
        "content_bytes": buf.size,
        "content": content,
    }


_FY_RE = re.compile(r"^(\d{4})\s*[-/]\s*(\d{2}|\d{4})$")
_YEAR_RE = re.compile(r"^(\d{4})$")
_YEAR_MONTH_RE = re.compile(r"^(\d{4})[-/](\d{1,2})$")
_ISO_DATE_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")
_DMY_DATE_RE = re.compile(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})$")


def _normalize_period(raw: Any, field_context: str = "") -> tuple[str, str, int | None]:
    """Normalize a period label into ``(key, kind, sort_int)``."""
    text = str(raw).strip() if raw is not None else ""
    if not text:
        return "", "empty", None

    fy_context = bool(re.search(r"\bfy\b|financial|fiscal", field_context.replace("_", " "), re.I))
    explicit_fy = text.lower().startswith("fy ")
    if explicit_fy or fy_context:
        match = _FY_RE.fullmatch(text[3:].strip() if explicit_fy else text)
        if match:
            start, end = int(match[1]), match[2]
            if end in (str(start + 1), f"{(start + 1) % 100:02d}"):
                return f"{start}-{end[-2:]}", "fy", start
    m = _YEAR_RE.match(text)
    if m:
        yr = int(m.group(1))
        if 1800 <= yr <= 2100:
            return f"{yr}", "year", yr

    m = _YEAR_MONTH_RE.match(text)
    if m:
        yr, mo = int(m.group(1)), int(m.group(2))
        if 1800 <= yr <= 2100 and 1 <= mo <= 12:
            return f"{yr:04d}-{mo:02d}", "month", yr * 12 + mo

    # A valid YYYY-MM takes precedence. Four-digit FY ends remove ambiguity.
    m = _FY_RE.match(text)
    if m:
        start, end = int(m.group(1)), m.group(2)
        if 1800 <= start <= 2100 and end in (str(start + 1), f"{(start + 1) % 100:02d}"):
            return f"{start}-{end[-2:]}", "fy", start

    day = iso_timestamp_date(text)
    if day:
        return day, "date", None

    iso = _ISO_DATE_RE.match(text)
    m = iso or _DMY_DATE_RE.match(text)
    if m:
        yr, mo, dy = map(int, m.groups() if iso else m.groups()[::-1])
        if 1800 <= yr <= 2100:
            try:
                return date(yr, mo, dy).isoformat(), "date", None
            except ValueError:
                pass  # Preserve invalid input as text, never as a calendar date.

    return text, "text", None


def _detect_missing_periods(
    period_kind: str,
    sort_values: list[int],
    *,
    max_span: int = 200,
) -> list[str]:
    """Return missing period labels for regular annual, FY, or monthly series."""
    if not sort_values or period_kind not in {"year", "fy", "month"}:
        return []
    uniq = sorted(set(sort_values))
    if len(uniq) < 2:
        return []
    span = uniq[-1] - uniq[0]
    if span <= 0 or span > max_span:
        return []

    present = set(uniq)
    missing: list[str] = []
    for idx in range(uniq[0] + 1, uniq[-1]):
        if idx in present:
            continue
        if period_kind == "year":
            missing.append(str(idx))
        elif period_kind == "fy":
            missing.append(f"{idx}-{(idx + 1) % 100:02d}")
        elif period_kind == "month":
            yr = (idx - 1) // 12
            mo = ((idx - 1) % 12) + 1
            missing.append(f"{yr:04d}-{mo:02d}")
    return missing


def compute_time_series_summary(
    records: list[dict[str, Any]],
    period_column: str,
    metric_column: str,
    agg: OperationType = "sum",
) -> dict[str, Any]:
    """Compute a DuckDB time-series summary with period-over-period delta,
    percent change (zero-division safe via ``NULLIF``), min/max/avg, and
    missing periods for regular annual/FY/monthly sequences."""
    op = agg.lower().strip()
    if op not in ALLOWED_OPS:
        raise ValueError(f"Unsupported aggregation '{agg}'. Use one of: {sorted(ALLOWED_OPS)}")

    if not records:
        return {
            "period_column": period_column,
            "metric_column": metric_column,
            "aggregation": op,
            "period_kind": "empty",
            "gap_detection_ran": False,
            "comparisons_enabled": False,
            "discarded_numeric_values": 0,
            "rows_processed": 0,
            "periods_count": 0,
            "summary": {"min": None, "max": None, "avg": None, "first_period": None, "last_period": None},
            "missing_periods": [],
            "series": [],
        }

    normalized, _, _ = normalize_records_keys(records)
    available = {k for r in normalized for k in r.keys()}

    p_col = period_column.strip()
    if p_col not in available:
        p_snake = to_snake_case(p_col)
        if p_snake in available:
            p_col = p_snake
        else:
            raise ValueError(f"period_column '{period_column}' not found. Available: {sorted(available)}")

    m_col = metric_column.strip()
    if m_col not in available and op != "count":
        m_snake = to_snake_case(m_col)
        if m_snake in available:
            m_col = m_snake
        else:
            raise ValueError(f"metric_column '{metric_column}' not found. Available: {sorted(available)}")

    coerced = _coerce_numeric(normalized, m_col) if op != "count" else [dict(r) for r in normalized]

    ts_rows: list[dict[str, Any]] = []
    kinds: set[str] = set()
    sort_ints: list[int] = []
    for rec in coerced:
        key, kind, sort_int = _normalize_period(rec.get(p_col), p_col)
        if not key:
            continue
        kinds.add(kind)
        if sort_int is not None:
            sort_ints.append(sort_int)
        ts_rows.append(
            {
                "period_key": key,
                "period_sort": sort_int,
                "metric_val": rec.get(m_col) if op != "count" else 1.0,
            }
        )

    detected_kind = next(iter(kinds)) if len(kinds) == 1 else "mixed"
    missing_periods = _detect_missing_periods(detected_kind, sort_ints)

    if not ts_rows:
        return {
            "period_column": p_col,
            "metric_column": m_col,
            "aggregation": op,
            "period_kind": "empty",
            "rows_processed": len(records),
            "periods_count": 0,
            "summary": {"min": None, "max": None, "avg": None, "first_period": None, "last_period": None},
            "missing_periods": [],
            "series": [],
        }

    agg_expr = "COUNT(*)" if op == "count" else f"{op.upper()}(metric_val)"
    con = _connect_duckdb()
    try:
        _load_table(con, "ts_data", ts_rows, numeric_column="metric_val")
        series_sql = (
            f"WITH per_period AS ("  # nosec B608
            f"  SELECT period_key, MIN(period_sort) AS period_sort, {agg_expr} AS value "
            f"  FROM ts_data GROUP BY period_key"
            f"), ordered AS ("
            f"  SELECT period_key, period_sort, value, "
            f"    LAG(value) OVER (ORDER BY period_sort ASC NULLS LAST, period_key ASC) AS prev_value "
            f"  FROM per_period"
            f") "
            f"SELECT period_key AS period, value, prev_value, "
            f"  value - prev_value AS delta, "
            f"  ROUND(((value - prev_value) / NULLIF(prev_value, 0)) * 100.0, 2) AS pct_change "
            f"FROM ordered "
            f"ORDER BY period_sort ASC NULLS LAST, period_key ASC"
        )
        series = _fetch_dicts(con.execute(series_sql))
        if detected_kind in {"mixed", "text"}:
            for row in series:
                row.update(prev_value=None, delta=None, pct_change=None)

        stats_sql = (
            f"WITH per_period AS ("  # nosec B608
            f"  SELECT period_key, {agg_expr} AS value FROM ts_data GROUP BY period_key"
            f") SELECT MIN(value) AS min_val, MAX(value) AS max_val, AVG(value) AS avg_val FROM per_period"
        )
        stats_row = _fetch_dicts(con.execute(stats_sql))[0]
    finally:
        con.close()

    return {
        "period_column": p_col,
        "metric_column": m_col,
        "aggregation": op,
        "period_kind": detected_kind,
        "discarded_numeric_values": sum(r.get(m_col) is None for r in coerced) if op != "count" else 0,
        "gap_detection_ran": detected_kind in {"year", "fy", "month"} and len(set(sort_ints)) >= 2 and max(sort_ints) - min(sort_ints) <= 200,
        "comparisons_enabled": detected_kind not in {"mixed", "text"},
        "rows_processed": len(records),
        "periods_count": len(series),
        "summary": {
            "min": stats_row["min_val"],
            "max": stats_row["max_val"],
            "avg": stats_row["avg_val"],
            "first_period": series[0]["period"] if series else None,
            "last_period": series[-1]["period"] if series else None,
        },
        "missing_periods": missing_periods,
        "series": series,
    }
