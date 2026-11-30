"""Machine-enforced architectural invariants preventing entropy regression.

Each test in this suite corresponds to a consolidated canonical implementation
established in ADR-006. If a future contributor or Agent re-introduces a
divergent copy, dead wiring, or known anti-pattern, CI fails immediately.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "vibesop"


def _imported_from(path: Path) -> set[tuple[str, str]]:
    """Return {(module, imported_name)} for all ImportFrom nodes in *path*."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imports: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                imports.add((node.module, alias.name))
    return imports


class TestQueryNormalizationSingleSource:
    """Batch 1 (T1): cache & tracker modules must reuse canonical query normalizers."""

    def test_triage_cache_uses_canonical_normalize_query(self) -> None:
        imports = _imported_from(SRC_ROOT / "core" / "routing" / "triage_cache.py")
        assert ("vibesop.core.observability.task_id", "normalize_query") in imports

    def test_market_cache_uses_canonical_normalize_query(self) -> None:
        imports = _imported_from(SRC_ROOT / "market" / "cache.py")
        assert ("vibesop.core.observability.task_id", "normalize_query") in imports

    def test_missed_query_tracker_reuses_miss_counter_normalizer(self) -> None:
        imports = _imported_from(SRC_ROOT / "core" / "skills" / "missed_query_tracker.py")
        assert ("vibesop.core.skills.miss_counter", "normalize_miss_query") in imports
