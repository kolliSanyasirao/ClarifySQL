# ClarifySQL — Adaptive Schema-Grounded Conversational Text-to-SQL Engine

ClarifySQL is a conversational Text-to-SQL platform that inspects real SQLite schemas, catches ambiguous requests with targeted clarifications, and generates validated analytical SQL using a **containerized ~1.8 GB SQL-trained model (`XiYanSQL-QwenCoder-3B-2504`)**.

---

## Key Features

1. **Upload Your Own Datasets**
   - Upload **CSV** (single file or multiple CSVs imported together as related tables in one database), **Excel (`.xlsx`)** (each worksheet becomes a table), **SQLite (`.sqlite`, `.db`, `.sqlite3`)**, or **SQL dumps (`.sql`)**.
   - Automatic schema introspection infers column types (`INTEGER`, `REAL`, `TEXT` — preserving leading-zero codes), extracts primary/foreign keys, counts rows, and samples cell values so filters match actual records.
   - Built-in **Datasets** tab to upload, browse schemas, preview sample rows, delete uploads, and launch directly into SQL chat.

2. **Full Analytical SQL Clause Support**
   - Validates and safely executes all read-only analytical SQLite clauses:
     - `SELECT`, `SELECT DISTINCT`
     - `WHERE` (`=`, `!=`, `<`, `>`, `BETWEEN`, `IN`, `LIKE`, `IS NULL`, `AND` / `OR` / `NOT`)
     - `GROUP BY`, `HAVING`
     - `ORDER BY` (`ASC` / `DESC`), `LIMIT` / `OFFSET`
     - `INNER JOIN`, `LEFT JOIN`, `CROSS JOIN`, and self-joins
     - Subqueries (`IN`, `EXISTS`, scalar, derived tables)
     - CTEs (`WITH` and `WITH RECURSIVE`)
     - Set operations (`UNION`, `UNION ALL`, `INTERSECT`, `EXCEPT`)
     - Window functions (`ROW_NUMBER()`, `RANK()`, `DENSE_RANK()`, `LAG()`, `LEAD()`, `OVER (PARTITION BY ... ORDER BY ...)`)
     - Aggregates (`COUNT`, `SUM`, `AVG`, `MIN`, `MAX`, `GROUP_CONCAT`) and `CASE WHEN` / `COALESCE`
   - Enforces read-only safety via `sqlglot` AST validation, SQLite read-only URI mode, `PRAGMA query_only = ON`, disabled double-quoted string fallback (`SQLITE_DBCONFIG_DQS_DML`), and a 5-second query timeout.
   - Displays **SQL Clause Badges**, runs **1-shot automatic SQL self-repair** on SQLite errors, and supports inline **Edit & Run SQL**, **Copy SQL**, and **CSV export**.

3. **Containerized ~1.8 GB SQL-Trained Model (`XiYanSQL-QwenCoder-3B-2504`)**
   - Runs **`mradermacher/XiYanSQL-QwenCoder-3B-2504-GGUF`** (`Q4_K_M`, **1.80 GB**) inside a `llama.cpp` container using **official M-Schema formatting** (84.1% Spider / 55.1% BIRD accuracy — zero paid API needed).
   - Paired with a deterministic schema-grounded **JID / SCG / BRT clarification engine** that asks concrete schema-aware clarifications when a question is vague and never loops after you answer.
   - Ready for both **local/VPS Docker Compose** and **free 16 GB RAM Hugging Face Spaces** deployment (plus optional Gemini API fallback via `.env`).

---

## Architecture

```text
Browser (React + Vite UI)
   │  http://localhost:3000
   ▼
Nginx Reverse Proxy (frontend container)
   │  /api/*  ──►  http://backend:8000
   ▼
FastAPI Backend (backend container)
   ├── Dataset Manager        (CSV / XLSX / SQLite / SQL ──► persisted SQLite DBs)
   ├── Clarification Engine   (Schema-grounded JID / SCG / BRT + official M-Schema)
   ├── Analytical SQL Engine  (sqlglot validator + read-only SQLite executor)
   └── LLM Client             (XiYanSQL M-Schema prompting + 1-shot SQL self-repair)
          │  OpenAI-compatible /v1/chat/completions
          ▼
llama.cpp Server (llm container — XiYanSQL-QwenCoder-3B-2504 GGUF, 1.8 GB)
```

