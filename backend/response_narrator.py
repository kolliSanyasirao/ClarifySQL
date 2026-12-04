"""Conversational database explainer, result narrator, and interactive follow-up generator.

Turns raw SQL execution results and database schemas into plain-English insights
and clickable next-step follow-up questions (e.g., "List all details of these 18
records", "Break them down by Branch_Stream", "Check their average Overall_CGPA").
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

import sqlglot
from sqlglot import exp


ID_OR_CONTACT_COL_RE = re.compile(
    r"(^id$|_id$|id$|phone|mobile|contact|tel|zip|postal|pin|code|roll|reg_?no|email|mail)",
    re.IGNORECASE,
)

DB_OVERVIEW_RE = re.compile(
    r"\b("
    r"(explain|describe|summarize|summary\s+of|overview\s+of|tell\s+me\s+about|"
    r"what\s+is\s+(in\s+)?(this|the)|understand|inspect|explore)\s+"
    r"(this\s+|the\s+|my\s+)?(database|dataset|data|table|tables|schema|db|file|spreadsheet)|"
    r"what\s+(tables|columns|fields|data)\s+(are|do\s+i\s+have|exist)|"
    r"what\s+can\s+i\s+ask"
    r")\b",
    re.IGNORECASE,
)


def is_database_overview_question(message: str) -> bool:
    """Detect general questions asking to explain or summarize the loaded database."""
    text = (message or "").strip()
    if not text:
        return False
    # Do not intercept specific SQL/filter questions that happen to mention "table" or "data".
    if re.search(
        r"\b(where|group\s+by|having|order\s+by|how\s+many|count|average|avg|sum|top\s+\d+|contain|greater|less)\b",
        text,
        re.IGNORECASE,
    ):
        return False
    return bool(DB_OVERVIEW_RE.search(text))


def _humanize_col(col: str) -> str:
    return str(col or "").replace("_", " ").strip()


def _format_num(val: Any) -> str:
    if isinstance(val, bool):
        return str(val)
    if isinstance(val, int):
        return f"{val:,}"
    if isinstance(val, float):
        if val.is_integer():
            return f"{int(val):,}"
        return f"{val:,.2f}"
    return str(val)


def _pick_key_columns(schema: dict[str, Any], table_name: str | None = None) -> dict[str, Any]:
    """Identify useful categorical, numeric metric, and label columns for a table."""
    tables = schema.get("tables") or []
    target_table = table_name or (tables[0] if tables else None)
    all_cols = schema.get("columns") or []
    table_cols = [
        c for c in all_cols
        if not target_table or (c.get("table") or "").lower() == target_table.lower()
    ]
    if not table_cols:
        table_cols = all_cols

    name_col = next(
        (c["column"] for c in table_cols if re.search(r"name|title|student|person|customer|product", c["column"], re.I)),
        None,
    )
    metric_cols = [
        c["column"]
        for c in table_cols
        if re.search(r"INT|REAL|NUM|FLOAT|DOUBLE|DEC", str(c.get("type") or ""), re.I)
        and not ID_OR_CONTACT_COL_RE.search(c["column"])
    ]
    cat_cols = [
        c["column"]
        for c in table_cols
        if "TEXT" in str(c.get("type") or "TEXT").upper()
        and not ID_OR_CONTACT_COL_RE.search(c["column"])
        and c["column"] != name_col
    ]
    return {
        "table": target_table,
        "name_col": name_col,
        "metric_cols": metric_cols,
        "cat_cols": cat_cols,
        "all_cols": [c["column"] for c in table_cols],
    }


def _describe_where_filter(tree: exp.Expression) -> tuple[str | None, str | None]:
    """Return (plain_english_filter, sql_where_condition) from a parsed SQL query."""
    where_node = tree.find(exp.Where)
    if where_node is None or where_node.this is None:
        return None, None

    cond = where_node.this
    raw_sql_cond = cond.sql(dialect="sqlite")

    # Friendly phrasing for LIKE '%xyz%'
    if isinstance(cond, exp.Like):
        col_sql = cond.this.sql(dialect="sqlite").strip('"')
        pat = cond.expression.sql(dialect="sqlite").strip("'")
        clean_pat = pat.strip("%")
        if pat.startswith("%") and pat.endswith("%"):
            return f"{col_sql} contains '{clean_pat}'", raw_sql_cond
        if pat.endswith("%"):
            return f"{col_sql} starts with '{clean_pat}'", raw_sql_cond
        if pat.startswith("%"):
            return f"{col_sql} ends with '{clean_pat}'", raw_sql_cond
        return f"{col_sql} matches '{pat}'", raw_sql_cond

    # Friendly phrasing for simple binary comparisons (=, >, <, >=, <=, !=)
    op_map = {
        exp.EQ: "equals",
        exp.NEQ: "is not",
        exp.GT: "is greater than",
        exp.GTE: "is at least",
        exp.LT: "is less than",
        exp.LTE: "is at most",
    }
    for cls, phrase in op_map.items():
        if isinstance(cond, cls):
            left = cond.this.sql(dialect="sqlite").strip('"')
            right = cond.expression.sql(dialect="sqlite")
            return f"{left} {phrase} {right}", raw_sql_cond

    return raw_sql_cond.replace('"', ""), raw_sql_cond


def build_database_overview(
    schema: dict[str, Any],
    db_path: Path | None,
    display_name: str,
) -> dict[str, Any]:
    """Explain a database in plain English with real SQLite statistics and interactive starters."""
    tables = schema.get("tables") or []
    row_counts = schema.get("row_counts") or {}
    total_rows = sum(row_counts.values())
    key_info = _pick_key_columns(schema)
    primary_table = key_info["table"]
    metric_cols = key_info["metric_cols"]
    cat_cols = key_info["cat_cols"]
    all_cols = key_info["all_cols"]

    lines: list[str] = [
        f"Here is an overview of the {display_name} database:"
    ]

    if len(tables) == 1:
        t = tables[0]
        cnt = row_counts.get(t, 0)
        lines.append(
            f"• It contains 1 table ('{t}') with {cnt:,} total records and {len(all_cols)} columns."
        )
    else:
        tbl_summary = ", ".join(f"'{t}' ({row_counts.get(t, 0):,} rows)" for t in tables[:6])
        lines.append(
            f"• It contains {len(tables)} tables ({total_rows:,} total records): {tbl_summary}."
        )

    if all_cols:
        col_preview = ", ".join(all_cols[:10])
        if len(all_cols) > 10:
            col_preview += f", and {len(all_cols) - 10} more"
        lines.append(f"• Columns in '{primary_table}': {col_preview}.")

    # Live quick stats from SQLite for the primary table
    if db_path and db_path.exists() and primary_table:
        try:
            with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0) as conn:
                conn.execute("PRAGMA query_only = ON")
                q_tbl = '"' + primary_table.replace('"', '""') + '"'

                if cat_cols:
                    cat = cat_cols[0]
                    q_cat = '"' + cat.replace('"', '""') + '"'
                    cat_rows = conn.execute(
                        f"SELECT {q_cat}, COUNT(*) AS cnt FROM {q_tbl} "
                        f"WHERE {q_cat} IS NOT NULL GROUP BY {q_cat} "
                        f"ORDER BY cnt DESC LIMIT 5"
                    ).fetchall()
                    if cat_rows:
                        dist_str = ", ".join(f"{r[0]} ({r[1]:,})" for r in cat_rows)
                        lines.append(f"• Top {cat} categories: {dist_str}.")

                if metric_cols:
                    metric = metric_cols[0]
                    q_m = '"' + metric.replace('"', '""') + '"'
                    stat = conn.execute(
                        f"SELECT MIN({q_m}), AVG({q_m}), MAX({q_m}) FROM {q_tbl} WHERE {q_m} IS NOT NULL"
                    ).fetchone()
                    if stat and stat[0] is not None:
                        lines.append(
                            f"• {metric} ranges from {_format_num(stat[0])} to {_format_num(stat[2])} "
                            f"(average: {_format_num(stat[1])})."
                        )
        except Exception:
            pass

    fks = schema.get("foreign_keys") or []
    if fks:
        fk_str = "; ".join(
            f"{fk['from_table']}.{fk['from_column']} → {fk['to_table']}.{fk['to_column']}"
            for fk in fks[:4]
        )
        lines.append(f"• Relationships: {fk_str}.")

    # Interactive starter follow-ups
    followups: list[dict[str, str]] = []
    if primary_table:
        followups.append(
            {
                "label": f"Preview first 10 records from {primary_table}",
                "prompt": f"Show the first 10 rows of {primary_table}",
            }
        )
    if cat_cols and metric_cols:
        followups.append(
            {
                "label": f"Compare average {metric_cols[0]} by {cat_cols[0]}",
                "prompt": f"Count records and show average {metric_cols[0]} grouped by {cat_cols[0]} ordered highest first",
            }
        )
    elif cat_cols:
        followups.append(
            {
                "label": f"Count records by {cat_cols[0]}",
                "prompt": f"Count records in {primary_table} grouped by {cat_cols[0]} ordered highest first",
            }
        )
    if metric_cols:
        followups.append(
            {
                "label": f"Top 5 highest {metric_cols[0]}",
                "prompt": f"Show top 5 records in {primary_table} ordered by {metric_cols[0]} descending",
            }
        )
    if cat_cols and metric_cols:
        followups.append(
            {
                "label": f"Rank top records within each {cat_cols[0]}",
                "prompt": f"Rank records within each {cat_cols[0]} by {metric_cols[0]} descending and show top 10 rows",
            }
        )

    lines.append("\nWhat would you like to explore first? Choose an option below or ask your own question.")

    return {
        "message": "\n".join(lines),
        "followups": followups[:4],
    }


def narrate_sql_result(
    user_message: str,
    sql: str,
    clauses: list[str],
    rows: list[dict[str, Any]],
    columns: list[str],
    schema: dict[str, Any],
    display_name: str,
) -> dict[str, Any]:
    """Generate a plain-English explanation + interactive next-question suggestions."""
    tree = None
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
    except Exception:
        tree = None

    tables_in_sql = (
        [t.name for t in tree.find_all(exp.Table) if t.name]
        if tree is not None
        else (schema.get("tables") or [])
    )
    primary_table = tables_in_sql[0] if tables_in_sql else (schema.get("tables") or [None])[0]
    row_counts = schema.get("row_counts") or {}
    table_total = row_counts.get(primary_table) if primary_table else None
    # Case-insensitive fallback for table row count
    if table_total is None and primary_table:
        for t_name, cnt in row_counts.items():
            if t_name.lower() == primary_table.lower():
                primary_table = t_name
                table_total = cnt
                break

    key_info = _pick_key_columns(schema, primary_table)
    metric_cols = key_info["metric_cols"]
    cat_cols = key_info["cat_cols"]
    name_col = key_info["name_col"]

    filter_english, filter_sql = (
        _describe_where_filter(tree) if tree is not None else (None, None)
    )
    has_group = "GROUP BY" in clauses
    has_agg = "AGGREGATE" in clauses

    followups: list[dict[str, str]] = []

    # Case 1: Zero rows returned
    if len(rows) == 0:
        if filter_english:
            narrative = (
                f"I searched {display_name} where {filter_english}, "
                f"and found no matching records"
                + (f" (out of {table_total:,} total rows)." if table_total else ".")
            )
        else:
            narrative = f"The query ran cleanly against {display_name}, but no matching records were found."

        if primary_table:
            followups.append(
                {
                    "label": f"Show sample records from {primary_table}",
                    "prompt": f"Show the first 10 rows of {primary_table}",
                }
            )
        if cat_cols:
            followups.append(
                {
                    "label": f"See available {cat_cols[0]} values",
                    "prompt": f"Count records grouped by {cat_cols[0]} ordered highest first",
                }
            )
        followups.append(
            {
                "label": "Explain this database",
                "prompt": "Explain this database",
            }
        )
        return {"message": narrative, "followups": followups[:4]}

    # Case 2: Single-row aggregate / count result (e.g., "how many people name contain sai" -> 18)
    if len(rows) == 1 and has_agg and not has_group:
        row = rows[0]
        first_col = columns[0] if columns else next(iter(row.keys()))
        first_val = row[first_col]

        if len(row) == 1 and re.search(r"count", first_col, re.I) and isinstance(first_val, (int, float)):
            count_int = int(first_val)
            pct_part = ""
            if table_total and table_total > 0:
                pct = (count_int / table_total) * 100.0
                pct_part = f" out of {table_total:,} total records ({pct:.1f}% of {display_name})"

            if filter_english:
                noun = "person" if count_int == 1 else "people"
                if not name_col and not re.search(r"people|person|student|name|applicant", user_message, re.I):
                    noun = "record" if count_int == 1 else "records"
                narrative = (
                    f"There {'is' if count_int == 1 else 'are'} {count_int:,} {noun} "
                    f"where {filter_english}{pct_part}."
                )
            else:
                narrative = f"There are {count_int:,} total records in {display_name}."

            # Build rich, natural interactive next steps specifically for these N matching records!
            if count_int > 0 and filter_english:
                subject = f"these {count_int:,} matching records"
                if re.search(r"people|person|student|name|applicant", user_message, re.I) or name_col:
                    subject = f"these {count_int:,} people"

                followups.append(
                    {
                        "label": f"List all details of {subject}",
                        "prompt": f"List all details from {primary_table} where {filter_english}",
                    }
                )
                if cat_cols:
                    followups.append(
                        {
                            "label": f"Group {subject} by {cat_cols[0]}",
                            "prompt": f"Count records from {primary_table} where {filter_english} grouped by {cat_cols[0]} ordered highest first",
                        }
                    )
                if metric_cols:
                    followups.append(
                        {
                            "label": f"Show average {metric_cols[0]} of {subject}",
                            "prompt": f"Show average, minimum, and maximum {metric_cols[0]} from {primary_table} where {filter_english}",
                        }
                    )
                    followups.append(
                        {
                            "label": f"Top 5 highest {metric_cols[0]} among {subject}",
                            "prompt": f"Show top 5 records from {primary_table} where {filter_english} ordered by {metric_cols[0]} descending",
                        }
                    )

                prompt_hint = f"\n\nShall I list all the details of {subject}, or break them down further?"
                narrative += prompt_hint
            elif count_int > 0:
                if cat_cols:
                    followups.append(
                        {
                            "label": f"Break down by {cat_cols[0]}",
                            "prompt": f"Count records in {primary_table} grouped by {cat_cols[0]} ordered highest first",
                        }
                    )
                if metric_cols:
                    followups.append(
                        {
                            "label": f"Show top 5 by {metric_cols[0]}",
                            "prompt": f"Show top 5 records in {primary_table} ordered by {metric_cols[0]} descending",
                        }
                    )
                followups.append(
                    {
                        "label": "Explain this database",
                        "prompt": "Explain this database",
                    }
                )
                narrative += "\n\nWould you like to break this down by category or inspect top records?"

            return {"message": narrative, "followups": followups[:4]}

        # General single-row summary (e.g. multiple aggregates like total + unique, or AVG/MIN/MAX)
        metrics_str = ", ".join(
            f"{_humanize_col(k)} = {_format_num(v)}" for k, v in row.items()
        )
        scope = f" where {filter_english}" if filter_english else ""
        narrative = f"In {display_name}{scope}: {metrics_str}."
        if filter_english:
            followups.append(
                {
                    "label": "List matching records",
                    "prompt": f"List all details from {primary_table} where {filter_english}",
                }
            )
        if cat_cols:
            followups.append(
                {
                    "label": f"Break down by {cat_cols[0]}",
                    "prompt": f"Count records in {primary_table} grouped by {cat_cols[0]} ordered highest first",
                }
            )
        if metric_cols:
            followups.append(
                {
                    "label": f"Show top 5 by {metric_cols[0]}",
                    "prompt": f"Show top 5 records in {primary_table} ordered by {metric_cols[0]} descending",
                }
            )
        narrative += "\n\nWhat would you like to explore next?"
        return {"message": narrative, "followups": followups[:4]}

    # Case 3: Grouped summary (GROUP BY)
    if has_group:
        group_col = columns[0] if columns else None
        metric_col = columns[1] if len(columns) > 1 else None
        top_row = rows[0]
        parts = [f"Found {len(rows):,} groups in {display_name}"]
        if filter_english:
            parts[0] += f" (filtered where {filter_english})"
        parts[0] += "."

        if group_col and metric_col:
            top_summary = ", ".join(
                f"{_humanize_col(k)}: {_format_num(v)}"
                for k, v in list(top_row.items())[1:3]
            )
            parts.append(f"Top group: {top_row.get(group_col)} ({top_summary}).")
            if len(rows) > 1:
                last_row = rows[-1]
                last_summary = ", ".join(
                    f"{_humanize_col(k)}: {_format_num(v)}"
                    for k, v in list(last_row.items())[1:3]
                )
                parts.append(f"Lowest group shown: {last_row.get(group_col)} ({last_summary}).")

        top_group_val = top_row.get(group_col) if group_col else None
        if group_col and top_group_val is not None:
            followups.append(
                {
                    "label": f"List top 10 records in {top_group_val}",
                    "prompt": (
                        f"Show top 10 records from {primary_table} where {group_col} = '{top_group_val}'"
                        + (f" ordered by {metric_cols[0]} descending" if metric_cols else "")
                    ),
                }
            )
        if group_col and metric_cols:
            followups.append(
                {
                    "label": f"Min, avg, and max {metric_cols[0]} per {group_col}",
                    "prompt": f"Show min, average, and max {metric_cols[0]} grouped by {group_col} in {primary_table}",
                }
            )
            followups.append(
                {
                    "label": f"Rank top 3 per {group_col}",
                    "prompt": f"Rank records within each {group_col} by {metric_cols[0]} descending and show top 10 rows",
                }
            )
        followups.append(
            {
                "label": "Explain this database",
                "prompt": "Explain this database",
            }
        )

        narrative = " ".join(parts) + "\n\nWould you like to drill down into one of these groups?"
        return {"message": narrative, "followups": followups[:4]}

    # Case 4: Row listing / Top-N / Window results
    scope = f" where {filter_english}" if filter_english else ""
    pct_str = ""
    if table_total and not ("LIMIT" in clauses) and len(rows) <= table_total:
        pct_str = f" out of {table_total:,} total rows"
    narrative = f"Found {len(rows):,} record{'s' if len(rows) != 1 else ''} in {display_name}{scope}{pct_str}."

    # Highlight first record naturally if name/metric columns exist
    first_row = rows[0]
    highlight_items = []
    for col in columns[:3]:
        if first_row.get(col) is not None:
            highlight_items.append(f"{_humanize_col(col)}: {_format_num(first_row[col])}")
    if highlight_items:
        narrative += f" First result — {', '.join(highlight_items)}."

    if cat_cols:
        followups.append(
            {
                "label": f"Group {'these results' if filter_english else 'records'} by {cat_cols[0]}",
                "prompt": (
                    f"Count records from {primary_table}"
                    + (f" where {filter_english}" if filter_english else "")
                    + f" grouped by {cat_cols[0]} ordered highest first"
                ),
            }
        )
    if metric_cols:
        followups.append(
            {
                "label": f"Calculate average {metric_cols[0]}",
                "prompt": (
                    f"Show average, min, and max {metric_cols[0]} from {primary_table}"
                    + (f" where {filter_english}" if filter_english else "")
                ),
            }
        )
        followups.append(
            {
                "label": f"Top 10 sorted by {metric_cols[0]}",
                "prompt": (
                    f"Show top 10 records from {primary_table}"
                    + (f" where {filter_english}" if filter_english else "")
                    + f" ordered by {metric_cols[0]} descending"
                ),
            }
        )
    followups.append(
        {
            "label": "Summarize this database",
            "prompt": "Explain this database",
        }
    )

    narrative += "\n\nWould you like to summarize, group, or filter these records further?"
    return {"message": narrative, "followups": followups[:4]}
