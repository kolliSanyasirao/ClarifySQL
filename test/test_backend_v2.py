"""Comprehensive unit and API tests for ClarifySQL v2:
- Custom dataset uploads (CSV single/multi, Excel .xlsx, SQLite, .sql dump)
- Full analytical read-only SQL clauses (WHERE, GROUP BY, HAVING, JOIN, CTE, WINDOW, etc.)
- Read-only / injection guardrails
- Local small LLM JSON parsing, chat flow, and 1-shot SQL self-repair
"""

from __future__ import annotations

import io
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

import backend.app as app_module
from backend.clarification_engine import (
    analyze_intent_and_clarification,
    build_m_schema_text,
)
from backend.dataset_manager import DatasetManager
from backend.llm_client import extract_json_response, extract_sql_from_response
from backend.sql_engine import execute_analytical_sql, validate_analytical_sql


@pytest.fixture()
def isolated_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    manager = DatasetManager(upload_dir=tmp_path / "uploads")
    monkeypatch.setattr(app_module, "dataset_manager", manager)
    return TestClient(app_module.app), manager


def _make_xlsx_bytes() -> bytes:
    wb = Workbook()
    ws1 = wb.active
    ws1.title = "Departments"
    ws1.append(["dept_id", "dept_name", "location"])
    ws1.append([1, "Engineering", "Bengaluru"])
    ws1.append([2, "Sales", "Mumbai"])
    ws1.append([3, "Research", "Hyderabad"])

    ws2 = wb.create_sheet("Employees")
    ws2.append(["emp_id", "name", "dept_id", "salary", "zip_code"])
    ws2.append([101, "Aarav", 1, 120000, "056001"])
    ws2.append([102, "Diya", 1, 135000, "056002"])
    ws2.append([103, "Kabir", 2, 85000, "400001"])
    ws2.append([104, "Meera", 2, 95000, "400002"])
    ws2.append([105, "Rohan", 3, 110000, "500001"])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _make_sqlite_bytes(tmp_path: Path) -> bytes:
    db_file = tmp_path / "sample_source.sqlite"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT, price REAL)")
    conn.executemany(
        "INSERT INTO products VALUES (?, ?, ?)",
        [(1, "Laptop", 999.5), (2, "Mouse", 25.0), (3, "Monitor", 320.0)],
    )
    conn.commit()
    conn.close()
    return db_file.read_bytes()


