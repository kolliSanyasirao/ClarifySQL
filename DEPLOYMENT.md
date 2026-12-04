# ClarifySQL — Deployment & Containerization Guide

ClarifySQL now ships with:
1. **User Dataset Upload** — Upload single or multi-table CSV files, Excel workbooks (`.xlsx`), SQLite databases (`.sqlite` / `.db`), or `.sql` dumps, inspect their schema and sample rows, and query them immediately.
2. **Full Analytical SQL Engine** — Validates and executes all read-only SQLite clauses (`SELECT`, `DISTINCT`, `WHERE`, `GROUP BY`, `HAVING`, `ORDER BY`, `LIMIT/OFFSET`, `INNER/LEFT/CROSS JOIN`, subqueries, `WITH` / `WITH RECURSIVE` CTEs, `UNION`/`INTERSECT`/`EXCEPT`, window functions, aggregates, `CASE WHEN`) with live clause badges and 1-shot SQL self-repair.
3. **Containerized SQL-Trained Small Model (`XiYanSQL-QwenCoder-3B-2504` GGUF via `llama.cpp`, 1.8 GB)** — SFT + GRPO model trained specifically for Text-to-SQL (84.1% Spider, official M-Schema prompting), with optional Gemini API fallback.

---

## Option 1: Local Demo / VPS with Docker Compose (Recommended)

1. Copy the environment template:
   ```bash
   cp .env.example .env
   ```
   *(On an 8 GB Mac/laptop, you can optionally switch `.env` to `Qwen2.5-Coder-1.5B-Instruct` for faster CPU responses and ~1.1 GB RAM usage.)*

2. Start all 3 containers (`llm`, `backend`, `frontend`):
   ```bash
   docker compose up --build
   ```

3. Open the app:
   - **Frontend UI**: http://localhost:3000
   - **Backend API docs**: http://localhost:8000/docs
   - **Local Model Server**: http://localhost:8080/health

   > First startup downloads the GGUF model (~1.8 GB) into the persistent `hf-cache` Docker volume. Subsequent starts boot in seconds.
   >
   > **Using your own local models (Ollama / LM Studio / custom server):** Click the top-right model status badge in http://localhost:3000 to scan and switch to any model running on your host (`http://host.docker.internal:11434/v1` for Ollama or `:1234/v1` for LM Studio) without restarting Docker.

---

## Option 2: Free Cloud Deployment on Hugging Face Spaces (16 GB RAM)

The root [Dockerfile](./Dockerfile) bundles the React UI, FastAPI backend, and `llama.cpp` server into a single container on port `7860`, designed directly for **Hugging Face Spaces (Docker SDK — Free CPU Basic: 2 vCPU, 16 GB RAM)**.

1. Create a new Space on https://huggingface.co/spaces:
   - **SDK**: `Docker` (Blank template)
   - **Hardware**: `CPU basic · 2 vCPU · 16 GB` (Free)
2. Push this repository to your Hugging Face Space Git remote (or connect GitHub):
   ```bash
   git remote add hf https://huggingface.co/spaces/<your-username>/<your-space-name>
   git push hf main
   ```
3. *(Optional)* In your Space **Settings → Variables and secrets**, customize:
   - `LOCAL_LLM_HF_REPO` / `LOCAL_LLM_HF_FILE` / `LOCAL_LLM_MODEL` (defaults to `Qwen2.5-Coder-3B-Instruct`)
   - `LLM_PROVIDER=auto` and secret `GEMINI_API_KEY` if you want Gemini fallback while the local model warms up
   - `VITE_SUPABASE_URL` / `VITE_SUPABASE_PUBLISHABLE_KEY` if you want login enabled (leave unset for open demo access)

---

## Option 3: Local Development (Without Docker)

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
