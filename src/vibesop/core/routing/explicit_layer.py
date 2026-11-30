"""Explicit override layer — single canonical parser for user-specified skills.

Layer 0: If the user explicitly specifies a skill (via ``/skill``, ``!skill``,
``@skill``, or affirmative English/Chinese invocation verbs), route directly to
it without fuzzy matching.

Shared by ``UnifiedRouter`` (via ``_layers.try_explicit_layer``) and
``IntentInterceptor`` (via ``extract_explicit_skill_token``) so interception
and Layer 0 routing never diverge.
"""

from __future__ import annotations

import re
from typing import Any

from vibesop.core.routing.intent_constraints import intent_clauses

__all__ = [
    "EXPLICIT_AT_PATTERN",
    "EXPLICIT_CN_VERB_PATTERN",
    "EXPLICIT_PREFIX_PATTERN",
    "EXPLICIT_SKILL_PATTERNS",
    "EXPLICIT_VERB_PATTERN",
    "check_explicit_override",
    "extract_explicit_skill_token",
]

# Prefix invocations at start of query: !skill_id <rest> or @skill_id <rest>
EXPLICIT_PREFIX_PATTERN = re.compile(r"^!([^\s]+)(?:\s+(.*))?$", re.DOTALL)
EXPLICIT_AT_PATTERN = re.compile(r"^@([^\s]+)(?:\s+(.*))?$", re.DOTALL)

# Affirmative English verb invocation: use/run/execute/try [skill] <id>
EXPLICIT_VERB_PATTERN = re.compile(
    r"\b(?:use|run|execute|try)\s+(?:skill\s+)?([\w\-/:]+)",
    re.IGNORECASE,
)

# Affirmative Chinese verb invocation: 调用/使用/用 [技能] <id>
# Captures full [\w/-]+ (including non-ASCII) so callers reject mixed/non-ASCII
# captures like "skill-中文" or "高可用" rather than truncating to a valid prefix.
EXPLICIT_CN_VERB_PATTERN = re.compile(
    r"(?:调用|使用|用)\s*(?:技能\s*)?([\w\-/:]+)",
)

# Canonical regex tuple re-exported by patterns.py for backward compatibility.
EXPLICIT_SKILL_PATTERNS: tuple[str, ...] = (
    r"^/([\w\-/:]+)",
    r"^!([\w\-/:]+)",
    r"^@([\w\-/:]+)",
    r"\b(?:use|run|execute|try)\s+(?:skill\s+)?([\w\-/:]+)",
    r"(?:调用|使用|用)\s*(?:技能\s*)?([\w\-/:]+)",
)


def _is_ascii_skill_token(token: str) -> bool:
    """True iff *token* is a non-empty ASCII skill identifier."""
    return bool(token) and token.isascii()


def _resolve_candidate_id(
    token: str,
    candidates: list[dict[str, Any]],
    *,
    allow_dash_suffix: bool = False,
) -> str | None:
    """Resolve an explicit skill token against installed *candidates*.

    Priority:
    1. Exact ID match (case-sensitive, then case-insensitive)
    2. Namespace suffix match (``<ns>/<token>``)
    3. Optional dash-suffix match (``*-<token>``, slash-prefix only)
    4. Flattened ID match (``ns/name`` written as ``ns-name``)
    """
    if not token or not candidates:
        return None
    token_lower = token.lower()

    for c in candidates:
        cid = str(c.get("id", ""))
        if cid == token:
            return cid
    for c in candidates:
        cid = str(c.get("id", ""))
        if cid.lower() == token_lower:
            return cid
    for c in candidates:
        cid = str(c.get("id", ""))
        if cid.lower().endswith(f"/{token_lower}"):
            return cid
    if allow_dash_suffix:
        for c in candidates:
            cid = str(c.get("id", ""))
            if cid.lower().endswith(f"-{token_lower}"):
                return cid
    for c in candidates:
        cid = str(c.get("id", ""))
        if cid.replace("/", "-").lower() == token_lower:
            return cid
    return None