def test_upload_multi_csv_and_query_all_sql_clauses(isolated_client):
    client, _ = isolated_client

    customers_csv = (
        "customer_id,name,region,zip_code\n"
        "1,Alice,North,01234\n"
        "2,Bob,South,02345\n"
        "3,Charlie,North,03456\n"
        "4,Diana,East,04567\n"
    ).encode("utf-8")

    orders_csv = (
        "order_id,customer_id,category,amount,status\n"
        "10,1,Electronics,500.50,shipped\n"
        "11,1,Books,45.00,shipped\n"
        "12,2,Electronics,800.00,pending\n"
        "13,3,Electronics,300.00,shipped\n"
        "14,3,Home,150.00,cancelled\n"
    ).encode("utf-8")

    resp = client.post(
        "/api/datasets/upload",
        data={"name": "Retail Demo"},
        files=[
            ("files", ("customers.csv", customers_csv, "text/csv")),
            ("files", ("orders.csv", orders_csv, "text/csv")),
        ],
    )
    assert resp.status_code == 201, resp.text
    payload = resp.json()
    db_id = payload["db_id"]
    assert db_id == "user_retail_demo"
    assert set(payload["tables"]) == {"customers", "orders"}
    assert payload["total_rows"] == 9

    # Verify leading-zero ZIP was preserved as TEXT
    schema_resp = client.get(f"/api/datasets/{db_id}/schema")
    assert schema_resp.status_code == 200
    zip_col = next(
        c for c in schema_resp.json()["schema"]["columns"]
        if c["table"] == "customers" and c["column"] == "zip_code"
    )
    assert zip_col["type"] == "TEXT"

    # 1. WHERE + GROUP BY + HAVING + AGGREGATE + ORDER BY + LIMIT
    r1 = client.post(
        "/api/sql/execute",
        json={
            "database": db_id,
            "sql": (
                'SELECT "category", COUNT(*) AS cnt, SUM("amount") AS total '
                'FROM "orders" '
                'WHERE "status" != \'cancelled\' '
                'GROUP BY "category" '
                'HAVING SUM("amount") > 100 '
                'ORDER BY total DESC LIMIT 5'
            ),
        },
    )
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    assert d1["rows"][0]["category"] == "Electronics"
    assert d1["rows"][0]["cnt"] == 3
    for expected in ("SELECT", "WHERE", "GROUP BY", "HAVING", "AGGREGATE", "ORDER BY", "LIMIT"):
        assert expected in d1["clauses"]

    # 2. LEFT JOIN + COALESCE + CASE WHEN + GROUP BY
    r2 = client.post(
        "/api/sql/execute",
        json={
            "database": db_id,
            "sql": (
                'SELECT c."name", '
                'COALESCE(SUM(o."amount"), 0) AS spend, '
                'CASE WHEN COALESCE(SUM(o."amount"), 0) >= 500 THEN \'VIP\' ELSE \'Standard\' END AS tier '
                'FROM "customers" c '
                'LEFT JOIN "orders" o ON c."customer_id" = o."customer_id" '
                'GROUP BY c."customer_id", c."name" '
                'ORDER BY spend DESC'
            ),
        },
    )
    assert r2.status_code == 200, r2.text
    d2 = r2.json()
    assert len(d2["rows"]) == 4
    assert d2["rows"][0]["name"] == "Bob"
    assert d2["rows"][0]["tier"] == "VIP"
    assert "LEFT JOIN" in d2["clauses"]
    assert "CASE WHEN" in d2["clauses"]

    # 3. CTE (WITH) + WINDOW function (ROW_NUMBER / RANK)
    r3 = client.post(
        "/api/sql/execute",
        json={
            "database": db_id,
            "sql": (
                'WITH regional_orders AS ('
                '  SELECT c."region", o."order_id", o."amount" '
                '  FROM "customers" c INNER JOIN "orders" o ON c."customer_id" = o."customer_id"'
                ') '
                'SELECT "region", "order_id", "amount", '
                'ROW_NUMBER() OVER (PARTITION BY "region" ORDER BY "amount" DESC) AS rn '
                'FROM regional_orders'
            ),
        },
    )
    assert r3.status_code == 200, r3.text
    d3 = r3.json()
    assert "CTE (WITH)" in d3["clauses"]
    assert "WINDOW" in d3["clauses"]
    assert "JOIN" in d3["clauses"]
    assert len(d3["rows"]) == 5

    # 4. Recursive CTE
    r4 = client.post(
        "/api/sql/execute",
        json={
            "database": db_id,
            "sql": (
                "WITH RECURSIVE nums(n) AS ("
                "  SELECT 1 UNION ALL SELECT n + 1 FROM nums WHERE n < 4"
                ") SELECT n FROM nums"
            ),
        },
    )
    assert r4.status_code == 200, r4.text
    d4 = r4.json()
    assert [row["n"] for row in d4["rows"]] == [1, 2, 3, 4]
    assert "RECURSIVE CTE" in d4["clauses"]
    assert "UNION" in d4["clauses"]

    # 5. Subquery + DISTINCT + EXCEPT
    r5 = client.post(
        "/api/sql/execute",
        json={
            "database": db_id,
            "sql": (
                'SELECT DISTINCT "customer_id" FROM "customers" '
                'EXCEPT '
                'SELECT DISTINCT "customer_id" FROM "orders"'
            ),
        },
    )
    assert r5.status_code == 200, r5.text
    d5 = r5.json()
    assert [row["customer_id"] for row in d5["rows"]] == [4]
    assert "DISTINCT" in d5["clauses"]
    assert "EXCEPT" in d5["clauses"]

    # 6. Subquery with IN
    r6 = client.post(
        "/api/sql/execute",
        json={
            "database": db_id,
            "sql": (
                'SELECT "name" FROM "customers" '
                'WHERE "customer_id" IN (SELECT "customer_id" FROM "orders" WHERE "amount" >= 500) '
                'ORDER BY "name" ASC LIMIT 10 OFFSET 0'
            ),
        },
    )
    assert r6.status_code == 200, r6.text
    assert [r["name"] for r in r6.json()["rows"]] == ["Alice", "Bob"]
    assert "SUBQUERY" in r6.json()["clauses"]


