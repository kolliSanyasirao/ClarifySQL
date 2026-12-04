#!/usr/bin/env bash
set -euo pipefail

export PORT="${PORT:-7860}"
export LLM_PORT="${LLM_PORT:-8080}"
export LLM_PROVIDER="${LLM_PROVIDER:-local}"
export LOCAL_LLM_BASE_URL="${LOCAL_LLM_BASE_URL:-http://127.0.0.1:${LLM_PORT}/v1}"
export LOCAL_LLM_HF_REPO="${LOCAL_LLM_HF_REPO:-mradermacher/XiYanSQL-QwenCoder-3B-2504-GGUF}"
export LOCAL_LLM_HF_FILE="${LOCAL_LLM_HF_FILE:-XiYanSQL-QwenCoder-3B-2504.Q4_K_M.gguf}"
export LOCAL_LLM_MODEL="${LOCAL_LLM_MODEL:-XiYanSQL-QwenCoder-3B-2504}"
export LLM_CTX_SIZE="${LLM_CTX_SIZE:-4096}"
export LLM_THREADS="${LLM_THREADS:-$(nproc 2>/dev/null || echo 2)}"
export CLARIFYSQL_UPLOAD_DIR="${CLARIFYSQL_UPLOAD_DIR:-/tmp/clarifysql/uploads}"
export CLARIFYSQL_STATIC_DIR="${CLARIFYSQL_STATIC_DIR:-/app/frontend/dist}"
export HF_HOME="${HF_HOME:-/tmp/huggingface}"
export XDG_CACHE_HOME="${XDG_CACHE_HOME:-/tmp/cache}"

mkdir -p "${CLARIFYSQL_UPLOAD_DIR}" "${HF_HOME}" "${XDG_CACHE_HOME}"

LLAMA_PID=""
cleanup() {
  if [ -n "${LLAMA_PID}" ]; then
    kill "${LLAMA_PID}" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

if [ "${LLM_PROVIDER}" != "gemini" ]; then
  echo "[ClarifySQL] Starting local llama-server (${LOCAL_LLM_HF_REPO} / ${LOCAL_LLM_HF_FILE}) on 127.0.0.1:${LLM_PORT}..."
  /app/llama-server \
    --hf-repo "${LOCAL_LLM_HF_REPO}" \
    --hf-file "${LOCAL_LLM_HF_FILE}" \
    --alias "${LOCAL_LLM_MODEL}" \
    --host 127.0.0.1 \
    --port "${LLM_PORT}" \
    --ctx-size "${LLM_CTX_SIZE}" \
    --threads "${LLM_THREADS}" \
    --parallel 1 &
  LLAMA_PID=$!
fi

echo "[ClarifySQL] Starting FastAPI + React UI on 0.0.0.0:${PORT}..."
exec /opt/venv/bin/uvicorn backend.app:app --host 0.0.0.0 --port "${PORT}"
