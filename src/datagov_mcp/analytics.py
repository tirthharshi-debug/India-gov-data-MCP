"""
In-memory DuckDB analytics engine for deterministic aggregations.

Loads a list of records into a transient DuckDB table, runs exact
``SUM``, ``AVG``, ``MIN``, ``MAX``, or ``COUNT`` queries grouped by
one or more columns, and returns structured results.  Also supports
geographic joins across two datasets using normalized state/district
columns.
"""

from __future__ import annotations

import csv
import json
import logging
import math
import re
from pathlib import Path
from typing import Any, Literal

import duckdb

from datagov_mcp.normalizer import normalize_geo_in_records, normalize_records_keys

logger = logging.getLogger(__name__)

ALLOWED_OPS = {"sum", "avg", "min", "max", "count"}
OperationType = Literal["sum", "avg", "min", "max", "count"]
DUCKDB_MEMORY_LIMIT = "256MB"
DUCKDB_THREADS = 2
MAX_JOIN_OUTPUT_ROWS = 5000
MAX_DIAGNOSTIC_KEYS = 50


def _connect_duckdb() -> duckdb.DuckDBPyConnection:
    """Open an in-memory DuckDB connection bounded for 512 MB containers."""
    con = duckdb.connect(":memory:")
    con.execute(f"SET memory_limit='{DUCKDB_MEMORY_LIMIT}'")
    con.execute(f"SET threads={DUCKDB_THREADS}")
    return con


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


_NA_MARKERS = {
    "",
    "na",
    "n/a",
    "n.a.",
    "nd",
    "n.d.",
    "nil",
    "null",
    "none",
    "-",
    "--",
    "\u2014",
    "not available",
    "nan",
    "inf",
    "-inf",
}
_CURRENCY_RE = re.compile(r"(?i)(?:rs\.?|inr|[\u20b9$\u20ac\u00a3])")


