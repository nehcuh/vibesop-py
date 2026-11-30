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
# Group 1 = optional explicit "skill" marker, Group 2 = candidate token.
EXPLICIT_VERB_PATTERN = re.compile(
    r"\b(?:use|run|execute|try)\s+(?:(skill)\s+)?([a-zA-Z][\w\-/:]*)",
    re.IGNORECASE,
)

# Affirmative Chinese verb invocation: 调用/使用/用 [技能] <id>
# Starts the token with an ASCII letter so prose like "用中文调用 code-review"
# does not let "用" greedily swallow "中文调用", while still capturing any
# trailing non-ASCII chars (e.g. "skill-中文") so _is_valid_skill_token rejects it.
EXPLICIT_CN_VERB_PATTERN = re.compile(
    r"(?:调用|使用|用)\s*(?:(技能)\s*)?([a-zA-Z][\w\-/:]*)",
)

# Canonical regex tuple re-exported by patterns.py for backward compatibility.
EXPLICIT_SKILL_PATTERNS: tuple[str, ...] = (
    r"^/([a-zA-Z][\w\-/:]*)",
    r"^!([a-zA-Z][\w\-/:]*)",
    r"^@([a-zA-Z][\w\-/:]*)",
    r"\b(?:use|run|execute|try)\s+(?:skill\s+)?([a-zA-Z][\w\-/:]*)",
    r"(?:调用|使用|用)\s*(?:技能\s*)?([a-zA-Z][\w\-/:]*)",
)

# Valid ASCII skill identifier (optionally prefixed with "skill:").
_SKILL_TOKEN_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_.-]*(?:/[a-zA-Z0-9_.-]+)?$")


def _is_valid_skill_token(token: str) -> bool:
    """True iff *token* is a well-formed ASCII skill identifier (len >= 2)."""
    return len(token) >= 2 and token.isascii() and bool(_SKILL_TOKEN_RE.fullmatch(token))


def _is_skill_shaped_token(token: str) -> bool:
    """True for identifiers clearly shaped like skill IDs (namespaced/hyphenated/underscored)."""
    return "/" in token or "-" in token or "_" in token


def _resolve_candidate_id(
    token: str,
    candidates: list[dict[str, Any]],
    *,
    allow_dash_suffix: bool = False,
    allow_bare_suffix: bool = True,
    require_unique_suffix: bool = False,
) -> str | None:
    """Resolve an explicit skill token against installed *candidates*.

    Priority:
    1. Exact ID match (case-sensitive, then case-insensitive)
    2. Namespace suffix match (``<ns>/<token>``), gated by ``allow_bare_suffix``
       and optional uniqueness (fail-closed when ambiguous across packs)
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

    if allow_bare_suffix or _is_skill_shaped_token(token):
        suffix_matches = [
            str(c.get("id", ""))
            for c in candidates
            if str(c.get("id", "")).lower().endswith(f"/{token_lower}")
        ]
        if len(suffix_matches) == 1 or (suffix_matches and not require_unique_suffix):
            return suffix_matches[0]
        if len(suffix_matches) > 1 and require_unique_suffix:
            return None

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


def _normalize_verb_token(raw_token: str) -> tuple[str | None, bool]:
    """Strip an optional ``skill:`` namespace prefix and validate the identifier.

    Returns ``(token, had_prefix_marker)``.
    """
    if not raw_token.isascii():
        return None, False
    had_marker = False
    token = raw_token.strip()
    if ":" in token:
        prefix, rest = token.split(":", 1)
        if not prefix.isascii() or not rest:
            return None, False
        token = rest.strip()
        had_marker = True
    if not _is_valid_skill_token(token):
        return None, False
    return token, had_marker


def extract_explicit_skill_token(query: str) -> str | None:
    """Extract a syntactically explicit ASCII skill token from *query* (no candidate check).

    Used by ``IntentInterceptor`` to fast-path explicit skill invocations before
    candidates are loaded. To avoid hijacking ordinary prose ("run 2 parallel
    agents", "run unit tests and then deploy"), candidate-free extraction accepts:
    - Explicit sigils: ``/skill``, ``!skill``, ``@skill`` (valid ASCII identifier)
    - Affirmative verb clauses (``use``, ``调用``, ``使用``, ``用``) ONLY when paired
      with an explicit ``skill``/``技能``/``skill:`` marker OR a skill-shaped
      identifier (contains ``/``, ``-``, or ``_``).
    """
    stripped = query.strip()
    if not stripped:
        return None

    # /skill (exclude /vibe-* built-in slash commands handled separately)
    if stripped.startswith("/") and not stripped.startswith("/vibe-"):
        slash_name = stripped[1:].split()[0] if len(stripped) > 1 else ""
        if _is_valid_skill_token(slash_name):
            return slash_name.lower()
        return None

    for prefix_re in (EXPLICIT_PREFIX_PATTERN, EXPLICIT_AT_PATTERN):
        m = prefix_re.match(stripped)
        if m:
            token = m.group(1).strip()
            if _is_valid_skill_token(token):
                return token.lower()
            return None

    _interception_en_verb = re.compile(
        r"\buse\s+(?:(skill)\s+)?([a-zA-Z][\w\-/:]*)",
        re.IGNORECASE,
    )
    for clause in intent_clauses(stripped):
        for verb_re in (_interception_en_verb, EXPLICIT_CN_VERB_PATTERN):
            for m in verb_re.finditer(clause):
                explicit_marker = bool(m.group(1))
                token, colon_marker = _normalize_verb_token(m.group(2))
                if token is None:
                    continue
                if explicit_marker or colon_marker or _is_skill_shaped_token(token):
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
        if _is_valid_skill_token(slash_name):
            resolved = _resolve_candidate_id(slash_name, candidates, allow_dash_suffix=True)
            if resolved is not None:
                return resolved, remainder

    # Priority 1: !skill_id or @skill_id prefix
    for prefix_re in (EXPLICIT_PREFIX_PATTERN, EXPLICIT_AT_PATTERN):
        match = prefix_re.match(stripped)
        if match:
            token = match.group(1).strip()
            cleaned_query = (match.group(2) or "").strip()
            if _is_valid_skill_token(token):
                resolved = _resolve_candidate_id(
                    token,
                    candidates,
                    allow_dash_suffix=False,
                    allow_bare_suffix=True,
                    require_unique_suffix=True,
                )
                if resolved is not None:
                    return resolved, cleaned_query

    # Priority 2: Affirmative English / Chinese verb invocation inside intent clauses.
    # Bare single-word suffixes (e.g. "run review", "use plan") only resolve via
    # suffix matching when accompanied by an explicit "skill"/"技能"/"skill:" marker;
    # otherwise exact ID or skill-shaped (ns/name, hyphenated) unique suffix is required
    # so normal prose cannot hijack Layer-0 EXPLICIT onto an arbitrary external pack.
    for clause in intent_clauses(query):
        for verb_re in (EXPLICIT_VERB_PATTERN, EXPLICIT_CN_VERB_PATTERN):
            for match in verb_re.finditer(clause):
                explicit_marker = bool(match.group(1))
                raw_token = match.group(2).strip()
                token, colon_marker = _normalize_verb_token(raw_token)
                if token is None:
                    continue
                allow_bare = explicit_marker or colon_marker
                resolved = _resolve_candidate_id(
                    token,
                    candidates,
                    allow_dash_suffix=False,
                    allow_bare_suffix=allow_bare,
                    require_unique_suffix=True,
                )
                if resolved is not None:
                    return resolved, query

    return None, None