---

## Quick Start (Docker Compose — Recommended)

### Prerequisites
- [Docker Desktop](https://www.docker.com/products/docker-desktop/) installed and **running**.

### Step 1: Clone & Configure Environment
```bash
git clone https://github.com/kolliSanyasirao/ClarifySQL.git
cd ClarifySQL
cp .env.example .env
```

### Step 2: Build & Start All 3 Containers
```bash
docker compose up -d --build
```

### Step 3: Wait for First-Time Model Download & Open the App
- **Web App:** http://localhost:3000
- **API Docs (Swagger):** http://localhost:8000/docs
- **Local LLM Health:** http://localhost:8080/health

On the first run, the `llm` container downloads **`XiYanSQL-QwenCoder-3B-2504.Q4_K_M.gguf` (1.80 GB)** into the persistent Docker volume (`hf-cache`).
- While downloading, the top-right status badge displays an amber dot: **`XiYanSQL-QwenCoder-3B-2504 · Loading Model`**.
- Once loaded, it flips automatically to a green dot: **`XiYanSQL-QwenCoder-3B-2504 · Ready`**.
- All future restarts use the cached volume and boot in seconds.

### Useful Docker Commands
```bash
# Check container health
docker compose ps

# Watch model download / inference logs
docker compose logs -f llm

# Check downloaded model size
docker compose exec llm du -sh /root/.cache/huggingface/hub/

# Stop containers (keeps uploaded datasets & cached model)
docker compose down
```

---

## How to Use ClarifySQL

### 1. Upload Your Dataset
1. Open **http://localhost:3000** and click **Datasets** in the sidebar (or **Upload Dataset** on the Dashboard).
2. Drag and drop or browse for your file(s):
   - **Single `.csv`** → creates a 1-table SQLite database.
   - **Multiple `.csv` files** (select all at once) → imports each CSV as a table in the same database for multi-table `JOIN` queries.
   - **Excel `.xlsx`** → imports each non-empty sheet as its own table.
   - **SQLite `.sqlite` / `.db`** or **`.sql` dump** → imports directly.
3. Optionally enter a dataset name and click **Import Dataset →**.
4. Click **Schema** to inspect columns, types, keys, and sample rows, then click **Query →** to open it in the SQL Chat workspace.

### 2. Ask Natural-Language Questions (Example Prompts)
Select your dataset from **Target Dataset** in **Run Experiment** and try prompts like:

| Query Type | Example Prompt | Clauses Used |
|---|---|---|
| **Total + Distinct** | *"Show total number of applicants and unique applicants by Name"* | `SELECT`, `DISTINCT`, `AGGREGATE` |
| **Group By + Having + Order** | *"Count applicants and show average Overall_CGPA grouped by Branch_Stream having at least 5 applicants, ordered by average CGPA highest first"* | `SELECT`, `GROUP BY`, `HAVING`, `AGGREGATE`, `ORDER BY` |
| **Filter + Top N** | *"List top 5 students with Overall_CGPA greater than 8.5 ordered by Overall_CGPA descending"* | `SELECT`, `WHERE`, `ORDER BY`, `LIMIT` |
| **Window Function** | *"Rank students within each Branch_Stream by Overall_CGPA descending and show first 10 rows"* | `SELECT`, `WINDOW`, `ORDER BY`, `LIMIT` |
| **Multi-Table Join** | *"Show total shipped order amount by customer region using a join, ordered highest first"* | `SELECT`, `JOIN`, `WHERE`, `GROUP BY`, `AGGREGATE`, `ORDER BY` |
| **Clarification → Follow-up** | Turn 1: *"Show me the student details"* → Turn 2: *"Name, Branch_Stream and Overall_CGPA for top 5 highest CGPA"* | `CLARIFY` → `BRT` → `SQL` |

### 3. Inspect, Edit, and Export Results
- The **Query Analysis** panel shows each stage (**JID → SCG → POLICY → BRT → SQL**), detected **SQL Clause Badges**, the validated SQL query, and a scrollable results table.
- Click **Copy** to copy SQL, **Edit & Run** to tweak and execute any read-only SQL query directly, or **↓ CSV** to export query results.

---

## Deploying to Production (No Model Needed on Users' Laptops)

In production, the containerized model runs **only on your cloud server** — professors, teammates, and users simply open a public HTTPS link in their browser.

### Option A: Hugging Face Spaces (Free · 2 vCPU · 16 GB RAM)
The root [Dockerfile](./Dockerfile) packages the React UI, FastAPI backend, and `llama.cpp` server into a single container on port `7860`:

1. Create a new Space at https://huggingface.co/spaces with **SDK: Docker** and **Hardware: CPU basic (16 GB RAM, Free)**.
2. Add the HF Spaces header to your Space `README.md`:
   ```yaml
   ---
   title: ClarifySQL
   sdk: docker
   app_port: 7860
   ---
   ```
3. Push this repository to your Space remote:
   ```bash
   git remote add hf https://huggingface.co/spaces/<your-username>/<your-space-name>
   git push hf main
   ```

### Option B: Cloud VPS / VM or Optional Gemini Fallback
- On any 4 GB+ RAM VPS (Railway, Fly.io, DigitalOcean, EC2), run `docker compose up -d --build`.
- On low-RAM free tiers (e.g., Render 512 MB), set `LLM_PROVIDER=gemini` and `GEMINI_API_KEY=<key>` in environment variables.
- See [DEPLOYMENT.md](./DEPLOYMENT.md) for full details and environment options.

---

## Local Development (Without Docker)

```bash
# Backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r backend/requirements.txt
uvicorn backend.app:app --reload --port 8000

# Frontend (separate terminal)
cd frontend
npm install
npm run dev
```

Run automated tests:
```bash
.venv/bin/python -m pytest -v test/test_backend_v2.py
```

*(Optional)* Download the SPIDER benchmark databases:
```bash
python3 scripts/download_spider.py
```

---

## API Reference

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/api/status` | Live model readiness, active model/provider, dataset counts, supported clauses |
| `GET` | `/api/databases` | Lists all user-uploaded datasets and SPIDER benchmark databases |
| `POST` | `/api/datasets/upload` | Uploads CSV (single/multi), `.xlsx`, `.sqlite`/`.db`, or `.sql` dataset |
| `GET` | `/api/datasets/{db_id}/schema` | Full schema, inferred types, PKs, FKs, row counts, and sample preview rows |
| `DELETE` | `/api/datasets/{db_id}` | Deletes a user-uploaded dataset |
| `POST` | `/api/chat` | Conversational clarification + M-Schema SQL generation + safe execution |
| `POST` | `/api/sql/execute` | Validates and executes a read-only analytical SQL query directly |

---

## Project Structure

```text
ClarifySQL/
├── backend/
│   ├── app.py                   # FastAPI server, routes, and static SPA serving
│   ├── dataset_manager.py       # CSV/XLSX/SQLite/SQL upload & schema introspection
│   ├── clarification_engine.py  # Schema-grounded JID/SCG/BRT + official M-Schema
│   ├── sql_engine.py            # Full-clause analytical SQL validator & read-only executor
│   ├── llm_client.py            # llama.cpp XiYanSQL client + 1-shot SQL self-repair
│   └── requirements.txt         # Lean backend production dependencies
├── frontend/
│   └── src/
│       ├── App.jsx              # Workspace UI, live model status, SQL chat & table
│       └── components/          # DatasetsManager, AuthGate, Login, Signup, SplashScreen
├── docker/
│   ├── nginx.conf               # Nginx reverse proxy (55 MB upload limit, 180s timeout)
│   └── start_hf.sh              # Single-container launcher (llama-server + uvicorn)
├── scripts/
│   └── download_spider.py       # Optional SPIDER dataset downloader
├── test/
│   └── test_backend_v2.py       # Unit & API tests (uploads, all SQL clauses, BRT, repair)
├── Dockerfile                   # Single-container image for Hugging Face Spaces
├── Dockerfile.backend           # FastAPI backend image for Docker Compose
├── Dockerfile.frontend          # React + Nginx image for Docker Compose
├── docker-compose.yml           # 3-container stack (llm + backend + frontend)
├── .env.example                 # Configuration template
└── DEPLOYMENT.md                # Detailed deployment guide
```
