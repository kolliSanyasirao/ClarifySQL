"""LLM client for ClarifySQL supporting XiYanSQL-QwenCoder-3B-2504 (dedicated ~1.8 GB SQL model)
via containerized llama.cpp server, plus optional general-instruct / Gemini fallback.

Uses official M-Schema prompting for dedicated Text-to-SQL models (84.1% Spider / 55.1% BIRD)
with clean SQL extraction and 1-shot SQLite error self-repair.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SETTINGS_PATH = Path(
    os.getenv(
        "CLARIFYSQL_LLM_SETTINGS",
        str(
            Path(os.getenv("CLARIFYSQL_UPLOAD_DIR", str(ROOT / "data" / "uploads"))).parent
            / "llm_settings.json"
        ),
    )
)
DEFAULT_MODELS_DIR = Path(
    os.getenv("CLARIFYSQL_MODELS_DIR", str(ROOT / "models"))
)

DEFAULT_LOCAL_BASE_URL = "http://127.0.0.1:8080/v1"
DEFAULT_LOCAL_MODEL = "XiYanSQL-QwenCoder-3B-2504"
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"


def _settings_path() -> Path:
    custom = os.getenv("CLARIFYSQL_LLM_SETTINGS")
    if custom:
        return Path(custom)
    upload_dir = os.getenv("CLARIFYSQL_UPLOAD_DIR")
    if upload_dir:
        return Path(upload_dir).parent / "llm_settings.json"
    return DEFAULT_SETTINGS_PATH


def load_runtime_llm_override() -> dict[str, str] | None:
    path = _settings_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                k: str(v).strip()
                for k, v in data.items()
                if k in {"provider", "local_base_url", "local_model", "gemini_model"} and v
            }
    except Exception:
        return None
    return None


def validate_base_url(url: str) -> str:
    cleaned = (url or "").strip().rstrip("/")
    if not cleaned:
        raise ValueError("Model server URL cannot be empty.")
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Model server URL must be a valid http:// or https:// address.")
    return cleaned


def save_runtime_llm_override(
    provider: str,
    local_base_url: str | None = None,
    local_model: str | None = None,
    gemini_model: str | None = None,
) -> dict[str, str]:
    provider_clean = (provider or "local").strip().lower()
    if provider_clean not in {"local", "gemini", "auto"}:
        raise ValueError("Provider must be 'local', 'gemini', or 'auto'.")

    payload: dict[str, str] = {"provider": provider_clean}
    if local_base_url:
        payload["local_base_url"] = validate_base_url(local_base_url)
    if local_model and local_model.strip():
        payload["local_model"] = local_model.strip()
    if gemini_model and gemini_model.strip():
        payload["gemini_model"] = gemini_model.strip()

    path = _settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def reset_runtime_llm_override() -> bool:
    path = _settings_path()
    if path.is_file():
        path.unlink()
        return True
    return False


@dataclass
class LlmConfig:
    provider: str
    local_base_url: str
    local_model: str
    local_api_key: str
    gemini_api_key: str
    gemini_model: str
    timeout_seconds: float
    is_custom_override: bool = False

    @classmethod
    def from_env(cls, ignore_override: bool = False) -> "LlmConfig":
        provider = os.getenv("LLM_PROVIDER", "local").strip().lower()
        if provider not in {"local", "gemini", "auto"}:
            provider = "local"

        local_base_url = os.getenv(
            "LOCAL_LLM_BASE_URL", DEFAULT_LOCAL_BASE_URL
        ).rstrip("/")
        local_model = os.getenv("LOCAL_LLM_MODEL", DEFAULT_LOCAL_MODEL).strip()
        gemini_model = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip()
        if gemini_model.startswith("gemini/"):
            gemini_model = gemini_model.split("/", 1)[1]

        override = None if ignore_override else load_runtime_llm_override()
        is_custom = False
        if override:
            is_custom = True
            if override.get("provider") in {"local", "gemini", "auto"}:
                provider = override["provider"]
            if override.get("local_base_url"):
                local_base_url = override["local_base_url"].rstrip("/")
            if override.get("local_model"):
                local_model = override["local_model"]
            if override.get("gemini_model"):
                gemini_model = override["gemini_model"]

        return cls(
            provider=provider,
            local_base_url=local_base_url,
            local_model=local_model,
            local_api_key=os.getenv("LOCAL_LLM_API_KEY", "not-needed").strip(),
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            gemini_model=gemini_model,
            timeout_seconds=float(os.getenv("LOCAL_LLM_TIMEOUT", "120")),
            is_custom_override=is_custom,
        )


def _health_url_from_base(base_url: str) -> str:
    root = re.sub(r"/v1/?$", "", base_url.rstrip("/"))
    return f"{root}/health"


def check_llm_health(config: LlmConfig | None = None) -> dict[str, Any]:
    """Probe the configured LLM backend and return live readiness status."""
    cfg = config or LlmConfig.from_env()

    def _probe_local() -> dict[str, Any]:
        health_url = _health_url_from_base(cfg.local_base_url)
        models_url = f"{cfg.local_base_url.rstrip('/')}/models"
        try:
            with httpx.Client(timeout=2.0) as client:
                resp = client.get(health_url)
                if resp.status_code == 200:
                    return {
                        "connected": True,
                        "status": "Ready",
                        "provider": "local",
                        "model": cfg.local_model,
                        "base_url": cfg.local_base_url,
                        "detail": f"Local SQL model ({cfg.local_model}) is ready.",
                    }
                if resp.status_code == 503:
                    return {
                        "connected": False,
                        "status": "Loading Model",
                        "provider": "local",
                        "model": cfg.local_model,
                        "base_url": cfg.local_base_url,
                        "detail": f"Downloading or loading {cfg.local_model} into memory...",
                    }

                # Fallback for Ollama, LM Studio, vLLM, etc. which expose /v1/models instead of /health
                models_resp = client.get(models_url)
                if models_resp.status_code == 200:
                    return {
                        "connected": True,
                        "status": "Ready",
                        "provider": "local",
                        "model": cfg.local_model,
                        "base_url": cfg.local_base_url,
                        "detail": f"Connected to OpenAI-compatible local model ({cfg.local_model}).",
                    }

            return {
                "connected": False,
                "status": "Offline",
                "provider": "local",
                "model": cfg.local_model,
                "base_url": cfg.local_base_url,
                "detail": f"Model server returned HTTP {resp.status_code}.",
            }
        except Exception as exc:
            return {
                "connected": False,
                "status": "Offline",
                "provider": "local",
                "model": cfg.local_model,
                "base_url": cfg.local_base_url,
                "detail": f"Cannot reach local model server at {cfg.local_base_url}: {exc}",
            }

    if cfg.provider == "local":
        return _probe_local()

    if cfg.provider == "gemini":
        if cfg.gemini_api_key:
            return {
                "connected": True,
                "status": "Ready",
                "provider": "gemini",
                "model": cfg.gemini_model,
                "base_url": DEFAULT_GEMINI_BASE_URL,
                "detail": "Gemini API key configured.",
            }
        return {
            "connected": False,
            "status": "Offline",
            "provider": "gemini",
            "model": cfg.gemini_model,
            "base_url": DEFAULT_GEMINI_BASE_URL,
            "detail": "GEMINI_API_KEY is not configured.",
        }

    local_status = _probe_local()
    if local_status["connected"] or local_status["status"] == "Loading Model":
        return local_status
    if cfg.gemini_api_key:
        return {
            "connected": True,
            "status": "Ready",
            "provider": "gemini",
            "model": cfg.gemini_model,
            "base_url": DEFAULT_GEMINI_BASE_URL,
            "detail": "Local model offline; using Gemini fallback.",
        }
    return local_status


def _fetch_models_from_endpoint(
    base_url: str,
    source_label: str,
    timeout: float = 1.2,
) -> list[dict[str, str]]:
    """Query an OpenAI-compatible /v1/models endpoint (llama.cpp, Ollama, LM Studio, vLLM)."""
    cleaned = base_url.rstrip("/")
    url = f"{cleaned}/models"
    found: list[dict[str, str]] = []
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(url)
            if resp.status_code == 200:
                payload = resp.json()
                entries = payload.get("data") if isinstance(payload, dict) else []
                for item in entries or []:
                    if isinstance(item, dict) and item.get("id"):
                        found.append(
                            {
                                "id": str(item["id"]),
                                "base_url": cleaned,
                                "source": source_label,
                                "provider": "local",
                            }
                        )
            elif resp.status_code == 503:
                found.append(
                    {
                        "id": os.getenv("LOCAL_LLM_MODEL", DEFAULT_LOCAL_MODEL),
                        "base_url": cleaned,
                        "source": f"{source_label} (Loading)",
                        "provider": "local",
                    }
                )
    except Exception:
        pass
    return found


def discover_local_models(extra_base_url: str | None = None) -> dict[str, Any]:
    """Discover all reachable local models (bundled llama.cpp, Ollama, LM Studio, custom URL, GGUF files)."""
    active_cfg = LlmConfig.from_env()
    default_cfg = LlmConfig.from_env(ignore_override=True)

    probe_targets: list[tuple[str, str]] = [
        (default_cfg.local_base_url, "Bundled llama.cpp"),
    ]
    if active_cfg.local_base_url != default_cfg.local_base_url:
        probe_targets.append((active_cfg.local_base_url, "Active Local Server"))
    if extra_base_url:
        try:
            probe_targets.append((validate_base_url(extra_base_url), "Custom Local Server"))
        except ValueError:
            pass

    common_servers = [
        ("http://host.docker.internal:11434/v1", "Ollama (Host)"),
        ("http://127.0.0.1:11434/v1", "Ollama (Local)"),
        ("http://host.docker.internal:1234/v1", "LM Studio (Host)"),
        ("http://127.0.0.1:1234/v1", "LM Studio (Local)"),
    ]
    seen_urls = {url.rstrip("/") for url, _ in probe_targets}
    for url, label in common_servers:
        if url.rstrip("/") not in seen_urls:
            probe_targets.append((url, label))
            seen_urls.add(url.rstrip("/"))

    discovered: list[dict[str, str]] = []
    seen_model_keys: set[tuple[str, str]] = set()
    for base_url, label in probe_targets:
        for model in _fetch_models_from_endpoint(base_url, label):
            key = (model["base_url"], model["id"])
            if key not in seen_model_keys:
                seen_model_keys.add(key)
                discovered.append(model)

    models_dir = Path(os.getenv("CLARIFYSQL_MODELS_DIR", str(DEFAULT_MODELS_DIR)))
    gguf_files: list[str] = []
    if models_dir.is_dir():
        gguf_files = sorted(p.name for p in models_dir.glob("*.gguf") if p.is_file())

    return {
        "active": {
            "provider": active_cfg.provider,
            "base_url": active_cfg.local_base_url,
            "model": (
                active_cfg.gemini_model
                if active_cfg.provider == "gemini"
                else active_cfg.local_model
            ),
            "is_custom_override": active_cfg.is_custom_override,
        },
        "default": {
            "provider": default_cfg.provider,
            "base_url": default_cfg.local_base_url,
            "model": default_cfg.local_model,
        },
        "models": discovered,
        "local_gguf_files": gguf_files,
        "gemini_configured": bool(active_cfg.gemini_api_key),
        "gemini_model": active_cfg.gemini_model,
    }


def extract_json_response(text: str) -> dict[str, Any]:
    """Parse a JSON object from model output, tolerating code fences or surrounding prose."""
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    start = cleaned.find("{")
    if start == -1:
        raise ValueError("Model did not return a JSON object.")

    depth = 0
    in_string = False
    escape = False
    end = -1
    for idx in range(start, len(cleaned)):
        ch = cleaned[idx]
        if escape:
            escape = False
            continue
        if ch == "\\" and in_string:
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if not in_string:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = idx
                    break

    if end == -1:
        end = cleaned.rfind("}")
    if end <= start:
        raise ValueError("Model returned incomplete JSON.")

    candidate = cleaned[start : end + 1]
    candidate = re.sub(r",\s*([}\]])", r"\1", candidate)
    parsed = json.loads(candidate)
    if not isinstance(parsed, dict):
        raise ValueError("Model JSON root must be an object.")
    return parsed


def extract_sql_from_response(text: str) -> str:
    """Extract a clean executable SQL query from XiYanSQL or general model output."""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("Model returned empty SQL output.")

    # 1. If the model returned a JSON envelope containing "sql", pull it cleanly.
    if raw.startswith("{") or raw.startswith("```json"):
        try:
            obj = extract_json_response(raw)
            if obj.get("sql"):
                return str(obj["sql"]).strip().rstrip(";").strip()
        except Exception:
            pass

    # 2. Prefer fenced ```sql ... ``` blocks (standard XiYanSQL output format).
    fenced_sql = re.findall(
        r"```(?:sql|sqlite)?\s*(.*?)```", raw, flags=re.IGNORECASE | re.DOTALL
    )
    if fenced_sql:
        for block in reversed(fenced_sql):
            cleaned = block.strip()
            if cleaned:
                return cleaned.rstrip(";").strip()

    # 3. Strip leading/trailing fences if unclosed ```sql
    if raw.lower().startswith("```sql"):
        raw = re.sub(r"^```sql\s*", "", raw, flags=re.IGNORECASE).strip()
    raw = raw.strip("`").strip()

    # 4. Find first SELECT or WITH statement if preceded by explanation text.
    match = re.search(r"\b(WITH\s+RECURSIVE|WITH|SELECT)\b[\s\S]*", raw, re.IGNORECASE)
    if match:
        sql = match.group(0).strip()
        # Trim trailing prose after a terminating semicolon
        if ";" in sql:
            sql = sql.split(";", 1)[0].strip()
        return sql

    return raw.rstrip(";").strip()


def build_xiyansql_messages(
    m_schema: str,
    question: str,
    evidence: str = "",
    dialect: str = "SQLite",
) -> list[dict[str, str]]:
    """Build the official M-Schema prompt for XiYanSQL-QwenCoder-3B-2504."""
    prompt = (
        f"You are now a {dialect} data analyst, and you are given a database schema as follows:\n\n"
        f"【Schema】\n{m_schema}\n\n"
        f"【Question】\n{question}\n\n"
        f"【Evidence】\n{evidence or 'Generate one accurate, read-only SQLite analytical query.'}\n\n"
        "Please read and understand the database schema carefully, and generate an executable "
        f"{dialect} SQL query using all appropriate clauses (SELECT, DISTINCT, WHERE, GROUP BY, "
        "HAVING, ORDER BY, LIMIT, JOIN, subqueries, WITH CTEs, UNION/INTERSECT/EXCEPT, window functions, "
        "aggregates, CASE WHEN) based on the user's question and evidence. "
        "Always double-quote exact table and column names from 【Schema】 when needed, "
        "and ALWAYS use SINGLE quotes ('...') for string literals and LIKE patterns "
        "(for example: WHERE \"Name\" LIKE '%sai%'), NEVER double quotes around text values. "
        "The generated SQL must be wrapped inside ```sql and ```."
    )
    return [{"role": "user", "content": prompt}]


def build_xiyansql_repair_messages(
    m_schema: str,
    question: str,
    failed_sql: str,
    sql_error: str,
    dialect: str = "SQLite",
) -> list[dict[str, str]]:
    """Build a focused 1-shot SQLite repair prompt for XiYanSQL."""
    prompt = (
        f"You are a {dialect} expert. The SQL query below failed to execute against the schema.\n\n"
        f"【Schema】\n{m_schema}\n\n"
        f"【Question】\n{question}\n\n"
        f"【Failed SQL】\n```sql\n{failed_sql}\n```\n\n"
        f"【SQLite Error】\n{sql_error}\n\n"
        "Fix the SQL query so it executes cleanly in SQLite using ONLY the exact table and column "
        "names in 【Schema】. ALWAYS use SINGLE quotes ('...') for string literals and LIKE patterns "
        "(never double quotes). Return ONLY one corrected read-only query wrapped inside ```sql and ```."
    )
    return [{"role": "user", "content": prompt}]


def _call_openai_compatible(
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    timeout_seconds: float,
    temperature: float = 0.05,
    max_tokens: int = 1024,
    json_mode: bool = False,
) -> str:
    url = f"{base_url.rstrip('/')}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "top_p": 0.85,
        "max_tokens": max_tokens,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    with httpx.Client(timeout=timeout_seconds) as client:
        response = client.post(url, headers=headers, json=payload)
        if response.status_code == 400 and "response_format" in response.text:
            payload.pop("response_format", None)
            response = client.post(url, headers=headers, json=payload)
        if response.status_code == 503:
            raise RuntimeError(
                f"{model} is still downloading or loading into memory. "
                "Please wait until the top-right status badge shows Ready, then retry."
            )
        response.raise_for_status()
        data = response.json()

    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("Model returned no choices.")
    content = choices[0].get("message", {}).get("content", "")
    if not content:
        raise RuntimeError("Model returned empty content.")
    return content


def call_sql_model(
    messages: list[dict[str, str]],
    config: LlmConfig | None = None,
    temperature: float = 0.05,
    max_tokens: int = 1024,
) -> tuple[str, str, str]:
    """Call the configured SQL model and return (extracted_sql, provider_used, model_used)."""
    cfg = config or LlmConfig.from_env()

    if cfg.provider == "local":
        raw = _call_openai_compatible(
            base_url=cfg.local_base_url,
            api_key=cfg.local_api_key,
            model=cfg.local_model,
            messages=messages,
            timeout_seconds=cfg.timeout_seconds,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=False,
        )
        return extract_sql_from_response(raw), "local", cfg.local_model

    if cfg.provider == "gemini":
        if not cfg.gemini_api_key:
            raise RuntimeError("GEMINI_API_KEY is not set.")
        raw = _call_openai_compatible(
            base_url=DEFAULT_GEMINI_BASE_URL,
            api_key=cfg.gemini_api_key,
            model=cfg.gemini_model,
            messages=messages,
            timeout_seconds=cfg.timeout_seconds,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=False,
        )
        return extract_sql_from_response(raw), "gemini", cfg.gemini_model

    # Auto mode: prefer local SQL specialist, fall back to Gemini if configured.
    try:
        raw = _call_openai_compatible(
            base_url=cfg.local_base_url,
            api_key=cfg.local_api_key,
            model=cfg.local_model,
            messages=messages,
            timeout_seconds=cfg.timeout_seconds,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=False,
        )
        return extract_sql_from_response(raw), "local", cfg.local_model
    except Exception as local_exc:
        if cfg.gemini_api_key:
            raw = _call_openai_compatible(
                base_url=DEFAULT_GEMINI_BASE_URL,
                api_key=cfg.gemini_api_key,
                model=cfg.gemini_model,
                messages=messages,
                timeout_seconds=cfg.timeout_seconds,
                temperature=temperature,
                max_tokens=max_tokens,
                json_mode=False,
            )
            return extract_sql_from_response(raw), "gemini", cfg.gemini_model
        raise local_exc


def call_llm_json(
    messages: list[dict[str, str]],
    config: LlmConfig | None = None,
    temperature: float = 0.1,
    max_tokens: int = 1024,
) -> tuple[dict[str, Any], str, str]:
    """Call configured LLM expecting JSON (retained for compatibility/general endpoints)."""
    cfg = config or LlmConfig.from_env()
    if cfg.provider == "gemini":
        if not cfg.gemini_api_key:
            raise RuntimeError("GEMINI_API_KEY is not set.")
        raw = _call_openai_compatible(
            base_url=DEFAULT_GEMINI_BASE_URL,
            api_key=cfg.gemini_api_key,
            model=cfg.gemini_model,
            messages=messages,
            timeout_seconds=cfg.timeout_seconds,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=True,
        )
        return extract_json_response(raw), "gemini", cfg.gemini_model

    raw = _call_openai_compatible(
        base_url=cfg.local_base_url,
        api_key=cfg.local_api_key,
        model=cfg.local_model,
        messages=messages,
        timeout_seconds=cfg.timeout_seconds,
        temperature=temperature,
        max_tokens=max_tokens,
        json_mode=True,
    )
    return extract_json_response(raw), "local", cfg.local_model
