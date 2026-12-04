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

3. **Containerized ~1.8 GB SQL-Trained Model (`XiYanSQL-QwenCoder-3B-2504`) + Local Model Switcher**
   - Runs **`mradermacher/XiYanSQL-QwenCoder-3B-2504-GGUF`** (`Q4_K_M`, **1.80 GB**) inside a `llama.cpp` container using **official M-Schema formatting** (84.1% Spider / 55.1% BIRD accuracy — zero paid API needed).
   - **Interactive Conversational UX**: Explains the database in plain English (*"explain this database"*), narrates SQL results with dataset context and percentages, provides **clickable next-step follow-up buttons** (e.g., *"List all details of these 18 people"*, *"Group by Branch_Stream"*), and remembers filter context when you simply reply `"yes"`.
   - **Built-in Local Model Switcher**: Click the top-right model status badge anytime to auto-discover and switch between the bundled Docker model, host **Ollama** (`:11434`), **LM Studio** (`:1234`), or any custom local OpenAI-compatible server without restarting Docker.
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

### 3. Interactive Follow-Ups, Inspect, Edit, and Export Results
- Ask **"explain this database"** anytime for a plain-English summary (tables, row counts, top categories, numeric min/avg/max) with starter exploration buttons.
- Every query reply explains the answer in plain English and offers **clickable `→` follow-up pills** (e.g., *"List all details of these 18 people"*, *"Group these 18 people by Branch_Stream"*). You can click a pill or simply reply **"yes"** / **"list them"**.
- Expand **View SQL query** inside chat, or inspect the right-hand **Query Analysis** panel for pipeline stages (**JID → SCG → POLICY → BRT → SQL**), **SQL Clause Badges**, **Copy**, **Edit & Run**, and **↓ CSV** export.

---

## Switching to Your Own Local Models

You can switch ClarifySQL to any local model you already have installed — no code changes required.

### Option 1: Switch Directly Inside the UI (Instant, No Restart)
1. Click the **model status badge** in the top-right corner (e.g., **`XiYanSQL-QwenCoder-3B-2504 · Ready ▾`**).
2. ClarifySQL automatically scans and lists reachable local models from:
   - The bundled Docker `llama.cpp` server (`http://llm:8080/v1`)
   - **Ollama** running on your machine (`http://host.docker.internal:11434/v1`)
   - **LM Studio** running on your machine (`http://host.docker.internal:1234/v1`)
3. Click **Use Model** on any detected model, or enter any custom OpenAI-compatible server URL + click **Scan URL** / **Connect**.
4. Your selection is saved across restarts (`data/llm_settings.json`). Click **Reset Default** anytime to switch back to `XiYanSQL-QwenCoder-3B-2504`.

### Option 2: Switch the Bundled Docker GGUF Model (`.env`)
Edit `.env` to download and run any Hugging Face GGUF model inside the `llm` container:
```env
LOCAL_LLM_HF_REPO=Qwen/Qwen2.5-Coder-1.5B-Instruct-GGUF
LOCAL_LLM_HF_FILE=qwen2.5-coder-1.5b-instruct-q4_k_m.gguf
LOCAL_LLM_MODEL=Qwen2.5-Coder-1.5B-Instruct
```
Then apply:
```bash
docker compose up -d llm backend
```

### Option 3: Use a Pre-Downloaded `.gguf` File from Disk
Place your `.gguf` file in a local `models/` folder, mount `./models:/models:ro` on the `llm` service in `docker-compose.yml`, and replace `--hf-repo` / `--hf-file` with `--model /models/<your-model>.gguf`.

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
| `POST` | `/api/chat` | Conversational overview, clarification, M-Schema SQL generation, narration & follow-ups |
| `POST` | `/api/sql/execute` | Validates and executes a read-only analytical SQL query directly |
| `GET` | `/api/models` | Auto-discovers available local models (Docker `llama.cpp`, Ollama, LM Studio, custom URL) |
| `POST` | `/api/models/select` | Switches active model/endpoint at runtime (persisted across restarts) |
| `POST` | `/api/models/reset` | Resets active model back to `.env` default (`XiYanSQL-QwenCoder-3B-2504`) |

---

## Project Structure

```text
ClarifySQL/
├── backend/
│   ├── app.py                   # FastAPI server, routes, and static SPA serving
│   ├── dataset_manager.py       # CSV/XLSX/SQLite/SQL upload & schema introspection
│   ├── clarification_engine.py  # Schema-grounded JID/SCG/BRT + official M-Schema
│   ├── response_narrator.py     # Plain-English DB overview, result narrator & follow-ups
│   ├── sql_engine.py            # Full-clause analytical SQL validator & read-only executor
│   ├── llm_client.py            # llama.cpp/Ollama/LM Studio client, model discovery & repair
│   └── requirements.txt         # Lean backend production dependencies
├── frontend/
│   └── src/
│       ├── App.jsx              # Workspace UI, interactive SQL chat & result table
│       └── components/          # DatasetsManager, ModelSwitcherModal, AuthGate, Login, Signup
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
