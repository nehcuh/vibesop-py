"""Extract the first balanced JSON object from LLM text output.

LLMs routinely wrap JSON in markdown fences or surround it with prose. A
naive ``\\{[^{}]*\\}`` regex cannot match objects that themselves contain
nested objects or arrays-of-objects — the character class ``[^{}]`` rejects
any inner brace, so it returns the first inner ``{...}`` instead of the
whole object (silently corrupting downstream parsing). This helper tracks
brace depth to find the matching close, preferring a ```json fence when
present.
"""

from __future__ import annotations

import re

# Matches a ```json (or bare ```) markdown fence block.
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def _scan_balanced_object(text: str) -> str | None:
    """Find the first string-aware balanced ``{...}`` object in *text*."""
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    in_string = False
    escaped = False
    for i, ch in enumerate(text[start:], start):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return None


def extract_first_json_object(content: str) -> str | None:
    """Return the first balanced ``{...}`` JSON object found in *content*.

    Preference order:
    1. A balanced ``{...}`` object inside a ```` ```json ... ``` ```` fence
       (scanned with string-aware brace tracking so trailing comments, multiple
       objects, or non-JSON fences never corrupt extraction).
    2. The first balanced ``{...}`` tracked by string-aware brace depth in
       *content* (handles prose-wrapped JSON and JSON strings containing
       triple backticks).

    Returns ``None`` if no balanced object is found. The result is **not**
    validated as JSON — callers should ``json.loads`` it and handle parse
    errors.
    """
    for fence_match in _CODE_FENCE_RE.finditer(content):
        candidate = _scan_balanced_object(fence_match.group(1))
        if candidate is not None:
            return candidate
    return _scan_balanced_object(content)