def test_upload_xlsx_sqlite_sql_dump_and_delete(isolated_client, tmp_path: Path):
    client, _ = isolated_client

    # Excel (.xlsx) multi-sheet
    xlsx_resp = client.post(
        "/api/datasets/upload",
        data={"name": "Company HR"},
        files=[("files", ("company.xlsx", _make_xlsx_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))],
    )
    assert xlsx_resp.status_code == 201, xlsx_resp.text
    hr_db = xlsx_resp.json()["db_id"]
    assert set(xlsx_resp.json()["tables"]) == {"Departments", "Employees"}

    # SQLite (.sqlite)
    sqlite_resp = client.post(
        "/api/datasets/upload",
        data={"name": "Catalog DB"},
        files=[("files", ("catalog.sqlite", _make_sqlite_bytes(tmp_path), "application/octet-stream"))],
    )
    assert sqlite_resp.status_code == 201, sqlite_resp.text
    assert sqlite_resp.json()["tables"] == ["products"]

    # SQL dump (.sql)
    sql_dump = (
        "CREATE TABLE courses (id INTEGER PRIMARY KEY, title TEXT, credits INTEGER);\n"
        "INSERT INTO courses VALUES (1, 'DBMS', 4), (2, 'NLP', 3);\n"
    ).encode("utf-8")
    dump_resp = client.post(
        "/api/datasets/upload",
        data={"name": "Courses Dump"},
        files=[("files", ("courses.sql", sql_dump, "text/plain"))],
    )
    assert dump_resp.status_code == 201, dump_resp.text
    assert dump_resp.json()["total_rows"] == 2

    # List uploaded databases
    list_resp = client.get("/api/databases")
    assert list_resp.status_code == 200
    assert len(list_resp.json()["uploaded"]) == 3

    # Delete uploaded dataset
    del_resp = client.delete(f"/api/datasets/{hr_db}")
    assert del_resp.status_code == 200
    assert del_resp.json()["deleted"] is True

    # Cannot delete non-uploaded SPIDER id
    bad_del = client.delete("/api/datasets/concert_singer")
    assert bad_del.status_code == 400


def test_upload_rejections():
    with pytest.raises(ValueError, match="Unsupported file format"):
        DatasetManager(Path("/tmp/clarifysql_test_unused")).upload_files(
            [("malware.exe", b"hello")]
        )


def test_sql_read_only_security_guards():
    forbidden_queries = [
        "DROP TABLE orders",
        "DELETE FROM orders WHERE order_id = 1",
        "INSERT INTO orders VALUES (99, 1, 'X', 10, 'ok')",
        "UPDATE orders SET amount = 0",
        "ALTER TABLE orders ADD COLUMN hack TEXT",
        "CREATE TABLE evil (a INT)",
        "PRAGMA table_info(orders)",
        "ATTACH DATABASE '/tmp/x.db' AS x",
        "SELECT 1; DROP TABLE orders;",
    ]
    for q in forbidden_queries:
        norm, _, err = validate_analytical_sql(q)
        assert norm is None and err is not None, f"Should have rejected: {q}"


def test_chat_flow_and_one_shot_sql_self_repair(isolated_client, monkeypatch):
    client, _ = isolated_client

    csv_bytes = (
        "student,dept,gpa\n"
        "Asha,CSE,3.9\n"
        "Bala,CSE,3.5\n"
        "Chitra,ECE,3.8\n"
    ).encode("utf-8")
    up = client.post(
        "/api/datasets/upload",
        data={"name": "Students"},
        files=[("files", ("students.csv", csv_bytes, "text/csv"))],
    )
    assert up.status_code == 201
    db_id = up.json()["db_id"]

    # Simulate first XiYanSQL response producing a bad column ("department"),
    # and the 1-shot repair call fixing it to ("dept").
    calls = []

    def fake_call_sql_model(messages, config=None, temperature=0.05, max_tokens=1024):
        calls.append(messages)
        if len(calls) == 1:
            return (
                'SELECT "department", AVG("gpa") AS avg_gpa FROM "students" GROUP BY "department"',
                "local",
                "XiYanSQL-QwenCoder-3B-2504",
            )
        return (
            'SELECT "dept", ROUND(AVG("gpa"), 2) AS avg_gpa FROM "students" GROUP BY "dept" ORDER BY avg_gpa DESC',
            "local",
            "XiYanSQL-QwenCoder-3B-2504",
        )

    monkeypatch.setattr(app_module, "call_sql_model", fake_call_sql_model)

    chat_resp = client.post(
        "/api/chat",
        json={
            "message": "What is the average GPA by department?",
            "database": db_id,
            "history": [],
        },
    )
    assert chat_resp.status_code == 200, chat_resp.text
    data = chat_resp.json()
    assert len(calls) == 2
    assert data["state"] == "answerable"
    assert data["stage"] == "SQL"
    assert data["repaired"] is True
    assert "GROUP BY" in data["clauses"]
    assert "ORDER BY" in data["clauses"]
    assert data["rows"][0]["dept"] == "ECE"
    assert data["rows"][0]["avg_gpa"] == 3.8


