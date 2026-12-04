"""Schema-grounded JID / SCG / BRT clarification engine & M-Schema builder for ClarifySQL.

Responsibilities:
1. Build official M-Schema representation (used by XiYanSQL-QwenCoder-3B-2504 for
   84%+ Spider / 55%+ BIRD SQLite accuracy).
2. Perform fast, deterministic, schema-grounded ambiguity detection (JID + SCG) so
   dedicated SQL models can focus 100% on high-accuracy SQL generation.
3. Enforce Belief Revision (BRT) with a strict single-clarification guarantee:
   once the user responds to a clarification question (including "both",
   "total and also unique", etc.), ClarifySQL NEVER repeats the clarification
   loop — it combines prior context + clarification into a concrete refined
   question + SQL evidence and generates SQL immediately.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


ID_OR_CONTACT_COL_RE = re.compile(
    r"(^id$|_id$|id$|phone|mobile|contact|tel|zip|postal|pin|code|roll|reg_?no|email|mail)",
    re.IGNORECASE,
)

SQL_EXPLICIT_INTENT_RE = re.compile(
    r"\b("
    r"select|where|group\s+by|having|order\s+by|limit|offset|join|union|intersect|except|"
    r"distinct|count|sum|avg|average|mean|min|minimum|max|maximum|total|unique|"
    r"greater|less|more\s+than|at\s+least|at\s+most|between|above|below|under|over|"
    r"equals?|contains?|starts?\s+with|ends?\s+with|null|empty|first\s+\d+|last\s+\d+|"
    r"rank|dense_rank|row_number|percentile|median|percentage|ratio|how\s+many|number\s+of|"
    r"each|every|per\s+[a-z_]+|by\s+[a-z_]+|all\s+rows|all\s+columns"
    r")\b",
    re.IGNORECASE,
)

VAGUE_TOP_RE = re.compile(
    r"\b(top|best|worst|highest|lowest|leading|bottom|performers?|performing)\b",
    re.IGNORECASE,
)

VAGUE_GROUP_RE = re.compile(
    r"\b(group|breakdown|distribution|categorize|summarize|summary|split)\b",
    re.IGNORECASE,
)

BROAD_DETAILS_RE = re.compile(
    r"^(show|list|get|give|display|fetch|tell\s+me(\s+about)?|what\s+are)\s+"
    r"(me\s+)?(the\s+|all\s+)?([a-z0-9_]+\s+)?(details|info|information|records|data|applicants|students|employees|customers|items|entries)\??$",
    re.IGNORECASE,
)

BOTH_OR_MULTI_RE = re.compile(
    r"\b(both|all\s+of\s+them|each|and\s+also|as\s+well\s+as|together)\b",
    re.IGNORECASE,
)

AFFIRMATIVE_REPLY_RE = re.compile(
    r"^(yes|yeah|yep|yup|sure|ok|okay|please|go\s+ahead|do\s+it|list\s+them|"
    r"show\s+them|show\s+(me\s+)?(all\s+)?(their|those|these)\s+details|"
    r"yes[,\s]+(please|list|show).*)$",
    re.IGNORECASE,
)

PRONOUN_FOLLOWUP_RE = re.compile(
    r"\b(them|these|those|their|among\s+them|of\s+them|those\s+\d+|these\s+\d+)\b",
    re.IGNORECASE,
)


@dataclass
class ClarificationDecision:
    should_clarify: bool
    reason: str
    clarification_question: str | None
    refined_question: str
    evidence: str
    used_brt: bool = False


def build_m_schema_text(schema: dict[str, Any], example_num: int = 3) -> str:
    """Format a ClarifySQL schema dict into official M-Schema syntax for XiYanSQL."""
    db_id = schema.get("db_id") or "database"
    tables = schema.get("tables") or []
    columns = schema.get("columns") or []
    pk_set = {
        (pk["table"], pk["column"]) for pk in (schema.get("primary_keys") or [])
    }

    cols_by_table: dict[str, list[dict[str, Any]]] = {t: [] for t in tables}
    for col in columns:
        t_name = col.get("table")
        if not t_name:
            t_id = col.get("table_id", -1)
            if 0 <= t_id < len(tables):
                t_name = tables[t_id]
        if t_name in cols_by_table:
            cols_by_table[t_name].append(col)

    lines: list[str] = [f"【DB_ID】 {db_id}", "【Schema】"]

    for table_name in tables:
        lines.append(f"# Table: {table_name}")
        lines.append("[")
        field_lines: list[str] = []
        for col in cols_by_table.get(table_name, []):
            col_name = col["column"]
            raw_type = str(col.get("type") or "TEXT").split("(")[0].upper()
            parts = [f"{col_name}:{raw_type}"]
            if col.get("is_pk") or (table_name, col_name) in pk_set:
                parts.append("Primary Key")

            samples = [
                str(s).strip()
                for s in (col.get("samples") or [])
                if s is not None and str(s).strip() != ""
            ]
            if samples and example_num > 0:
                clipped = samples[:example_num]
                max_len = max(len(s) for s in clipped)
                if max_len <= 50:
                    if max_len > 20:
                        clipped = clipped[:1]
                    parts.append(f"Examples: [{', '.join(clipped)}]")

            field_lines.append("(" + ", ".join(parts) + ")")

        lines.append(",\n".join(field_lines))
        lines.append("]")

    foreign_keys = schema.get("foreign_keys") or []
    if foreign_keys:
        lines.append("【Foreign keys】")
        for fk in foreign_keys:
            lines.append(
                f"{fk['from_table']}.{fk['from_column']}="
                f"{fk['to_table']}.{fk['to_column']}"
            )

    return "\n".join(lines)


def _normalize_text(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _column_matches_message(col_name: str, normalized_msg: str) -> bool:
    norm_col = _normalize_text(col_name)
    if not norm_col:
        return False
    if f" {norm_col} " in f" {normalized_msg} ":
        return True
    col_tokens = [tok for tok in norm_col.split() if len(tok) >= 3]
    msg_tokens = set(normalized_msg.split())
    for tok in col_tokens:
        if tok in msg_tokens:
            return True
        if tok.endswith("s") and tok[:-1] in msg_tokens:
            return True
        if f"{tok}s" in msg_tokens:
            return True
    return False


def _extract_prior_clarification_context(
    history: list[dict[str, Any]],
    current_message: str,
) -> tuple[str | None, str | None]:
    """Return (original_user_question, clarification_asked) if previous assistant turn was CLARIFY."""
    cleaned: list[dict[str, Any]] = [
        m for m in history if isinstance(m, dict) and m.get("content")
    ]
    if cleaned and str(cleaned[-1].get("content", "")).strip() == current_message.strip():
        cleaned = cleaned[:-1]

    if not cleaned:
        return None, None

    last_msg = cleaned[-1]
    if last_msg.get("role") != "assistant":
        return None, None

    stage = str(last_msg.get("stage") or "").upper()
    assistant_text = str(last_msg.get("content") or "").strip()
    is_clarify = stage == "CLARIFY" or (
        not stage and not last_msg.get("sql") and assistant_text.endswith("?")
    )
    if not is_clarify:
        return None, None

    # Walk backwards to find the originating user question before the clarification chain.
    original_question = None
    for item in reversed(cleaned[:-1]):
        if item.get("role") == "user":
            original_question = str(item.get("content") or "").strip()
            break

    return original_question, assistant_text


def _build_schema_evidence(schema: dict[str, Any]) -> str:
    tables = schema.get("tables") or []
    parts = [
        "Use SQLite syntax with double-quoted exact table and column names from 【Schema】.",
        f"Available tables: {', '.join(tables)}.",
    ]
    row_counts = schema.get("row_counts") or {}
    if row_counts:
        counts_str = ", ".join(f"{t}={c} rows" for t, c in row_counts.items())
        parts.append(f"Table sizes: {counts_str}.")
    return " ".join(parts)


def analyze_intent_and_clarification(
    user_message: str,
    schema: dict[str, Any],
    history: list[dict[str, Any]],
) -> ClarificationDecision:
    """Analyze intent (JID), schema gaps (SCG), and dialogue belief revision (BRT)."""
    base_evidence = _build_schema_evidence(schema)

    # 1. BRT: Check if the user is answering a prior clarification question.
    # Rule: NEVER loop clarifications — always combine and produce SQL immediately!
    orig_q, clarify_q = _extract_prior_clarification_context(history, user_message)
    if orig_q and clarify_q:
        extra_hint = ""
        if BOTH_OR_MULTI_RE.search(user_message) or (
            "total" in user_message.lower() and "unique" in user_message.lower()
        ):
            extra_hint = (
                " The user wants ALL mentioned metrics returned together in a single SELECT "
                "(for example both COUNT(*) AS total_count and COUNT(DISTINCT <col>) AS unique_count)."
            )

        refined = (
            f"{orig_q} (Clarification answered: {user_message})"
        )
        evidence = (
            f"{base_evidence} Earlier assistant asked: \"{clarify_q}\". "
            f"User clarified: \"{user_message}\".{extra_hint} "
            "Interpret the original question together with the user's clarification and generate one valid SQLite query."
        )
        return ClarificationDecision(
            should_clarify=False,
            reason="Belief revision applied using user's clarification reply.",
            clarification_question=None,
            refined_question=refined,
            evidence=evidence,
            used_brt=True,
        )

    # 1b. Conversational Follow-up Carry-over (e.g., user replies "yes", "list them",
    # or "group them by Branch_Stream" right after an assistant SQL result).
    cleaned_hist = [
        m for m in history if isinstance(m, dict) and m.get("content")
    ]
    if cleaned_hist and str(cleaned_hist[-1].get("content", "")).strip() == user_message.strip():
        cleaned_hist = cleaned_hist[:-1]

    if cleaned_hist and cleaned_hist[-1].get("role") == "assistant":
        prev_assistant = cleaned_hist[-1]
        prev_sql = prev_assistant.get("sql")
        prev_followups = prev_assistant.get("followups") or []

        if prev_sql and AFFIRMATIVE_REPLY_RE.match(user_message.strip()):
            # User accepted our primary suggested follow-up (e.g. "yes" -> list all details of those 18 people)
            if prev_followups and isinstance(prev_followups[0], dict) and prev_followups[0].get("prompt"):
                accepted_prompt = str(prev_followups[0]["prompt"])
                return ClarificationDecision(
                    should_clarify=False,
                    reason="User accepted the suggested follow-up action.",
                    clarification_question=None,
                    refined_question=accepted_prompt,
                    evidence=(
                        f"{base_evidence} Previous SQL was: {prev_sql}. "
                        "Keep the same WHERE filter from the previous SQL and return the full requested details."
                    ),
                    used_brt=True,
                )

        if prev_sql and PRONOUN_FOLLOWUP_RE.search(user_message):
            return ClarificationDecision(
                should_clarify=False,
                reason="Carried forward filter context from the previous SQL query.",
                clarification_question=None,
                refined_question=user_message,
                evidence=(
                    f"{base_evidence} The user is referring to the same subset from the previous SQL: {prev_sql}. "
                    "Preserve the exact WHERE filter from the previous SQL while answering the new request."
                ),
                used_brt=True,
            )

    # 2. Gather recent user context for follow-up queries (non-clarification multi-turn)
    norm_msg = _normalize_text(user_message)
    columns = schema.get("columns") or []
    tables = schema.get("tables") or []
    mentioned_cols = [
        col for col in columns if _column_matches_message(col["column"], norm_msg)
    ]

    # Identify meaningful numeric metrics (excluding IDs, phone numbers, zip codes)
    metric_cols = [
        col["column"]
        for col in columns
        if re.search(r"INT|REAL|NUM|FLOAT|DOUBLE|DEC", str(col.get("type") or ""), re.IGNORECASE)
        and not ID_OR_CONTACT_COL_RE.search(col["column"])
    ]
    # Identify categorical / text columns useful for GROUP BY (excluding emails/phones)
    categorical_cols = [
        col["column"]
        for col in columns
        if "TEXT" in str(col.get("type") or "TEXT").upper()
        and not ID_OR_CONTACT_COL_RE.search(col["column"])
    ]

    # 3. Check genuine ambiguity cases (ONLY when no concrete columns / SQL operators are specified)

    # Case A: Vague "top / best / highest / lowest" without naming any column when >1 metric exists
    if (
        VAGUE_TOP_RE.search(user_message)
        and not mentioned_cols
        and len(metric_cols) >= 2
        and not re.search(r"\b(count|number\s+of|how\s+many)\b", user_message, re.IGNORECASE)
    ):
        options = ", ".join(f"'{c}'" for c in metric_cols[:5])
        return ClarificationDecision(
            should_clarify=True,
            reason=f"Multiple numeric columns could define ranking: {options}.",
            clarification_question=(
                f"Which metric column should I rank by? Available numeric columns: {options}."
            ),
            refined_question=user_message,
            evidence=base_evidence,
        )

    # Case B: Vague "group / breakdown / distribution" without naming a grouping column
    if (
        VAGUE_GROUP_RE.search(user_message)
        and not mentioned_cols
        and not re.search(r"\b(by|per)\s+[a-z0-9_]+\b", user_message, re.IGNORECASE)
        and len(categorical_cols) >= 2
    ):
        options = ", ".join(f"'{c}'" for c in categorical_cols[:5])
        return ClarificationDecision(
            should_clarify=True,
            reason=f"No grouping column specified; candidates: {options}.",
            clarification_question=(
                f"Which column would you like to group by? Available columns: {options}."
            ),
            refined_question=user_message,
            evidence=base_evidence,
        )

    # Case C: Broad underspecified request like "show me the student details" on wide tables (>5 cols)
    if (
        BROAD_DETAILS_RE.match(user_message.strip())
        and not mentioned_cols
        and not SQL_EXPLICIT_INTENT_RE.search(user_message)
        and len(columns) > 5
    ):
        col_preview = ", ".join(f"'{c['column']}'" for c in columns[:6])
        return ClarificationDecision(
            should_clarify=True,
            reason="Broad request on a multi-column schema without specific fields or filters.",
            clarification_question=(
                f"Would you like all columns (first 20 rows), or specific columns such as {col_preview}?"
            ),
            refined_question=user_message,
            evidence=base_evidence,
        )

    # 4. Otherwise: Answerable! Pass directly to XiYanSQL-QwenCoder-3B-2504 with M-Schema + Evidence.
    evidence_parts = [base_evidence]
    if BOTH_OR_MULTI_RE.search(user_message) or (
        "total" in norm_msg and "unique" in norm_msg
    ):
        evidence_parts.append(
            "Return all requested metrics together in one SELECT statement (e.g., both COUNT(*) and COUNT(DISTINCT ...))."
        )
    if len(tables) == 1:
        evidence_parts.append(f'Target table is "{tables[0]}".')

    # Include last user/assistant exchange as light context if this looks like a short follow-up
    cleaned_hist = [
        m for m in history if isinstance(m, dict) and m.get("content")
    ]
    if cleaned_hist and str(cleaned_hist[-1].get("content", "")).strip() == user_message.strip():
        cleaned_hist = cleaned_hist[:-1]

    if len(norm_msg.split()) <= 6 and cleaned_hist:
        recent_users = [
            str(m["content"]).strip()
            for m in cleaned_hist[-4:]
            if m.get("role") == "user"
        ]
        if recent_users:
            evidence_parts.append(
                f"Previous user question for context: \"{recent_users[-1]}\"."
            )

    return ClarificationDecision(
        should_clarify=False,
        reason="Intent maps cleanly to the database schema.",
        clarification_question=None,
        refined_question=user_message,
        evidence=" ".join(evidence_parts),
    )
