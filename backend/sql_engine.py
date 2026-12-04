"""Full analytical read-only SQL validation, clause detection, and safe SQLite execution.

Supports all SQLite analytical SELECT constructs:
- SELECT, SELECT DISTINCT
- WHERE (AND/OR/NOT, IN, BETWEEN, LIKE, GLOB, IS NULL)
- GROUP BY, HAVING
- ORDER BY, LIMIT, OFFSET
- INNER / LEFT / CROSS / self JOINs
- Subqueries (scalar, IN, EXISTS, derived tables)
- CTEs (WITH and WITH RECURSIVE)
- Set operations (UNION, UNION ALL, INTERSECT, EXCEPT)
- Window functions (ROW_NUMBER, RANK, DENSE_RANK, LAG, LEAD, SUM/AVG OVER)
- Aggregates (COUNT, SUM, AVG, MIN, MAX, GROUP_CONCAT) and CASE WHEN expressions

Strictly enforces single-statement read-only execution with timeout & row caps.
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import sqlglot
from sqlglot import exp


ALLOWED_ROOT_EXPRESSIONS = (
    exp.Select,
    exp.Union,
    exp.Intersect,
    exp.Except,
    exp.Subquery,
)

FORBIDDEN_NODE_NAMES = {
    "Insert",
    "Update",
    "Delete",
    "Drop",
    "Create",
    "Alter",
    "AlterColumn",
    "Merge",
    "TruncateTable",
    "Pragma",
    "Transaction",
    "Commit",
    "Rollback",
    "Attach",
    "Detach",
    "Command",
    "Grant",
    "Revoke",
    "LoadData",
    "Copy",
    "Set",
}

FORBIDDEN_KEYWORDS_RE = re.compile(
    r"(?<!['\"\w])("
    r"INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|TRUNCATE|"
    r"ATTACH|DETACH|PRAGMA|VACUUM|REINDEX|BEGIN|COMMIT|ROLLBACK|SAVEPOINT|"
    r"LOAD_EXTENSION"
    r")(?!['\"\w])",
    re.IGNORECASE,
)

AGGREGATE_FUNC_NAMES = {
    "count",
    "sum",
    "avg",
    "min",
    "max",
    "total",
    "group_concat",
}


@dataclass
class SqlExecutionResult:
    rows: list[dict[str, Any]] | None
    columns: list[str]
    clauses: list[str]
    truncated: bool
    error: str | None
    normalized_sql: str | None = None


def strip_sql_fences(sql: str) -> str:
    cleaned = (sql or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:sql|sqlite)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _strip_sql_strings_and_comments(sql: str) -> str:
    """Remove string literals and comments before keyword fallback checks."""
    text = re.sub(r"--[^\n]*", " ", sql)
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    text = re.sub(r"'(?:''|[^'])*'", "''", text)
    text = re.sub(r'"(?:""|[^"])*"', '""', text)
    return text


def detect_sql_clauses(tree: exp.Expression) -> list[str]:
    """Return an ordered list of analytical SQL clauses present in a parsed query."""
    clauses: list[str] = []

    def add(label: str) -> None:
        if label not in clauses:
            clauses.append(label)

    with_node = tree.find(exp.With)
    if with_node is not None:
        if with_node.args.get("recursive"):
            add("RECURSIVE CTE")
        else:
            add("CTE (WITH)")

    if tree.find(exp.Select) is not None:
        add("SELECT")

    if tree.find(exp.Distinct) is not None:
        add("DISTINCT")

    for join in tree.find_all(exp.Join):
        side = (join.args.get("side") or "").upper()
        kind = (join.args.get("kind") or "").upper()
        if side == "LEFT":
            add("LEFT JOIN")
        elif kind == "CROSS":
            add("CROSS JOIN")
        else:
            add("JOIN")

    if tree.find(exp.Where) is not None:
        add("WHERE")

    if tree.find(exp.Group) is not None:
        add("GROUP BY")

    if tree.find(exp.Having) is not None:
        add("HAVING")

    if tree.find(exp.Window) is not None:
        add("WINDOW")

    has_aggregate = False
    for node in tree.walk():
        if isinstance(node, exp.AggFunc):
            has_aggregate = True
            break
        if isinstance(node, exp.Anonymous) and (node.name or "").lower() in AGGREGATE_FUNC_NAMES:
            has_aggregate = True
            break
    if has_aggregate:
        add("AGGREGATE")

    if tree.find(exp.Case) is not None:
        add("CASE WHEN")

    # Detect nested subqueries (Subquery or EXISTS or multiple SELECTs not solely from UNION/CTE)
    if tree.find(exp.Subquery) is not None or tree.find(exp.Exists) is not None:
        add("SUBQUERY")

    if tree.find(exp.Union) is not None:
        add("UNION")
    if tree.find(exp.Intersect) is not None:
        add("INTERSECT")
    if tree.find(exp.Except) is not None:
        add("EXCEPT")

    if tree.find(exp.Order) is not None:
        add("ORDER BY")

    if tree.find(exp.Limit) is not None:
        add("LIMIT")

    if tree.find(exp.Offset) is not None:
        add("OFFSET")

    return clauses


def _collect_db_column_names(db_path: Path) -> set[str]:
    """Read all existing table column names (lowercase) from a SQLite database."""
    cols: set[str] = set()
    if not db_path.exists():
        return cols
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0) as conn:
            conn.execute("PRAGMA query_only = ON")
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
            for tbl in tables:
                q_tbl = '"' + tbl.replace('"', '""') + '"'
                for row in conn.execute(f"PRAGMA table_info({q_tbl})").fetchall():
                    if row[1]:
                        cols.add(str(row[1]).lower())
    except Exception:
        pass
    return cols


def _normalize_double_quoted_literals(
    tree: exp.Expression,
    known_columns: set[str],
) -> exp.Expression:
    """Convert MySQL/legacy double-quoted string literals (e.g. LIKE "%sai%") to SQLite single quotes.

    Only rewrites unprefixed double-quoted tokens used in LIKE/GLOB patterns or on
    the value side of comparisons (=, !=, IN) when they do NOT match any real column
    name in the database. Real column typos in SELECT / GROUP BY still raise errors
    for 1-shot SQL self-repair.
    """
    alias_names = {
        (alias.alias or "").lower()
        for alias in tree.find_all(exp.Alias)
        if alias.alias
    }
    valid_identifiers = known_columns | alias_names

    def _is_quoted_literal_candidate(node: exp.Expression | None) -> bool:
        if not isinstance(node, exp.Column):
            return False
        if node.table or node.db or node.catalog:
            return False
        ident = node.this
        if not isinstance(ident, exp.Identifier) or not ident.quoted:
            return False
        raw = str(ident.this or "")
        return raw.lower() not in valid_identifiers

    # 1. LIKE / ILIKE / GLOB pattern expressions (e.g. Name LIKE "%sai%")
    for like_cls in (exp.Like, exp.ILike, exp.Glob):
        for node in list(tree.find_all(like_cls)):
            pattern = node.args.get("expression")
            if _is_quoted_literal_candidate(pattern):
                node.set("expression", exp.Literal.string(str(pattern.this.this)))

    # 2. Equality / inequality comparisons (e.g. Branch_Stream = "CIC")
    for cmp_cls in (exp.EQ, exp.NEQ):
        for node in list(tree.find_all(cmp_cls)):
            left = node.args.get("this")
            right = node.args.get("expression")
            if _is_quoted_literal_candidate(right) and not _is_quoted_literal_candidate(left):
                node.set("expression", exp.Literal.string(str(right.this.this)))
            elif _is_quoted_literal_candidate(left) and not _is_quoted_literal_candidate(right):
                node.set("this", exp.Literal.string(str(left.this.this)))

    # 3. IN (...) lists (e.g. Branch_Stream IN ("CIC", "CSM"))
    for in_node in list(tree.find_all(exp.In)):
        new_exprs = []
        changed = False
        for item in in_node.args.get("expressions") or []:
            if _is_quoted_literal_candidate(item):
                new_exprs.append(exp.Literal.string(str(item.this.this)))
                changed = True
            else:
                new_exprs.append(item)
        if changed:
            in_node.set("expressions", new_exprs)

    return tree


def validate_analytical_sql(
    sql: str,
    known_columns: set[str] | None = None,
) -> tuple[str | None, list[str], str | None]:
    """Validate that SQL is a single read-only analytical SQLite query.

    Returns:
        (normalized_sql, detected_clauses, error_message)
    """
    cleaned = strip_sql_fences(sql)
    if not cleaned:
        return None, [], "No SQL query was generated."

    # Strip trailing semicolon only; reject embedded semicolons outside strings.
    body_no_trailing = cleaned.rstrip().rstrip(";").strip()
    stripped_for_check = _strip_sql_strings_and_comments(body_no_trailing)
    if ";" in stripped_for_check:
        return None, [], "Only a single read-only SQL statement is allowed."

    if FORBIDDEN_KEYWORDS_RE.search(stripped_for_check):
        return (
            None,
            [],
            "Only read-only analytical SQL queries (SELECT / WITH / UNION / INTERSECT / EXCEPT) are allowed.",
        )

    try:
        statements = sqlglot.parse(body_no_trailing, read="sqlite")
    except Exception as exc:
        return None, [], f"SQL syntax error: {exc}"

    statements = [stmt for stmt in statements if stmt is not None]
    if len(statements) != 1:
        return None, [], "Only a single SQL query statement is allowed."

    root = statements[0]
    if not isinstance(root, ALLOWED_ROOT_EXPRESSIONS):
        return (
            None,
            [],
            "Only read-only analytical SQL queries (SELECT / WITH / UNION / INTERSECT / EXCEPT) are allowed.",
        )

    for node in root.walk():
        if type(node).__name__ in FORBIDDEN_NODE_NAMES:
            return (
                None,
                [],
                f"Disallowed SQL operation '{type(node).__name__}'. Only read-only queries are permitted.",
            )

    normalized_out = body_no_trailing
    if known_columns is not None:
        before_sql = root.sql(dialect="sqlite")
        _normalize_double_quoted_literals(root, known_columns)
        after_sql = root.sql(dialect="sqlite")
        if after_sql != before_sql:
            normalized_out = after_sql

    clauses = detect_sql_clauses(root)
    return normalized_out, clauses, None


def execute_analytical_sql(
    db_path: Path,
    sql: str,
    max_rows: int = 500,
    timeout_seconds: float = 5.0,
) -> SqlExecutionResult:
    """Validate and safely execute a read-only analytical query on a SQLite DB."""
    known_columns = _collect_db_column_names(db_path) if db_path.exists() else None
    normalized_sql, clauses, validation_error = validate_analytical_sql(
        sql, known_columns=known_columns
    )
    if validation_error or not normalized_sql:
        return SqlExecutionResult(
            rows=None,
            columns=[],
            clauses=[],
            truncated=False,
            error=validation_error or "Invalid SQL query.",
        )

    if not db_path.exists():
        return SqlExecutionResult(
            rows=None,
            columns=[],
            clauses=clauses,
            truncated=False,
            error=f"Database not found: {db_path}",
        )

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        conn.text_factory = lambda b: b.decode("utf-8", errors="replace")
        # Disable SQLite's legacy double-quoted string fallback so misspelled
        # double-quoted column names raise a real "no such column" error and
        # trigger ClarifySQL's 1-shot SQL self-repair instead of returning literals.
        if hasattr(conn, "setconfig"):
            for flag_name in ("SQLITE_DBCONFIG_DQS_DML", "SQLITE_DBCONFIG_DQS_DDL"):
                flag = getattr(sqlite3, flag_name, None)
                if flag is not None:
                    try:
                        conn.setconfig(flag, False)
                    except Exception:
                        pass
        conn.execute("PRAGMA query_only = ON")

        deadline = time.monotonic() + timeout_seconds

        def _timeout_handler() -> int:
            return 1 if time.monotonic() > deadline else 0

        conn.set_progress_handler(_timeout_handler, 10000)

        cursor = conn.cursor()
        cursor.execute(normalized_sql)

        column_names = [
            desc[0] for desc in (cursor.description or [])
        ]

        # Disambiguate duplicate output column names (e.g. SELECT a.id, b.id FROM ...)
        unique_columns: list[str] = []
        seen: dict[str, int] = {}
        for col in column_names:
            if col not in seen:
                seen[col] = 1
                unique_columns.append(col)
            else:
                seen[col] += 1
                unique_columns.append(f"{col}_{seen[col]}")

        fetched = cursor.fetchmany(max_rows + 1)
        truncated = len(fetched) > max_rows
        if truncated:
            fetched = fetched[:max_rows]

        rows = [
            {
                col: ("<binary>" if isinstance(val, bytes) else val)
                for col, val in zip(unique_columns, row)
            }
            for row in fetched
        ]

        return SqlExecutionResult(
            rows=rows,
            columns=unique_columns,
            clauses=clauses,
            truncated=truncated,
            error=None,
            normalized_sql=normalized_sql,
        )

    except sqlite3.OperationalError as exc:
        msg = str(exc)
        if "interrupted" in msg.lower():
            msg = f"Query exceeded the {timeout_seconds:.0f}s execution timeout."
        return SqlExecutionResult(
            rows=None,
            columns=[],
            clauses=clauses,
            truncated=False,
            error=msg,
        )
    except Exception as exc:
        return SqlExecutionResult(
            rows=None,
            columns=[],
            clauses=clauses,
            truncated=False,
            error=str(exc),
        )
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
