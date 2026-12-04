"""FastAPI backend for ClarifySQL.

Features:
- User dataset upload (CSV single/multi-table, Excel .xlsx, SQLite .sqlite/.db, .sql dumps)
- Full analytical read-only SQL validation & execution (SELECT, DISTINCT, WHERE,
  GROUP BY, HAVING, ORDER BY, LIMIT/OFFSET, JOINs, subqueries, CTEs/WITH,
  UNION/INTERSECT/EXCEPT, window functions, aggregates, CASE WHEN)
- Containerized small model inference via llama.cpp (Qwen2.5-Coder-3B-Instruct GGUF)
  with 1-shot SQL self-repair and optional Gemini API fallback
- Full SPIDER benchmark support & experiment runner endpoints
- Optional built-in static frontend serving for single-container deployment (Hugging Face Spaces)
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

try:
    from backend.clarification_engine import (
        analyze_intent_and_clarification,
        build_m_schema_text,
    )
    from backend.dataset_manager import (
        DatasetManager,
        enrich_schema_with_samples,
        introspect_sqlite_schema,
        quote_identifier,
    )
    from backend.llm_client import (
        LlmConfig,
        build_xiyansql_messages,
        build_xiyansql_repair_messages,
        call_sql_model,
        check_llm_health,
        discover_local_models,
        reset_runtime_llm_override,
        save_runtime_llm_override,
    )
    from backend.response_narrator import (
        build_database_overview,
        is_database_overview_question,
        narrate_sql_result,
    )
    from backend.sql_engine import execute_analytical_sql
except ImportError:
    from clarification_engine import (  # type: ignore
        analyze_intent_and_clarification,
        build_m_schema_text,
    )
    from dataset_manager import (  # type: ignore
        DatasetManager,
        enrich_schema_with_samples,
        introspect_sqlite_schema,
        quote_identifier,
    )
    from llm_client import (  # type: ignore
        LlmConfig,
        build_xiyansql_messages,
        build_xiyansql_repair_messages,
        call_sql_model,
        check_llm_health,
        discover_local_models,
        reset_runtime_llm_override,
        save_runtime_llm_override,
    )
    from response_narrator import (  # type: ignore
        build_database_overview,
        is_database_overview_question,
        narrate_sql_result,
    )
    from sql_engine import execute_analytical_sql  # type: ignore


ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
VSCODE = ROOT / ".vscode"

# Load root .env and legacy .vscode/.env without overriding container env vars.
load_dotenv(ROOT / ".env", override=False)
load_dotenv(VSCODE / ".env", override=False)

SPIDER_ROOT = Path(
    os.getenv("CLARIFYSQL_SPIDER_DIR", str(VSCODE / "combined_data_all" / "spider"))
)
TABLES_FILE = SPIDER_ROOT / "tables.json"
DATABASE_ROOT = SPIDER_ROOT / "database"

STATIC_DIR = Path(
    os.getenv("CLARIFYSQL_STATIC_DIR", str(ROOT / "frontend" / "dist"))
)

dataset_manager = DatasetManager()

app = FastAPI(
    title="ClarifySQL API",
    description="Adaptive schema-grounded conversational Text-to-SQL engine.",
    version="2.0.0",
)

default_origins = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:7860",
    "http://127.0.0.1:7860",
    "https://clarify-sql-nine.vercel.app",
    "https://clarify-sql-git-main-sanyasi.vercel.app",
    "https://clarify-sql-2p58quf0a-sanyasi.vercel.app",
]

extra_origins = [
    origin.strip()
    for origin in os.getenv("CORS_ALLOW_ORIGINS", "").split(",")
    if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(dict.fromkeys(default_origins + extra_origins)),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------
# Category to Python script mapping (PRACTIQ experiments)
# ---------------------------------------------------------

CATEGORY_SCRIPTS = {
    "Ambiguous SELECT Column":
        SRC / "ambiguous" / "ambiguous_SELECT_column" / "ambiguous_select_column_main.py",
    "Ambiguous VALUES Across Columns":
        SRC / "ambiguous" / "ambiguous_VALUES_across_columns" / "ambiguous_values_across_columns_main.py",
    "Ambiguous VALUES Within Column":
        SRC / "ambiguous" / "ambiguous_VALUES_within_column" / "ambiguous_values_within_column_main.py",
    "Vague Filter Term":
        SRC / "ambiguous" / "vague_filter_term" / "vague_filter_term_main.py",
    "Nonexistent SELECT Column":
        SRC / "unanswerable" / "nonexistent_select_column" / "nonexistent_select_column_main.py",
    "Nonexistent Value":
        SRC / "unanswerable" / "nonexistent_value" / "nonexistent_value_main.py",
    "Nonexistent WHERE Column":
        SRC / "unanswerable" / "nonexistent_where_column" / "nonexistent_where_column_main.py",
    "Unsupported Joins":
        SRC / "unanswerable" / "unsupported_joins" / "unsupported_join_generation_main.py",
}

SUPPORTED_CLAUSES = [
    "SELECT",
    "DISTINCT",
    "WHERE",
    "GROUP BY",
    "HAVING",
    "ORDER BY",
    "LIMIT / OFFSET",
    "INNER / LEFT / CROSS JOIN",
    "SUBQUERIES",
    "CTE (WITH / RECURSIVE)",
    "UNION / INTERSECT / EXCEPT",
    "WINDOW FUNCTIONS",
    "AGGREGATES & CASE WHEN",
]

JOBS: dict[str, dict[str, Any]] = {}
LATEST_OUTPUTS: dict[str, Path] = {}


class RunRequest(BaseModel):
    category: str = "Ambiguous SELECT Column"
    split: str = "dev"
    n2sample: int = Field(default=1, ge=1, le=100)


class ChatRequest(BaseModel):
    message: str
    history: list[dict[str, Any]] = Field(default_factory=list)
    database: str | None = None


class SqlExecuteRequest(BaseModel):
    database: str
    sql: str
    max_rows: int = Field(default=500, ge=1, le=2000)


class ModelSelectRequest(BaseModel):
    provider: str = "local"
    base_url: str | None = None
    model: str | None = None


# ---------------------------------------------------------
# JSONL & SPIDER loaders
# ---------------------------------------------------------

def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    results = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                results.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return results


def load_spider_tables() -> list[dict[str, Any]]:
    if not TABLES_FILE.exists():
        return []
    try:
        with TABLES_FILE.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        print(f"Could not load tables.json: {exc}")
        return []


def normalize_tokens(text: str) -> set[str]:
    stop_words = {
        "a", "an", "the", "me", "my", "you", "your", "is", "are",
        "was", "were", "what", "which", "who", "where", "when", "how",
        "can", "could", "would", "should", "do", "does", "did", "show",
        "give", "list", "find", "tell", "get", "all", "of", "for",
        "from", "to", "in", "on", "with", "and", "or", "about",
    }
    tokens = re.findall(r"[a-zA-Z_][a-zA-Z0-9_]*", text.lower())
    return {token for token in tokens if token not in stop_words}


def normalize_db_phrase(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def get_schema_for_spider_db(db: dict[str, Any]) -> dict[str, Any]:
    display_tables = db.get("table_names", []) or []
    original_tables = db.get("table_names_original") or display_tables
    display_columns = db.get("column_names", []) or []
    original_columns = db.get("column_names_original") or display_columns
    types = db.get("column_types", []) or []

    schema_columns = []
    for index, column in enumerate(original_columns):
        if not isinstance(column, (list, tuple)) or len(column) != 2:
            continue
        table_id, original_name = column
        if table_id < 0 or table_id >= len(original_tables):
            continue

        display_name = original_name
        if index < len(display_columns):
            display_entry = display_columns[index]
            if isinstance(display_entry, (list, tuple)) and len(display_entry) == 2:
                display_name = display_entry[1]

        column_type = types[index] if index < len(types) else "unknown"
        schema_columns.append(
            {
                "index": index,
                "table_id": table_id,
                "table": original_tables[table_id],
                "column": original_name,
                "display_column": display_name,
                "type": column_type,
            }
        )

    column_by_index = {col["index"]: col for col in schema_columns}
    primary_keys = []
    for column_index in db.get("primary_keys", []) or []:
        column_info = column_by_index.get(column_index)
        if column_info and column_info["table_id"] < len(original_tables):
            primary_keys.append(
                {
                    "table": original_tables[column_info["table_id"]],
                    "column": column_info["column"],
                }
            )

    foreign_keys = []
    for pair in db.get("foreign_keys", []) or []:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        source = column_by_index.get(pair[0])
        target = column_by_index.get(pair[1])
        if not source or not target:
            continue
        if (
            source["table_id"] >= len(original_tables)
            or target["table_id"] >= len(original_tables)
        ):
            continue
        foreign_keys.append(
            {
                "from_table": original_tables[source["table_id"]],
                "from_column": source["column"],
                "to_table": original_tables[target["table_id"]],
                "to_column": target["column"],
            }
        )

    return {
        "db_id": db.get("db_id"),
        "tables": original_tables,
        "display_tables": display_tables,
        "columns": schema_columns,
        "primary_keys": primary_keys,
        "foreign_keys": foreign_keys,
    }


def get_spider_db_by_id(db_id: str) -> dict[str, Any] | None:
    for db in load_spider_tables():
        if db.get("db_id") == db_id:
            return db
    return None


def resolve_database(
    db_id: str,
    include_samples: bool = True,
    preview_rows: int = 0,
) -> tuple[dict[str, Any] | None, Path | None, str | None]:
    """Resolve a database ID from uploaded datasets first, then SPIDER."""
    uploaded_path = dataset_manager.get_sqlite_path(db_id)
    if uploaded_path is not None:
        schema = introspect_sqlite_schema(
            uploaded_path,
            db_id,
            sample_values_per_col=5 if include_samples else 0,
            preview_rows_per_table=preview_rows,
        )
        return schema, uploaded_path, "uploaded"

    spider_db = get_spider_db_by_id(db_id)
    if spider_db is not None:
        schema = get_schema_for_spider_db(spider_db)
        db_path = DATABASE_ROOT / db_id / f"{db_id}.sqlite"
        if include_samples and db_path.exists():
            schema = enrich_schema_with_samples(schema, db_path, sample_values_per_col=5)
        if preview_rows > 0 and db_path.exists():
            live = introspect_sqlite_schema(
                db_path, db_id, sample_values_per_col=5, preview_rows_per_table=preview_rows
            )
            schema["preview_rows"] = live.get("preview_rows", {})
            schema["row_counts"] = live.get("row_counts", {})
        return schema, db_path, "spider"

    return None, None, None


def build_schema_text(schema: dict[str, Any]) -> str:
    """Format exact SQLite identifiers, types, row counts, sample values, and keys."""
    tables = schema.get("tables", [])
    display_tables = schema.get("display_tables", tables)
    columns = schema.get("columns", [])
    row_counts = schema.get("row_counts", {})

    grouped: dict[str, list[str]] = {}
    for col in columns:
        table_id = col.get("table_id", -1)
        if table_id < 0 or table_id >= len(tables):
            continue
        table_name = tables[table_id]
        display_col = col.get("display_column", col["column"])
        samples = col.get("samples") or []
        sample_str = ""
        if samples:
            formatted = ", ".join(repr(s) for s in samples[:5])
            sample_str = f"; samples: {formatted}"
        grouped.setdefault(table_name, []).append(
            f'{quote_identifier(col["column"])} '
            f'(display: {display_col}; type: {col["type"]}{sample_str})'
        )

    lines: list[str] = []
    for idx, table_name in enumerate(tables):
        display_name = display_tables[idx] if idx < len(display_tables) else table_name
        count_part = (
            f"; rows: {row_counts[table_name]}" if table_name in row_counts else ""
        )
        lines.append(
            f'TABLE SQL_NAME {quote_identifier(table_name)} '
            f"(display: {display_name}{count_part})"
        )
        for col_desc in grouped.get(table_name, []):
            lines.append(f"  COLUMN {col_desc}")

    primary_keys = schema.get("primary_keys", [])
    if primary_keys:
        lines.append("PRIMARY KEYS:")
        for key in primary_keys:
            lines.append(
                f'  {quote_identifier(key["table"])}.{quote_identifier(key["column"])}'
            )

    foreign_keys = schema.get("foreign_keys", [])
    if foreign_keys:
        lines.append("FOREIGN KEY RELATIONSHIPS (use for joins):")
        for key in foreign_keys:
            lines.append(
                f'  {quote_identifier(key["from_table"])}.{quote_identifier(key["from_column"])} = '
                f'{quote_identifier(key["to_table"])}.{quote_identifier(key["to_column"])}'
            )

    return "\n".join(lines)


def find_candidate_databases(question: str, limit: int = 5) -> list[dict[str, Any]]:
    """Rank both uploaded user datasets and SPIDER databases against the user question."""
    question_tokens = normalize_tokens(question)
    normalized_question = f" {normalize_db_phrase(question)} "
    candidates: list[dict[str, Any]] = []

    def _score_schema(
        db_id: str,
        display_name: str,
        schema: dict[str, Any],
        db_path: Path,
        source: str,
    ) -> None:
        searchable = [db_id, display_name]
        searchable.extend(schema.get("tables", []))
        searchable.extend(schema.get("display_tables", []))
        searchable.extend(col["column"] for col in schema.get("columns", []))
        searchable.extend(col.get("display_column", "") for col in schema.get("columns", []))

        schema_tokens = normalize_tokens(" ".join(searchable))
        overlap = question_tokens.intersection(schema_tokens)

        norm_db_id = normalize_db_phrase(db_id)
        norm_display = normalize_db_phrase(display_name)
        explicitly_requested = (
            (bool(norm_db_id) and f" {norm_db_id} " in normalized_question)
            or (bool(norm_display) and f" {norm_display} " in normalized_question)
        )

        score = len(overlap) * 10
        if source == "uploaded":
            score += 2  # Slight tie-break boost for user-uploaded datasets
        if explicitly_requested:
            score += 10000

        candidates.append(
            {
                "db_id": db_id,
                "display_name": display_name,
                "source": source,
                "score": score,
                "overlap": sorted(overlap),
                "explicitly_requested": explicitly_requested,
                "schema": schema,
                "db_path": db_path,
            }
        )

    # 1. User-uploaded datasets
    for meta in dataset_manager.list_datasets():
        db_id = meta["db_id"]
        db_path = dataset_manager.get_sqlite_path(db_id)
        if not db_path:
            continue
        try:
            schema = introspect_sqlite_schema(
                db_path, db_id, sample_values_per_col=0, preview_rows_per_table=0
            )
            _score_schema(
                db_id=db_id,
                display_name=meta.get("display_name", db_id),
                schema=schema,
                db_path=db_path,
                source="uploaded",
            )
        except Exception:
            continue

    # 2. SPIDER datasets
    for db in load_spider_tables():
        db_id = db.get("db_id", "")
        if not db_id:
            continue
        schema = get_schema_for_spider_db(db)
        db_path = DATABASE_ROOT / db_id / f"{db_id}.sqlite"
        _score_schema(
            db_id=db_id,
            display_name=db_id,
            schema=schema,
            db_path=db_path,
            source="spider",
        )

    candidates.sort(key=lambda item: item["score"], reverse=True)
    return candidates[:limit]


# ---------------------------------------------------------
# Dataset Management Endpoints (User Uploads + SPIDER)
# ---------------------------------------------------------

@app.get("/api/databases")
def list_databases():
    """List all uploaded user datasets and available SPIDER databases."""
    uploaded = dataset_manager.list_datasets()
    spider_entries = []
    for db in load_spider_tables():
        db_id = db.get("db_id", "")
        if not db_id:
            continue
        tables = db.get("table_names_original") or db.get("table_names") or []
        spider_entries.append(
            {
                "db_id": db_id,
                "display_name": db_id,
                "source": "spider",
                "format": "sqlite",
                "table_count": len(tables),
                "tables": tables,
            }
        )

    spider_entries.sort(key=lambda item: item["db_id"])
    return {
        "uploaded": uploaded,
        "spider": spider_entries,
        "total": len(uploaded) + len(spider_entries),
    }


@app.post("/api/datasets/upload", status_code=201)
async def upload_dataset(
    files: list[UploadFile] = File(...),
    name: str | None = Form(default=None),
):
    """Upload one or more dataset files (CSV, Excel .xlsx, SQLite .sqlite/.db, or .sql dump)."""
    if not files:
        raise HTTPException(status_code=400, detail="Please select at least one file.")

    payloads: list[tuple[str, bytes]] = []
    for upload in files:
        content = await upload.read()
        payloads.append((upload.filename or "dataset.csv", content))

    try:
        result = dataset_manager.upload_files(payloads, dataset_name=name)
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=500, detail=f"Failed to import dataset: {exc}"
        ) from exc


@app.get("/api/datasets/{db_id}/schema")
def get_dataset_schema(db_id: str, preview_rows: int = 5):
    """Return full schema, row counts, foreign keys, and sample rows for any database."""
    capped_preview = max(0, min(preview_rows, 25))
    schema, db_path, source = resolve_database(
        db_id, include_samples=True, preview_rows=capped_preview
    )
    if schema is None or source is None:
        raise HTTPException(status_code=404, detail=f"Database '{db_id}' not found.")

    return {
        "db_id": db_id,
        "source": source,
        "exists_on_disk": bool(db_path and db_path.exists()),
        "schema": schema,
    }


@app.delete("/api/datasets/{db_id}")
def delete_dataset(db_id: str):
    """Delete a user-uploaded dataset."""
    if not db_id.startswith("user_"):
        raise HTTPException(
            status_code=400,
            detail="Built-in SPIDER datasets cannot be deleted.",
        )
    try:
        deleted = dataset_manager.delete_dataset(db_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not deleted:
        raise HTTPException(status_code=404, detail=f"Dataset '{db_id}' not found.")
    return {"deleted": True, "db_id": db_id}


@app.post("/api/sql/execute")
def execute_sql_direct(request: SqlExecuteRequest):
    """Validate and execute a read-only analytical SQL query directly against a selected database."""
    schema, db_path, source = resolve_database(request.database, include_samples=False)
    if schema is None or db_path is None:
        raise HTTPException(
            status_code=404, detail=f"Database '{request.database}' not found."
        )

    exec_result = execute_analytical_sql(
        db_path, request.sql, max_rows=request.max_rows
    )
    if exec_result.error:
        raise HTTPException(status_code=400, detail=exec_result.error)

    return {
        "database": request.database,
        "dataset_source": source,
        "sql": request.sql,
        "columns": exec_result.columns,
        "rows": exec_result.rows or [],
        "row_count": len(exec_result.rows or []),
        "clauses": exec_result.clauses,
        "truncated": exec_result.truncated,
    }


# ---------------------------------------------------------
# Main ClarifySQL Conversational Chat API
# ---------------------------------------------------------

@app.post("/api/chat")
def chat(request: ChatRequest):
    user_message = request.message.strip()
    if not user_message:
        raise HTTPException(status_code=400, detail="Message cannot be empty.")

    # 1. Greeting detection
    normalized_message = re.sub(r"[^\w\s]", "", user_message.lower()).strip()
    normalized_message = re.sub(r"\s+", " ", normalized_message)

    greetings = {
        "hi", "hello", "hey", "hello there", "hey there",
        "good morning", "good afternoon", "good evening",
        "how are you", "thanks", "thank you", "thank you so much",
    }
    if normalized_message in greetings:
        return {
            "stage": "WELCOME",
            "state": "greeting",
            "database": request.database,
            "message": (
                "Hello! Welcome to ClarifySQL. Upload your own CSV/Excel/SQLite dataset "
                "or select a SPIDER database, then ask any analytical question "
                "(filters, GROUP BY, HAVING, JOINs, rankings, CTEs, window functions). "
                "I will clarify ambiguity when needed and execute validated SQL."
            ),
            "reason": None,
            "clarification": None,
            "sql": None,
            "rows": None,
            "columns": [],
            "clauses": [],
            "truncated": False,
            "repaired": False,
            "candidate_databases": [],
        }

    # 2. Explicit dataset selection and switching via chat
    normalized_phrase = normalize_db_phrase(user_message)
    message_words = set(normalized_phrase.split())
    selection_words = {"select", "choose", "use", "switch", "change", "load", "open"}
    dataset_words = {"dataset", "database", "db"}

    if message_words.intersection(selection_words) and message_words.intersection(dataset_words):
        # Search uploaded datasets first, then SPIDER
        for meta in dataset_manager.list_datasets():
            db_id = meta["db_id"]
            display_name = meta.get("display_name", db_id)
            if (
                f" {normalize_db_phrase(db_id)} " in f" {normalized_phrase} "
                or f" {normalize_db_phrase(display_name)} " in f" {normalized_phrase} "
            ):
                return {
                    "stage": "SCHEMA",
                    "state": "database_selected",
                    "database": db_id,
                    "dataset_source": "uploaded",
                    "message": (
                        f"Selected your uploaded dataset '{display_name}' ({db_id}). "
                        "Ask any question about its tables and columns."
                    ),
                    "reason": "Explicit uploaded dataset selection.",
                    "clarification": None,
                    "sql": None,
                    "rows": None,
                    "columns": [],
                    "clauses": [],
                    "truncated": False,
                    "repaired": False,
                    "candidate_databases": [db_id],
                }

        for db in load_spider_tables():
            db_id = db.get("db_id", "")
            norm_id = normalize_db_phrase(db_id)
            if norm_id and f" {norm_id} " in f" {normalized_phrase} ":
                return {
                    "stage": "SCHEMA",
                    "state": "database_selected",
                    "database": db_id,
                    "dataset_source": "spider",
                    "message": (
                        f"The {db_id} dataset has been selected successfully. "
                        "You can now ask a question about this database."
                    ),
                    "reason": "Explicit dataset selection.",
                    "clarification": None,
                    "sql": None,
                    "rows": None,
                    "columns": [],
                    "clauses": [],
                    "truncated": False,
                    "repaired": False,
                    "candidate_databases": [db_id],
                }

        return {
            "stage": "SCHEMA",
            "state": "database_not_found",
            "database": request.database,
            "message": (
                "I couldn't find that dataset among your uploaded datasets or the SPIDER collection. "
                "Pick one from the dataset selector or upload a new dataset."
            ),
            "reason": f"No database ID matched: {normalized_phrase}",
            "clarification": None,
            "sql": None,
            "rows": None,
            "columns": [],
            "clauses": [],
            "truncated": False,
            "repaired": False,
            "candidate_databases": [],
        }

    # 3. Database resolution (locked DB or auto-detect across uploaded + SPIDER)
    selected_schema = None
    selected_db_path = None
    selected_source = None
    selected_db_id = None
    candidate_ids: list[str] = []
    candidate_text = ""

    if request.database:
        selected_schema, selected_db_path, selected_source = resolve_database(
            request.database, include_samples=True
        )
        if selected_schema is not None and selected_db_path is not None:
            selected_db_id = request.database
            candidate_ids = [selected_db_id]
            candidate_text = f"{selected_db_id} ({selected_source}) | locked by user"

    if selected_schema is None:
        candidates = find_candidate_databases(user_message, limit=5)
        if not candidates:
            return {
                "stage": "SCG",
                "state": "unanswerable",
                "database": None,
                "message": (
                    "No databases are loaded yet. Upload your own CSV, Excel, SQLite, or SQL "
                    "dataset using the Upload button, or download the SPIDER dataset."
                ),
                "reason": "No uploaded or SPIDER databases available.",
                "clarification": None,
                "sql": None,
                "rows": None,
                "columns": [],
                "clauses": [],
                "truncated": False,
                "repaired": False,
                "candidate_databases": [],
            }

        top = candidates[0]
        selected_db_id = top["db_id"]
        selected_source = top["source"]
        selected_db_path = top["db_path"]
        # Re-resolve with live sample values for the chosen database.
        selected_schema, selected_db_path, selected_source = resolve_database(
            selected_db_id, include_samples=True
        )
        candidate_ids = [item["db_id"] for item in candidates]
        candidate_text = "\n".join(
            f"{item['db_id']} ({item['source']}) | matched: {', '.join(item['overlap']) or 'none'}"
            for item in candidates
        )

    assert selected_schema is not None and selected_db_id is not None and selected_db_path is not None

    # Resolve friendly display name for natural-language narration
    selected_display_name = selected_db_id
    if selected_source == "uploaded":
        for meta in dataset_manager.list_datasets():
            if meta.get("db_id") == selected_db_id:
                selected_display_name = meta.get("display_name") or selected_db_id
                break

    llm_cfg = LlmConfig.from_env()
    active_model_name = (
        llm_cfg.gemini_model if llm_cfg.provider == "gemini" else llm_cfg.local_model
    )

    # 3b. Conversational Database Overview ("explain this database", "what is in this dataset?")
    if is_database_overview_question(user_message):
        overview = build_database_overview(
            schema=selected_schema,
            db_path=selected_db_path,
            display_name=selected_display_name,
        )
        return {
            "stage": "SCHEMA",
            "state": "overview",
            "database": selected_db_id,
            "dataset_source": selected_source,
            "message": overview["message"],
            "followups": overview["followups"],
            "reason": "Database overview generated from live schema and statistics.",
            "clarification": None,
            "sql": None,
            "rows": None,
            "columns": [],
            "clauses": [],
            "truncated": False,
            "repaired": False,
            "provider": llm_cfg.provider,
            "model": active_model_name,
            "candidate_databases": candidate_ids,
        }

    # 4. Stage 1: Schema-Grounded JID / SCG / BRT Clarification Analysis
    decision = analyze_intent_and_clarification(
        user_message=user_message,
        schema=selected_schema,
        history=request.history,
    )

    if decision.should_clarify and decision.clarification_question:
        return {
            "stage": "CLARIFY",
            "state": "ambiguous",
            "database": selected_db_id,
            "dataset_source": selected_source,
            "message": decision.clarification_question,
            "followups": [],
            "reason": decision.reason,
            "clarification": decision.clarification_question,
            "sql": None,
            "rows": None,
            "columns": [],
            "clauses": [],
            "truncated": False,
            "repaired": False,
            "provider": llm_cfg.provider,
            "model": active_model_name,
            "candidate_databases": candidate_ids,
        }

    # 5. Stage 2: Build official M-Schema & call dedicated SQL model (XiYanSQL-QwenCoder-3B-2504)
    m_schema = build_m_schema_text(selected_schema)
    sql_messages = build_xiyansql_messages(
        m_schema=m_schema,
        question=decision.refined_question,
        evidence=decision.evidence,
        dialect="SQLite",
    )

    try:
        sql, provider_used, model_used = call_sql_model(sql_messages, config=llm_cfg)
    except Exception as exc:
        return {
            "stage": "JID",
            "state": "error",
            "database": selected_db_id,
            "dataset_source": selected_source,
            "message": f"Model inference error ({llm_cfg.provider}): {exc}",
            "reason": str(exc),
            "clarification": None,
            "sql": None,
            "rows": None,
            "columns": [],
            "clauses": [],
            "truncated": False,
            "repaired": False,
            "provider": llm_cfg.provider,
            "model": active_model_name,
            "candidate_databases": candidate_ids,
        }

    state = "answerable"
    reason = decision.reason
    clarification = None

    # 6. Validate & execute SQL (with 1-shot SQLite error self-repair)
    rows: list[dict[str, Any]] | None = None
    columns: list[str] = []
    clauses: list[str] = []
    truncated = False
    repaired = False

    if sql:
        exec_res = execute_analytical_sql(selected_db_path, sql)

        if exec_res.error:
            repair_messages = build_xiyansql_repair_messages(
                m_schema=m_schema,
                question=decision.refined_question,
                failed_sql=sql,
                sql_error=exec_res.error,
                dialect="SQLite",
            )
            try:
                repaired_sql, provider_used, model_used = call_sql_model(
                    repair_messages, config=llm_cfg, temperature=0.0
                )
                if repaired_sql:
                    retry_res = execute_analytical_sql(selected_db_path, repaired_sql)
                    if not retry_res.error:
                        sql = repaired_sql
                        exec_res = retry_res
                        repaired = True
                        reason = f"{reason} (Auto-repaired SQL after SQLite check)".strip()
            except Exception:
                pass

        if exec_res.error:
            state = "unanswerable"
            reason = (
                "The generated SQL could not be executed against the selected database: "
                f"{exec_res.error}"
            )
            sql = None
        else:
            if exec_res.normalized_sql:
                sql = exec_res.normalized_sql
            rows = exec_res.rows
            columns = exec_res.columns
            clauses = exec_res.clauses
            truncated = exec_res.truncated

    # 8. Compose UI stage, natural-language answer, and interactive follow-ups
    followups: list[dict[str, str]] = []
    if state == "ambiguous":
        stage = "CLARIFY"
        message = clarification or "I need one clarification before generating SQL."
    elif state == "unanswerable":
        stage = "SCG"
        message = reason or "This request cannot be answered from the available schema."
        followups = [{"label": "Explain this database", "prompt": "Explain this database"}]
    elif state == "answerable":
        stage = "SQL"
        if rows is None:
            message = "I understood the request, but no database result was produced."
        else:
            narration = narrate_sql_result(
                user_message=user_message,
                sql=sql or "",
                clauses=clauses,
                rows=rows,
                columns=columns,
                schema=selected_schema,
                display_name=selected_display_name,
            )
            message = narration["message"]
            followups = narration["followups"]
    else:
        stage = "JID"
        message = reason or "I could not confidently determine the intent."

    return {
        "stage": stage,
        "state": state,
        "database": selected_db_id,
        "dataset_source": selected_source,
        "message": message,
        "followups": followups,
        "reason": reason,
        "clarification": clarification,
        "sql": sql,
        "rows": rows,
        "columns": columns,
        "clauses": clauses,
        "truncated": truncated,
        "repaired": repaired,
        "provider": provider_used,
        "model": model_used,
        "candidate_databases": candidate_ids,
    }


# ---------------------------------------------------------
# Health, Status & Local Model Switcher
# ---------------------------------------------------------

@app.get("/api/status")
def status():
    llm_health = check_llm_health()
    uploaded = dataset_manager.list_datasets()
    spider_dbs = load_spider_tables()

    return {
        "system": "ClarifySQL",
        "version": "2.0.0",
        "dataset": "Custom Uploads + SPIDER",
        "uploaded_datasets": len(uploaded),
        "spider_datasets": len(spider_dbs),
        "llm": llm_health["model"],
        "model": llm_health["model"],
        "provider": llm_health["provider"],
        "base_url": llm_health.get("base_url"),
        "connected": llm_health["connected"],
        "status": llm_health["status"],
        "detail": llm_health["detail"],
        "supported_clauses": SUPPORTED_CLAUSES,
    }


@app.get("/api/models")
def list_available_models(base_url: str | None = None):
    """Discover available local models (bundled llama.cpp, Ollama, LM Studio, custom URL, GGUFs)."""
    return discover_local_models(extra_base_url=base_url)


@app.post("/api/models/select")
def select_model(request: ModelSelectRequest):
    """Switch the active LLM model/endpoint at runtime without restarting Docker."""
    provider = (request.provider or "local").strip().lower()
    if provider == "gemini":
        cfg = LlmConfig.from_env()
        if not cfg.gemini_api_key:
            raise HTTPException(
                status_code=400,
                detail="GEMINI_API_KEY is not configured in this environment.",
            )
        try:
            saved = save_runtime_llm_override(
                provider="gemini",
                gemini_model=request.model or cfg.gemini_model,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        if not request.model or not request.model.strip():
            raise HTTPException(status_code=400, detail="Model name is required.")
        try:
            saved = save_runtime_llm_override(
                provider=provider,
                local_base_url=request.base_url or LlmConfig.from_env().local_base_url,
                local_model=request.model.strip(),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {
        "selected": saved,
        "health": check_llm_health(),
    }


@app.post("/api/models/reset")
def reset_model():
    """Reset active model selection back to environment defaults."""
    reset_runtime_llm_override()
    return {
        "reset": True,
        "health": check_llm_health(),
    }


# ---------------------------------------------------------
# Categories & Experiment Endpoints (existing PRACTIQ flow)
# ---------------------------------------------------------

@app.get("/api/categories")
def categories():
    output = []
    for name in CATEGORY_SCRIPTS:
        path = LATEST_OUTPUTS.get(name)
        if path is None:
            output.append({"name": name, "generated": False, "count": 0})
            continue
        data = read_jsonl(path)
        output.append({"name": name, "generated": path.exists(), "count": len(data)})
    return output


@app.get("/api/results")
def results(category: str = "Ambiguous SELECT Column"):
    candidates = []
    expected_stem = category.replace(" ", "_").lower()

    web_runs = VSCODE / "web-runs"
    if web_runs.exists():
        for job_dir in web_runs.iterdir():
            if not job_dir.is_dir():
                continue
            for split_name in ("dev", "train", "test"):
                split_dir = job_dir / split_name
                if not split_dir.exists():
                    continue
                for jsonl_file in split_dir.glob("*.jsonl"):
                    if jsonl_file.stem.lower() != expected_stem:
                        continue
                    data = read_jsonl(jsonl_file)
                    if len(data) > 0:
                        candidates.append((jsonl_file.stat().st_mtime, jsonl_file, data))

    fallback_paths = {
        "Ambiguous SELECT Column":
            VSCODE / "output-test3" / "dev" / "Ambiguous_SELECT_Column.jsonl",
        "Ambiguous VALUES Across Columns":
            VSCODE / "output-values-across" / "dev" / "Ambiguous_VALUES_across_Columns.jsonl",
    }
    fallback = fallback_paths.get(category)
    if fallback and fallback.exists():
        data = read_jsonl(fallback)
        if len(data) > 0:
            candidates.append((fallback.stat().st_mtime, fallback, data))

    if not candidates:
        return {"category": category, "count": 0, "results": [], "source": None}

    candidates.sort(key=lambda x: x[0], reverse=True)
    _, selected_path, selected_data = candidates[0]
    return {
        "category": category,
        "count": len(selected_data),
        "results": selected_data,
        "source": str(selected_path),
    }


@app.post("/api/run")
def run_experiment(request: RunRequest):
    if request.category not in CATEGORY_SCRIPTS:
        raise HTTPException(status_code=400, detail=f"Unknown category: {request.category}")

    script = CATEGORY_SCRIPTS[request.category]
    if not script.exists():
        raise HTTPException(status_code=404, detail=f"Python script not found: {script}")

    job_id = uuid.uuid4().hex[:10]
    output_dir = VSCODE / "web-runs" / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    log_file = output_dir / "run.log"

    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")

    command = [
        sys.executable,
        str(script),
        "--spider-data-root-dir",
        str(SPIDER_ROOT),
        "--output-dir",
        str(output_dir),
        "--split",
        request.split,
        "--n2sample",
        str(request.n2sample),
    ]

    log_handle = open(log_file, "w", encoding="utf-8")
    process = subprocess.Popen(
        command,
        cwd=str(ROOT),
        env=env,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
    )

    JOBS[job_id] = {
        "process": process,
        "category": request.category,
        "split": request.split,
        "output_dir": output_dir,
        "log_file": log_file,
        "log_handle": log_handle,
    }

    return {
        "job_id": job_id,
        "status": "running",
        "category": request.category,
        "message": "Experiment started",
    }


@app.get("/api/run/{job_id}")
def run_status(job_id: str):
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    process = job["process"]
    return_code = process.poll()
    status_value = "running"

    if return_code is not None:
        status_value = "completed" if return_code == 0 else "failed"
        try:
            job["log_handle"].close()
        except Exception:
            pass

        if status_value == "completed":
            output_file = (
                job["output_dir"]
                / job["split"]
                / f"{job['category'].replace(' ', '_')}.jsonl"
            )
            if not output_file.exists():
                found = list((job["output_dir"] / job["split"]).glob("*.jsonl"))
                if found:
                    output_file = found[0]
            if output_file.exists():
                LATEST_OUTPUTS[job["category"]] = output_file

    log_text = ""
    if job["log_file"].exists():
        try:
            log_text = job["log_file"].read_text(encoding="utf-8", errors="replace")
        except Exception:
            log_text = ""

    progress_current = None
    progress_total = None
    matches = re.findall(r"(\d+)/(\d+)", log_text)
    if matches:
        progress_current = int(matches[-1][0])
        progress_total = int(matches[-1][1])

    return {
        "job_id": job_id,
        "status": status_value,
        "category": job["category"],
        "return_code": return_code,
        "progress_current": progress_current,
        "progress_total": progress_total,
        "log_tail": log_text[-2000:],
    }


# ---------------------------------------------------------
# Static Frontend Serving (Single-Container / HF Spaces)
# ---------------------------------------------------------

if STATIC_DIR.is_dir() and (STATIC_DIR / "index.html").is_file():
    assets_dir = STATIC_DIR / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/{full_path:path}")
    def serve_frontend(full_path: str):
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="API route not found.")
        candidate = (STATIC_DIR / full_path).resolve()
        try:
            candidate.relative_to(STATIC_DIR.resolve())
            if full_path and candidate.is_file():
                return FileResponse(candidate)
        except ValueError:
            pass
        return FileResponse(STATIC_DIR / "index.html")