def _coerce_numeric(records: list[dict[str, Any]], column: str) -> list[dict[str, Any]]:
    """Return new record dicts with *column* coerced to finite float or None.

    Does not mutate caller-supplied dicts. Strips commas, currency symbols,
    and trailing ``%`` signs, and converts common NA markers to ``None``.
    """
    out: list[dict[str, Any]] = []
    for rec in records:
        copied = dict(rec)
        val = copied.get(column)
        if val is None or isinstance(val, bool):
            copied[column] = None
        elif isinstance(val, (int, float)):
            copied[column] = float(val) if math.isfinite(val) else None
        else:
            raw_str = str(val).strip()
            if raw_str.lower() in _NA_MARKERS:
                copied[column] = None
            else:
                cleaned = _CURRENCY_RE.sub("", raw_str)
                cleaned = cleaned.replace(",", "").replace(" ", "").rstrip("%").strip()
                if cleaned.lower() in _NA_MARKERS:
                    copied[column] = None
                else:
                    try:
                        parsed = float(cleaned)
                        copied[column] = parsed if math.isfinite(parsed) else None
                    except ValueError:
                        copied[column] = None
        out.append(copied)
    return out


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
) -> list[str]:
    """Create a DuckDB table from *records* and return its column names."""
    cols: list[str] = list(dict.fromkeys(k for r in records for k in r.keys()))
    col_types: dict[str, str] = {}
    for col in cols:
        col_types[col] = _infer_duckdb_type([r.get(col) for r in records])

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
    for row in cur.fetchall():
        clean_row = {
            c: (None if isinstance(v, float) and not math.isfinite(v) else v)
            for c, v in zip(cols, row)
        }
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
        _load_table(con, "data", records)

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
    records_a = normalize_geo_in_records(records_a)
    records_b = normalize_geo_in_records(records_b)

    geo_level = geo_level.lower().strip()
    join_col_a = _detect_geo_col(records_a, geo_level)
    join_col_b = _detect_geo_col(records_b, geo_level)

    if not join_col_a or not join_col_b:
        cols_a_all = sorted({k for r in records_a for k in r.keys()})
        cols_b_all = sorted({k for r in records_b for k in r.keys()})
        raise ValueError(
            f"Could not detect a '{geo_level}' column in one or both datasets. "
            f"Dataset A columns: {cols_a_all}; "
            f"Dataset B columns: {cols_b_all}"
        )

    keys_a = {str(r[join_col_a]) for r in records_a if r.get(join_col_a) not in (None, "")}
    keys_b = {str(r[join_col_b]) for r in records_b if r.get(join_col_b) not in (None, "")}
    matched_all = sorted(keys_a & keys_b)
    unmatched_a_all = sorted(keys_a - keys_b)
    unmatched_b_all = sorted(keys_b - keys_a)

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

        join_a = _safe_identifier(join_col_a)
        join_b = _safe_identifier(join_col_b)

        sql = (
            f"SELECT {select_sql} FROM a "  # nosec B608
            f"INNER JOIN b ON a.{join_a} = b.{join_b} "
            f"LIMIT ?"
        )
        logger.debug("DuckDB join SQL: %s", sql)
        cur = con.execute(sql, [cap + 1])
        rows = _fetch_dicts(cur)
        truncated = len(rows) > cap
        if truncated:
            rows = rows[:cap]
        return {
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
    for k in keys:
        if k in hints.get(level, []):
            return k
    # Substring match
    for k in keys:
        if level in k:
            return k
    return None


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

    raw_path = Path(output_path)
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

    resolved = raw_path.resolve()
    resolved_lower = str(resolved).lower()
    for prefix in _SENSITIVE_PATH_PREFIXES:
        if resolved_lower == prefix or resolved_lower.startswith(prefix + "\\") or resolved_lower.startswith(prefix + "/"):
            raise ValueError(
                f"Refusing to write to sensitive system path: {resolved}"
            )

    if resolved.name.lower() in {".env", ".gitignore"} or ".git" in resolved.parts:
        raise ValueError(f"Refusing to overwrite protected file/directory: {resolved}")

    return resolved


def export_records(
    records: list[dict[str, Any]],
    output_path: str,
    fmt: str = "csv",
) -> dict[str, Any]:
    """Export *records* (normalized to snake_case) to CSV, JSON, or Parquet.

    Creates parent directories if they do not exist.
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

    if fmt_clean == "csv":
        fieldnames = list(dict.fromkeys(k for r in normalized for k in r.keys()))
        with path.open("w", encoding="utf-8", newline="") as f:
            if fieldnames:
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()
                writer.writerows(normalized)
    elif fmt_clean == "json":
        with path.open("w", encoding="utf-8") as f:
            json.dump(normalized, f, indent=2, ensure_ascii=False, default=str)
    elif fmt_clean == "parquet":
        if not normalized:
            raise ValueError("Cannot export 0 records to Parquet format.")
        con = _connect_duckdb()
        try:
            _load_table(con, "export_data", normalized)
            escaped = str(path.resolve()).replace("'", "''")
            con.execute(f"COPY export_data TO '{escaped}' (FORMAT PARQUET)")
        finally:
            con.close()

    return {
        "output_path": str(path.resolve()),
        "format": fmt_clean,
        "rows_exported": len(normalized),
        "file_size_bytes": path.stat().st_size,
    }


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

    if fmt_clean == "csv":
        buf = io.StringIO()
        fieldnames = list(dict.fromkeys(k for r in normalized for k in r.keys()))
        if fieldnames:
            writer = csv.DictWriter(buf, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(normalized)
        content = buf.getvalue()
    else:
        content = json.dumps(normalized, indent=2, ensure_ascii=False, default=str)

    return {
        "mode": "inline",
        "format": fmt_clean,
        "rows_exported": len(normalized),
        "content_bytes": len(content.encode("utf-8")),
        "content": content,
    }