def extract_explicit_skill_token(query: str) -> str | None:
    """Extract a syntactically explicit ASCII skill token from *query* (no candidate check).

    Used by ``IntentInterceptor`` to fast-path explicit skill invocations before
    candidates are loaded. Respects ``intent_clauses`` for verb forms so negated
    or quoted references never trigger explicit fast-pathing.
    """
    stripped = query.strip()
    if not stripped:
        return None

    # /skill (exclude /vibe-* built-in slash commands handled separately)
    if stripped.startswith("/") and not stripped.startswith("/vibe-"):
        slash_name = stripped[1:].split()[0] if len(stripped) > 1 else ""
        if _is_ascii_skill_token(slash_name):
            return slash_name.lower()
        return None

    for prefix_re in (EXPLICIT_PREFIX_PATTERN, EXPLICIT_AT_PATTERN):
        m = prefix_re.match(stripped)
        if m:
            token = m.group(1).strip()
            if _is_ascii_skill_token(token):
                return token.lower()
            return None

    for clause in intent_clauses(stripped):
        for verb_re in (EXPLICIT_VERB_PATTERN, EXPLICIT_CN_VERB_PATTERN):
            m = verb_re.search(clause)
            if m:
                token = m.group(1).strip()
                if not _is_ascii_skill_token(token):
                    continue
                if ":" in token:
                    token = token.split(":", 1)[1].strip()
                if _is_ascii_skill_token(token):
                    return token.lower()

    return None


def check_explicit_override(
    query: str,
    candidates: list[dict[str, Any]],
) -> tuple[str | None, str | None]:
    """Check if *query* contains an explicit skill override matching *candidates*.

    Args:
        query: User's query.
        candidates: Available skill candidates.

    Returns:
        Tuple of ``(skill_id, cleaned_query)`` or ``(None, None)`` if no override.
    """
    stripped = query.strip()
    if not stripped or not candidates:
        return None, None

    # Priority 0: /skill_name (slash command — exact/suffix/dash/flattened match)
    if stripped.startswith("/"):
        slash_name = stripped[1:].split()[0] if len(stripped) > 1 else ""
        remainder = stripped[len(slash_name) + 1 :].strip() if slash_name else ""
        if _is_ascii_skill_token(slash_name):
            resolved = _resolve_candidate_id(slash_name, candidates, allow_dash_suffix=True)
            if resolved is not None:
                return resolved, remainder

    # Priority 1: !skill_id or @skill_id prefix
    for prefix_re in (EXPLICIT_PREFIX_PATTERN, EXPLICIT_AT_PATTERN):
        match = prefix_re.match(stripped)
        if match:
            token = match.group(1).strip()
            cleaned_query = (match.group(2) or "").strip()
            if _is_ascii_skill_token(token):
                resolved = _resolve_candidate_id(token, candidates, allow_dash_suffix=False)
                if resolved is not None:
                    return resolved, cleaned_query

    # Priority 2: Affirmative English / Chinese verb invocation inside intent clauses
    for clause in intent_clauses(query):
        for verb_re in (EXPLICIT_VERB_PATTERN, EXPLICIT_CN_VERB_PATTERN):
            for match in verb_re.finditer(clause):
                token = match.group(1).strip()
                if not _is_ascii_skill_token(token):
                    continue
                resolved = _resolve_candidate_id(token, candidates, allow_dash_suffix=False)
                if resolved is not None:
                    return resolved, query
                if ":" in token:
                    after_colon = token.split(":", 1)[1].strip()
                    if _is_ascii_skill_token(after_colon):
                        resolved = _resolve_candidate_id(
                            after_colon, candidates, allow_dash_suffix=False
                        )
                        if resolved is not None:
                            return resolved, query

    return None, None
