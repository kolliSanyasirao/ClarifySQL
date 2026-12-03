# ==============================================================================
# Single-Container Production Dockerfile for Hugging Face Spaces (Docker SDK)
# Bundles: React Frontend + FastAPI Backend + llama.cpp (Qwen2.5-Coder-3B GGUF)
# Free CPU Space (16 GB RAM, 2 vCPU) runs Qwen2.5-Coder-3B-Instruct cleanly!
# ==============================================================================

# Stage 1: Build React + Vite Frontend (same-origin /api routes)
FROM node:22-alpine AS frontend-builder

WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci

COPY frontend/ ./
ARG VITE_SUPABASE_URL=""
ARG VITE_SUPABASE_PUBLISHABLE_KEY=""
ENV VITE_API_BASE_URL="" \
    VITE_SUPABASE_URL=${VITE_SUPABASE_URL} \
    VITE_SUPABASE_PUBLISHABLE_KEY=${VITE_SUPABASE_PUBLISHABLE_KEY}

RUN npm run build

# Stage 2: Runtime with llama.cpp server + Python FastAPI + Built Frontend
FROM ghcr.io/ggml-org/llama.cpp:server

# Reset base entrypoint (/app/llama-server) so our startup script runs both services
ENTRYPOINT []

USER root

RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 \
      python3-venv \
      python3-pip \
      curl \
      ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=7860 \
    LLM_PROVIDER=local \
    LOCAL_LLM_HF_REPO=mradermacher/XiYanSQL-QwenCoder-3B-2504-GGUF \
    LOCAL_LLM_HF_FILE=XiYanSQL-QwenCoder-3B-2504.Q4_K_M.gguf \
    LOCAL_LLM_MODEL=XiYanSQL-QwenCoder-3B-2504 \
    CLARIFYSQL_STATIC_DIR=/app/frontend/dist \
    CLARIFYSQL_UPLOAD_DIR=/tmp/clarifysql/uploads \
    HF_HOME=/tmp/huggingface \
    XDG_CACHE_HOME=/tmp/cache

WORKDIR /app

COPY backend/requirements.txt /app/backend/requirements.txt
RUN /opt/venv/bin/pip install --no-cache-dir -r /app/backend/requirements.txt

COPY backend /app/backend
COPY scripts /app/scripts
COPY docker/start_hf.sh /app/start_hf.sh
COPY --from=frontend-builder /app/frontend/dist /app/frontend/dist

RUN chmod +x /app/start_hf.sh \
    && (id -u 1000 >/dev/null 2>&1 || useradd -m -u 1000 user) \
    && mkdir -p /tmp/clarifysql/uploads /tmp/huggingface /tmp/cache \
    && chown -R 1000:1000 /app /tmp/clarifysql /tmp/huggingface /tmp/cache

USER 1000

EXPOSE 7860

CMD ["/app/start_hf.sh"]