def test_brt_never_loops_clarification_on_total_and_unique(isolated_client, monkeypatch):
    client, _ = isolated_client

    csv_bytes = (
        "Name,Branch_Stream,Overall_CGPA,Phone_no\n"
        "Asha,CSE,9.1,9876543210\n"
        "Asha,CSE,9.1,9876543210\n"
        "Bala,ECE,8.4,9876543211\n"
    ).encode("utf-8")
    up = client.post(
        "/api/datasets/upload",
        data={"name": "DeltaX"},
        files=[("files", ("Sheet3.csv", csv_bytes, "text/csv"))],
    )
    assert up.status_code == 201
    db_id = up.json()["db_id"]
    schema = up.json()["schema"]

    # Check official M-Schema formatting
    m_schema = build_m_schema_text(schema)
    assert "【DB_ID】 user_deltax" in m_schema
    assert "# Table: Sheet3" in m_schema
    assert "(Overall_CGPA:REAL" in m_schema

    # Reproduce exact user scenario: assistant previously asked CLARIFY, user replies "total and also unique"
    history = [
        {"role": "user", "content": "how many applicants are there?"},
        {
            "role": "assistant",
            "stage": "CLARIFY",
            "content": "Are you looking for the total number of applicants (rows) or the number of unique applicants based on the 'Name' column?",
        },
    ]
    decision = analyze_intent_and_clarification("total and also unique", schema, history)
    assert decision.should_clarify is False
    assert decision.used_brt is True
    assert "COUNT(*)" in decision.evidence and "COUNT(DISTINCT" in decision.evidence

    def fake_sql(messages, config=None, temperature=0.05, max_tokens=1024):
        return (
            'SELECT COUNT(*) AS total_applicants, COUNT(DISTINCT "Name") AS unique_applicants FROM "Sheet3"',
            "local",
            "XiYanSQL-QwenCoder-3B-2504",
        )

    monkeypatch.setattr(app_module, "call_sql_model", fake_sql)
    resp = client.post(
        "/api/chat",
        json={
            "message": "total and also unique",
            "database": db_id,
            "history": history,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["stage"] == "SQL"
    assert body["rows"] == [{"total_applicants": 3, "unique_applicants": 2}]


def test_extract_json_and_sql_robustness():
    fenced = '```json\n{"state": "ambiguous", "clarification": "Which column?", "sql": null,}\n```'
    parsed = extract_json_response(fenced)
    assert parsed["state"] == "ambiguous"

    wrapped = 'Sure! Here is the JSON:\n{"state": "answerable", "sql": "SELECT 1"}\nHope this helps.'
    parsed2 = extract_json_response(wrapped)
    assert parsed2["sql"] == "SELECT 1"

    xiyan_out = '```sql\nSELECT "Branch_Stream", AVG("Overall_CGPA") FROM "Sheet3" GROUP BY "Branch_Stream";\n```'
    sql = extract_sql_from_response(xiyan_out)
    assert sql == 'SELECT "Branch_Stream", AVG("Overall_CGPA") FROM "Sheet3" GROUP BY "Branch_Stream"'


def test_double_quoted_string_literals_normalized(isolated_client):
    client, _ = isolated_client

    csv_bytes = (
        "Name,Branch_Stream,Overall_CGPA\n"
        "Sai Teja,CIC,9.1\n"
        "Sainath,CSM,8.2\n"
        "Asha,CSD,8.9\n"
    ).encode("utf-8")
    up = client.post(
        "/api/datasets/upload",
        data={"name": "Quote Test"},
        files=[("files", ("Sheet3.csv", csv_bytes, "text/csv"))],
    )
    assert up.status_code == 201
    db_id = up.json()["db_id"]

    # Double-quoted LIKE pattern (as XiYanSQL sometimes emits)
    r1 = client.post(
        "/api/sql/execute",
        json={
            "database": db_id,
            "sql": 'SELECT COUNT(*) AS cnt FROM Sheet3 WHERE Name LIKE "%sai%"',
        },
    )
    assert r1.status_code == 200, r1.text
    assert r1.json()["rows"] == [{"cnt": 2}]

    # Double-quoted equality & IN string literals
    r2 = client.post(
        "/api/sql/execute",
        json={
            "database": db_id,
            "sql": 'SELECT Name FROM Sheet3 WHERE Branch_Stream IN ("CIC", "CSM") AND Name != "Sainath"',
        },
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["rows"] == [{"Name": "Sai Teja"}]


def test_database_overview_and_interactive_followups(isolated_client, monkeypatch):
    client, _ = isolated_client

    csv_bytes = (
        "Name,Branch_Stream,Overall_CGPA\n"
        "Sai Teja,CIC,9.1\n"
        "Sainath,CSM,8.2\n"
        "Asha,CSD,8.9\n"
        "Kiran,CIC,7.8\n"
    ).encode("utf-8")
    up = client.post(
        "/api/datasets/upload",
        data={"name": "DeltaX"},
        files=[("files", ("Sheet3.csv", csv_bytes, "text/csv"))],
    )
    assert up.status_code == 201
    db_id = up.json()["db_id"]

    # 1. Database overview in plain English (no LLM call needed)
    ov = client.post(
        "/api/chat",
        json={"message": "explain this database", "database": db_id, "history": []},
    )
    assert ov.status_code == 200
    ov_data = ov.json()
    assert ov_data["state"] == "overview"
    assert "DeltaX" in ov_data["message"]
    assert "4 total records" in ov_data["message"]
    assert len(ov_data["followups"]) >= 2

    # 2. Count query -> natural narrative + clickable "List all details of these 2 people"
    def fake_sql(messages, config=None, temperature=0.05, max_tokens=1024):
        prompt_text = messages[0]["content"]
        if "List all details" in prompt_text:
            return (
                "SELECT * FROM Sheet3 WHERE Name LIKE '%sai%'",
                "local",
                "XiYanSQL-QwenCoder-3B-2504",
            )
        return (
            "SELECT COUNT(*) FROM Sheet3 WHERE Name LIKE '%sai%'",
            "local",
            "XiYanSQL-QwenCoder-3B-2504",
        )

    monkeypatch.setattr(app_module, "call_sql_model", fake_sql)

    r1 = client.post(
        "/api/chat",
        json={
            "message": "how many of people name contain sai",
            "database": db_id,
            "history": [],
        },
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert "2 people" in d1["message"]
    assert "50.0%" in d1["message"]
    assert any("List all details of these 2 people" in f["label"] for f in d1["followups"])

    # 3. User replies "yes" -> BRT automatically executes the suggested list query!
    history = [
        {"role": "user", "content": "how many of people name contain sai"},
        {
            "role": "assistant",
            "stage": d1["stage"],
            "content": d1["message"],
            "sql": d1["sql"],
            "followups": d1["followups"],
        },
    ]
    r2 = client.post(
        "/api/chat",
        json={"message": "yes", "database": db_id, "history": history},
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["stage"] == "SQL"
    assert len(d2["rows"]) == 2
    assert {row["Name"] for row in d2["rows"]} == {"Sai Teja", "Sainath"}


def test_local_model_switcher_and_persistence(isolated_client, tmp_path: Path, monkeypatch):
    client, _ = isolated_client
    settings_file = tmp_path / "llm_settings.json"
    monkeypatch.setenv("CLARIFYSQL_LLM_SETTINGS", str(settings_file))

    # Select custom local Ollama model at runtime
    sel = client.post(
        "/api/models/select",
        json={
            "provider": "local",
            "base_url": "http://host.docker.internal:11434/v1",
            "model": "qwen2.5-coder:3b",
        },
    )
    assert sel.status_code == 200, sel.text
    assert sel.json()["selected"]["local_model"] == "qwen2.5-coder:3b"
    assert settings_file.is_file()

    # Reject invalid URL scheme
    bad = client.post(
        "/api/models/select",
        json={"provider": "local", "base_url": "ftp://evil/v1", "model": "foo"},
    )
    assert bad.status_code == 400

    # Reset back to default
    rst = client.post("/api/models/reset")
    assert rst.status_code == 200
    assert rst.json()["reset"] is True
    assert not settings_file.exists()
