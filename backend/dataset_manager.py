"""Dataset upload, conversion, schema introspection, and persistence for ClarifySQL.

Supports uploading:
- Single or multiple CSV files (each file becomes a table in a SQLite database)
- Excel workbooks (.xlsx, each sheet becomes a table)
- Existing SQLite databases (.sqlite, .db, .sqlite3)
- SQL dump scripts (.sql) executed into a fresh SQLite database

Also introspects both uploaded datasets and SPIDER SQLite databases to provide
accurate schema metadata, foreign keys, row counts, and sample cell values.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import shutil
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openpyxl import load_workbook


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_UPLOAD_DIR = Path(
    os.getenv("CLARIFYSQL_UPLOAD_DIR", str(ROOT / "data" / "uploads"))
)
MAX_UPLOAD_BYTES = int(
    os.getenv("CLARIFYSQL_MAX_UPLOAD_MB", "50")
) * 1024 * 1024

ALLOWED_EXTENSIONS = {".csv", ".xlsx", ".sqlite", ".db", ".sqlite3", ".sql"}
FORBIDDEN_SQL_DUMP_PATTERNS = [
    re.compile(r"\bATTACH\s+DATABASE\b", re.IGNORECASE),
    re.compile(r"\bDETACH\s+DATABASE\b", re.IGNORECASE),
    re.compile(r"\bPRAGMA\b", re.IGNORECASE),
    re.compile(r"\bload_extension\s*\(", re.IGNORECASE),
]


def quote_identifier(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def sanitize_identifier(raw: str, fallback: str = "col") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", str(raw or "").strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned:
        cleaned = fallback
    if cleaned[0].isdigit():
        cleaned = f"{fallback}_{cleaned}"
    return cleaned[:64]


def sanitize_db_id(raw: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(raw or "").strip().lower())
    slug = re.sub(r"[_-]+", "_", slug).strip("_-")
    if not slug:
        slug = "dataset"
    return slug[:48]


def validate_db_id(db_id: str) -> str:
    if not db_id or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", db_id):
        raise ValueError("Invalid database identifier.")
    return db_id


def infer_sqlite_type(values: list[str]) -> str:
    """Infer SQLite affinity (INTEGER, REAL, TEXT) from non-empty sample values."""
    non_empty = [v.strip() for v in values if v is not None and str(v).strip() != ""]
    if not non_empty:
        return "TEXT"

    all_int = True
    all_float = True
    for raw in non_empty[:500]:
        # Preserve leading-zero identifiers like ZIP codes ("01234") as TEXT.
        if re.fullmatch(r"[+-]?0\d+", raw):
            return "TEXT"
        try:
            int(raw)
        except ValueError:
            all_int = False
            try:
                val = float(raw)
                if val != val or val in (float("inf"), float("-inf")):
                    all_float = False
                    break
            except ValueError:
                all_float = False
                break

    if all_int:
        return "INTEGER"
    if all_float:
        return "REAL"
    return "TEXT"


def coerce_cell(raw: Any, col_type: str) -> Any:
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return raw
    if isinstance(raw, bool):
        return int(raw)
    text = str(raw).strip()
    if text == "":
        return None
    if col_type == "INTEGER":
        try:
            return int(text)
        except ValueError:
            return text
    if col_type == "REAL":
        try:
            return float(text)
        except ValueError:
            return text
    return text


def _deduplicate_names(names: list[str], prefix: str = "col") -> list[str]:
    seen: dict[str, int] = {}
    result: list[str] = []
    for idx, raw in enumerate(names, start=1):
        base = sanitize_identifier(raw, fallback=f"{prefix}_{idx}")
        key = base.lower()
        if key not in seen:
            seen[key] = 1
            result.append(base)
        else:
            seen[key] += 1
            result.append(f"{base}_{seen[key]}")
    return result


def _decode_text_bytes(raw_bytes: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _insert_tabular_data(
    conn: sqlite3.Connection,
    table_name: str,
    headers: list[str],
    rows: list[list[Any]],
) -> int:
    if not headers:
        raise ValueError(f"Table '{table_name}' has no columns.")

    clean_headers = _deduplicate_names(headers, prefix="col")
    col_count = len(clean_headers)

    normalized_rows: list[list[Any]] = []
    for row in rows:
        if all(cell is None or str(cell).strip() == "" for cell in row):
            continue
        padded = list(row[:col_count]) + [None] * max(0, col_count - len(row))
        normalized_rows.append(padded)

    col_types: list[str] = []
    for col_idx in range(col_count):
        sample_vals = [
            "" if r[col_idx] is None else str(r[col_idx])
            for r in normalized_rows[:500]
        ]
        col_types.append(infer_sqlite_type(sample_vals))

    col_defs = ", ".join(
        f"{quote_identifier(col)} {ctype}"
        for col, ctype in zip(clean_headers, col_types)
    )
    conn.execute(f"CREATE TABLE {quote_identifier(table_name)} ({col_defs})")

    if normalized_rows:
        placeholders = ", ".join("?" for _ in clean_headers)
        insert_sql = (
            f"INSERT INTO {quote_identifier(table_name)} VALUES ({placeholders})"
        )
        coerced_rows = [
            tuple(coerce_cell(row[i], col_types[i]) for i in range(col_count))
            for row in normalized_rows
        ]
        conn.executemany(insert_sql, coerced_rows)

    return len(normalized_rows)


def _ingest_csv_into_conn(
    conn: sqlite3.Connection,
    raw_bytes: bytes,
    table_name: str,
) -> int:
    text = _decode_text_bytes(raw_bytes)
    sample = text[:8192]
    delimiter = ","
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = ","

    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    all_rows = list(reader)
    if not all_rows:
        raise ValueError(f"CSV file for table '{table_name}' is empty.")

    headers = all_rows[0]
    data_rows = all_rows[1:]
    return _insert_tabular_data(conn, table_name, headers, data_rows)


def _ingest_xlsx_into_conn(conn: sqlite3.Connection, raw_bytes: bytes) -> None:
    wb = load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
    try:
        used_names: dict[str, int] = {}
        created_tables = 0
        for sheet_name in wb.sheetnames:
            sheet = wb[sheet_name]
            rows_iter = sheet.iter_rows(values_only=True)
            headers = None
            data_rows: list[list[Any]] = []
            for row in rows_iter:
                row_list = list(row)
                if headers is None:
                    if all(c is None or str(c).strip() == "" for c in row_list):
                        continue
                    headers = [
                        f"col_{i + 1}" if c is None or str(c).strip() == "" else str(c)
                        for i, c in enumerate(row_list)
                    ]
                else:
                    data_rows.append(row_list)

            if not headers:
                continue

            base_table = sanitize_identifier(sheet_name, fallback=f"sheet_{created_tables + 1}")
            key = base_table.lower()
            if key in used_names:
                used_names[key] += 1
                table_name = f"{base_table}_{used_names[key]}"
            else:
                used_names[key] = 1
                table_name = base_table

            _insert_tabular_data(conn, table_name, headers, data_rows)
            created_tables += 1

        if created_tables == 0:
            raise ValueError("Excel workbook contains no readable tables.")
    finally:
        wb.close()


def _ingest_sql_dump_into_conn(conn: sqlite3.Connection, raw_bytes: bytes) -> None:
    sql_text = _decode_text_bytes(raw_bytes)
    if not sql_text.strip():
        raise ValueError("SQL dump file is empty.")

    for pattern in FORBIDDEN_SQL_DUMP_PATTERNS:
        if pattern.search(sql_text):
            raise ValueError(
                "SQL dump contains restricted administrative commands "
                "(ATTACH/DETACH/PRAGMA/load_extension)."
            )

    conn.executescript(sql_text)
    tables = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    ]
    if not tables:
        raise ValueError("SQL dump did not create any tables or views.")


def _validate_sqlite_file(path: Path) -> None:
    with path.open("rb") as f:
        header = f.read(16)
    if header != b"SQLite format 3\x00":
        raise ValueError("Uploaded file is not a valid SQLite 3 database.")

    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
        check = conn.execute("PRAGMA quick_check").fetchone()
        if not check or check[0] != "ok":
            raise ValueError("SQLite database failed integrity check.")
        tables = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        if not tables:
            raise ValueError("SQLite database contains no user tables.")


def introspect_sqlite_schema(
    db_path: Path,
    db_id: str,
    sample_values_per_col: int = 5,
    preview_rows_per_table: int = 5,
) -> dict[str, Any]:
    """Inspect a SQLite database directly for tables, columns, PKs, FKs, row counts, and sample values."""
    if not db_path.exists():
        raise FileNotFoundError(f"Database file not found: {db_path}")

    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
        conn.text_factory = lambda b: b.decode("utf-8", errors="replace")
        conn.execute("PRAGMA query_only = ON")

        table_rows = conn.execute(
            "SELECT name, type FROM sqlite_master "
            "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        ).fetchall()

        tables: list[str] = [r[0] for r in table_rows]
        columns: list[dict[str, Any]] = []
        primary_keys: list[dict[str, str]] = []
        foreign_keys: list[dict[str, str]] = []
        row_counts: dict[str, int] = {}
        sample_values: dict[str, dict[str, list[Any]]] = {}
        preview_rows: dict[str, list[dict[str, Any]]] = {}

        col_global_index = 1
        for table_id, table_name in enumerate(tables):
            q_table = quote_identifier(table_name)
            try:
                count_row = conn.execute(f"SELECT COUNT(*) FROM {q_table}").fetchone()
                row_counts[table_name] = int(count_row[0]) if count_row else 0
            except Exception:
                row_counts[table_name] = 0

            col_info_rows = conn.execute(f"PRAGMA table_info({q_table})").fetchall()
            sample_values[table_name] = {}

            table_col_names: list[str] = []
            for col_info in col_info_rows:
                # cid, name, type, notnull, dflt_value, pk
                col_name = col_info[1]
                col_type = (col_info[2] or "TEXT").upper()
                is_pk = bool(col_info[5])
                table_col_names.append(col_name)

                samples: list[Any] = []
                if sample_values_per_col > 0 and row_counts[table_name] > 0:
                    try:
                        q_col = quote_identifier(col_name)
                        s_rows = conn.execute(
                            f"SELECT DISTINCT {q_col} FROM {q_table} "
                            f"WHERE {q_col} IS NOT NULL LIMIT ?",
                            (sample_values_per_col,),
                        ).fetchall()
                        for (val,) in s_rows:
                            if isinstance(val, bytes):
                                samples.append("<binary>")
                            else:
                                s_val = str(val)
                                samples.append(
                                    s_val[:48] + "..." if len(s_val) > 48 else s_val
                                )
                    except Exception:
                        samples = []

                sample_values[table_name][col_name] = samples
                columns.append(
                    {
                        "index": col_global_index,
                        "table_id": table_id,
                        "table": table_name,
                        "column": col_name,
                        "display_column": col_name.replace("_", " "),
                        "type": col_type,
                        "is_pk": is_pk,
                        "samples": samples,
                    }
                )
                col_global_index += 1

                if is_pk:
                    primary_keys.append({"table": table_name, "column": col_name})

            try:
                fk_rows = conn.execute(f"PRAGMA foreign_key_list({q_table})").fetchall()
                for fk in fk_rows:
                    # id, seq, table, from, to, on_update, on_delete, match
                    to_table = fk[2]
                    from_col = fk[3]
                    to_col = fk[4]
                    if to_table and from_col and to_col:
                        foreign_keys.append(
                            {
                                "from_table": table_name,
                                "from_column": from_col,
                                "to_table": to_table,
                                "to_column": to_col,
                            }
                        )
            except Exception:
                pass

            if preview_rows_per_table > 0 and table_col_names:
                try:
                    p_cur = conn.execute(
                        f"SELECT * FROM {q_table} LIMIT ?",
                        (preview_rows_per_table,),
                    )
                    p_rows = p_cur.fetchall()
                    p_cols = [d[0] for d in (p_cur.description or [])]
                    preview_rows[table_name] = [
                        {
                            k: ("<binary>" if isinstance(v, bytes) else v)
                            for k, v in zip(p_cols, row)
                        }
                        for row in p_rows
                    ]
                except Exception:
                    preview_rows[table_name] = []
            else:
                preview_rows[table_name] = []

        return {
            "db_id": db_id,
            "tables": tables,
            "display_tables": [t.replace("_", " ") for t in tables],
            "columns": columns,
            "primary_keys": primary_keys,
            "foreign_keys": foreign_keys,
            "row_counts": row_counts,
            "sample_values": sample_values,
            "preview_rows": preview_rows,
        }


def enrich_schema_with_samples(
    schema: dict[str, Any],
    db_path: Path,
    sample_values_per_col: int = 5,
) -> dict[str, Any]:
    """Attach live row counts and distinct sample values to a SPIDER schema dict."""
    if not db_path.exists():
        return schema

    try:
        live = introspect_sqlite_schema(
            db_path,
            schema.get("db_id", ""),
            sample_values_per_col=sample_values_per_col,
            preview_rows_per_table=0,
        )
    except Exception:
        return schema

    enriched = dict(schema)
    enriched["row_counts"] = live.get("row_counts", {})
    sample_lookup = live.get("sample_values", {})
    tables = schema.get("tables", [])

    enriched_cols = []
    for col in schema.get("columns", []):
        col_copy = dict(col)
        t_id = col_copy.get("table_id", -1)
        if 0 <= t_id < len(tables):
            t_name = tables[t_id]
            col_copy["table"] = t_name
            col_copy["samples"] = sample_lookup.get(t_name, {}).get(
                col_copy["column"], []
            )
        enriched_cols.append(col_copy)

    enriched["columns"] = enriched_cols
    return enriched


class DatasetManager:
    """Manages user-uploaded datasets persisted as SQLite databases on disk."""

    def __init__(self, upload_dir: Path | None = None):
        self.upload_dir = Path(upload_dir) if upload_dir else DEFAULT_UPLOAD_DIR
        self.upload_dir.mkdir(parents=True, exist_ok=True)

    def _dataset_dir(self, db_id: str) -> Path:
        safe_id = validate_db_id(db_id)
        target = (self.upload_dir / safe_id).resolve()
        root = self.upload_dir.resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise ValueError("Invalid dataset path.") from exc
        return target

    def get_sqlite_path(self, db_id: str) -> Path | None:
        try:
            ds_dir = self._dataset_dir(db_id)
        except ValueError:
            return None
        sqlite_path = ds_dir / f"{db_id}.sqlite"
        return sqlite_path if sqlite_path.is_file() else None

    def exists(self, db_id: str) -> bool:
        return self.get_sqlite_path(db_id) is not None

    def upload_files(
        self,
        files: list[tuple[str, bytes]],
        dataset_name: str | None = None,
    ) -> dict[str, Any]:
        """Convert one or more uploaded files into a persisted SQLite database."""
        if not files:
            raise ValueError("At least one file must be provided.")

        total_bytes = sum(len(content) for _, content in files)
        if total_bytes == 0:
            raise ValueError("Uploaded file(s) are empty.")
        if total_bytes > MAX_UPLOAD_BYTES:
            max_mb = MAX_UPLOAD_BYTES // (1024 * 1024)
            raise ValueError(f"Upload exceeds maximum allowed size of {max_mb} MB.")

        extensions = [Path(name).suffix.lower() for name, _ in files]
        for ext in extensions:
            if ext not in ALLOWED_EXTENSIONS:
                raise ValueError(
                    f"Unsupported file format '{ext}'. Supported formats: "
                    "CSV (.csv), Excel (.xlsx), SQLite (.sqlite/.db/.sqlite3), SQL dump (.sql)."
                )

        if len(files) > 1 and any(ext != ".csv" for ext in extensions):
            raise ValueError(
                "Multiple-file upload is only supported when all files are CSV tables."
            )

        first_stem = Path(files[0][0]).stem
        display_name = (dataset_name or first_stem or "custom_dataset").strip()
        base_id = sanitize_db_id(display_name)
        db_id = f"user_{base_id}"
        if self.exists(db_id):
            db_id = f"user_{base_id}_{uuid.uuid4().hex[:6]}"

        ds_dir = self._dataset_dir(db_id)
        sqlite_path = ds_dir / f"{db_id}.sqlite"

        with tempfile.TemporaryDirectory(prefix="clarifysql-upload-") as tmp_dir:
            tmp_sqlite = Path(tmp_dir) / f"{db_id}.sqlite"
            primary_ext = extensions[0]

            if primary_ext in {".sqlite", ".db", ".sqlite3"}:
                tmp_sqlite.write_bytes(files[0][1])
                _validate_sqlite_file(tmp_sqlite)
                source_format = "sqlite"
            else:
                conn = sqlite3.connect(str(tmp_sqlite))
                try:
                    if primary_ext == ".csv":
                        used_tables: dict[str, int] = {}
                        for idx, (fname, raw_bytes) in enumerate(files, start=1):
                            base_t = sanitize_identifier(
                                Path(fname).stem, fallback=f"table_{idx}"
                            )
                            key = base_t.lower()
                            if key in used_tables:
                                used_tables[key] += 1
                                table_name = f"{base_t}_{used_tables[key]}"
                            else:
                                used_tables[key] = 1
                                table_name = base_t
                            _ingest_csv_into_conn(conn, raw_bytes, table_name)
                        source_format = "csv"
                    elif primary_ext == ".xlsx":
                        _ingest_xlsx_into_conn(conn, files[0][1])
                        source_format = "xlsx"
                    elif primary_ext == ".sql":
                        _ingest_sql_dump_into_conn(conn, files[0][1])
                        source_format = "sql"
                    else:
                        raise ValueError(f"Unsupported format: {primary_ext}")
                    conn.commit()
                finally:
                    conn.close()

            ds_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(tmp_sqlite), str(sqlite_path))

        schema = introspect_sqlite_schema(
            sqlite_path,
            db_id,
            sample_values_per_col=5,
            preview_rows_per_table=5,
        )

        metadata = {
            "db_id": db_id,
            "display_name": display_name,
            "source": "uploaded",
            "format": source_format,
            "original_files": [name for name, _ in files],
            "file_size_bytes": sqlite_path.stat().st_size,
            "table_count": len(schema["tables"]),
            "total_rows": sum(schema["row_counts"].values()),
            "tables": schema["tables"],
            "row_counts": schema["row_counts"],
            "created_at": datetime.now(timezone.utc).isoformat(),
        }

        meta_path = ds_dir / "metadata.json"
        meta_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")

        return {
            **metadata,
            "schema": schema,
        }

    def list_datasets(self) -> list[dict[str, Any]]:
        datasets: list[dict[str, Any]] = []
        if not self.upload_dir.exists():
            return datasets

        for ds_dir in sorted(self.upload_dir.iterdir()):
            if not ds_dir.is_dir():
                continue
            db_id = ds_dir.name
            sqlite_path = ds_dir / f"{db_id}.sqlite"
            if not sqlite_path.is_file():
                continue

            meta_path = ds_dir / "metadata.json"
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    datasets.append(meta)
                    continue
                except Exception:
                    pass

            try:
                schema = introspect_sqlite_schema(
                    sqlite_path, db_id, sample_values_per_col=0, preview_rows_per_table=0
                )
                datasets.append(
                    {
                        "db_id": db_id,
                        "display_name": db_id,
                        "source": "uploaded",
                        "format": "sqlite",
                        "file_size_bytes": sqlite_path.stat().st_size,
                        "table_count": len(schema["tables"]),
                        "total_rows": sum(schema["row_counts"].values()),
                        "tables": schema["tables"],
                        "row_counts": schema["row_counts"],
                        "created_at": datetime.fromtimestamp(
                            sqlite_path.stat().st_mtime, tz=timezone.utc
                        ).isoformat(),
                    }
                )
            except Exception:
                continue

        datasets.sort(key=lambda item: item.get("created_at", ""), reverse=True)
        return datasets

    def get_schema(self, db_id: str, preview_rows: int = 5) -> dict[str, Any] | None:
        sqlite_path = self.get_sqlite_path(db_id)
        if not sqlite_path:
            return None
        return introspect_sqlite_schema(
            sqlite_path,
            db_id,
            sample_values_per_col=5,
            preview_rows_per_table=preview_rows,
        )

    def delete_dataset(self, db_id: str) -> bool:
        ds_dir = self._dataset_dir(db_id)
        if not ds_dir.exists():
            return False
        shutil.rmtree(ds_dir)
        return True
