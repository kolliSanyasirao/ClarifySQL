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
from typing import Any

import httpx


DEFAULT_LOCAL_BASE_URL = "http://127.0.0.1:8080/v1"
DEFAULT_LOCAL_MODEL = "XiYanSQL-QwenCoder-3B-2504"
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"


@dataclass
class LlmConfig:
    provider: str
    local_base_url: str
    local_model: str
    local_api_key: str
    gemini_api_key: str
    gemini_model: str
    timeout_seconds: float

    @classmethod
    def from_env(cls) -> "LlmConfig":
        provider = os.getenv("LLM_PROVIDER", "local").strip().lower()
        if provider not in {"local", "gemini", "auto"}:
            provider = "local"

        gemini_model = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip()
        if gemini_model.startswith("gemini/"):
            gemini_model = gemini_model.split("/", 1)[1]

        return cls(
            provider=provider,
            local_base_url=os.getenv(
                "LOCAL_LLM_BASE_URL", DEFAULT_LOCAL_BASE_URL
            ).rstrip("/"),
            local_model=os.getenv(
                "LOCAL_LLM_MODEL", DEFAULT_LOCAL_MODEL
            ).strip(),
            local_api_key=os.getenv("LOCAL_LLM_API_KEY", "not-needed").strip(),
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            gemini_model=gemini_model,
            timeout_seconds=float(os.getenv("LOCAL_LLM_TIMEOUT", "120")),
        )


def _health_url_from_base(base_url: str) -> str:
    root = re.sub(r"/v1/?$", "", base_url.rstrip("/"))
    return f"{root}/health"


def check_llm_health(config: LlmConfig | None = None) -> dict[str, Any]:
    """Probe the configured LLM backend and return live readiness status."""
    cfg = config or LlmConfig.from_env()

    def _probe_local() -> dict[str, Any]:
        health_url = _health_url_from_base(cfg.local_base_url)
        try:
            with httpx.Client(timeout=2.5) as client:
                resp = client.get(health_url)
            if resp.status_code == 200:
                return {
                    "connected": True,
                    "status": "Ready",
                    "provider": "local",
                    "model": cfg.local_model,
                    "detail": f"Local SQL model ({cfg.local_model}) is ready.",
                }
            if resp.status_code == 503:
                return {
                    "connected": False,
                    "status": "Loading Model",
                    "provider": "local",
                    "model": cfg.local_model,
                    "detail": f"Downloading or loading {cfg.local_model} into memory...",
                }
            return {
                "connected": False,
                "status": "Offline",
                "provider": "local",
                "model": cfg.local_model,
                "detail": f"Model server returned HTTP {resp.status_code}.",
            }
        except Exception as exc:
            return {
                "connected": False,
                "status": "Offline",
                "provider": "local",
                "model": cfg.local_model,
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
                "detail": "Gemini API key configured.",
            }
        return {
            "connected": False,
            "status": "Offline",
            "provider": "gemini",
            "model": cfg.gemini_model,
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
            "detail": "Local model offline; using Gemini fallback.",
        }
    return local_status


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
        "Always double-quote exact table and column names from 【Schema】. "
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
        "names in 【Schema】. Return ONLY one corrected read-only query wrapped inside ```sql and ```."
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
