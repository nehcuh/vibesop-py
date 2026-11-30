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


class TestCacheWiringInvariants:
    """Batch 2 (T2): dead CacheManager must not be wired on hot routing path,
    cache path helpers must not double .vibe/, and matcher caches must be safe."""

    def test_router_factory_and_unified_do_not_import_dead_cache_manager(self) -> None:
        for rel in ("core/routing/router_factory.py", "core/routing/unified.py"):
            imports = _imported_from(SRC_ROOT / rel)
            assert ("vibesop.core.routing.cache", "CacheManager") not in imports, (
                f"{rel} must not re-wire deprecated CacheManager"
            )

    def test_get_cache_path_never_doubles_vibe_dir(self, tmp_path: Path) -> None:
        from vibesop.utils.helpers import get_cache_path

        cache_path = get_cache_path(tmp_path)
        assert cache_path == tmp_path / ".vibe" / "cache"
        assert ".vibe/.vibe" not in cache_path.as_posix()

    def test_keyword_matcher_cache_is_pool_scoped_and_bounded(self) -> None:
        from vibesop.core.matching.strategies import KeywordMatcher, MatcherConfig

        matcher = KeywordMatcher(MatcherConfig(min_confidence=0.1, use_cache=True))
        pool_a = [
            {"id": "skill-a", "name": "debug", "description": "debug sql", "keywords": ["debug"]}
        ]
        pool_b = [
            {"id": "skill-b", "name": "debug", "description": "debug sql", "keywords": ["debug"]}
        ]

        res_a = matcher.match("debug sql", pool_a)
        res_b = matcher.match("debug sql", pool_b)
        assert [r.skill_id for r in res_a] == ["skill-a"]
        assert [r.skill_id for r in res_b] == ["skill-b"]

    def test_tfidf_matcher_caches_candidate_vectors_on_fit(self) -> None:
        from vibesop.core.matching.strategies import MatcherConfig, TFIDFMatcher

        matcher = TFIDFMatcher(MatcherConfig(min_confidence=0.05, use_cache=True))
        pool = [
            {"id": "skill-a", "name": "postgres", "description": "debug postgres deadlock"},
            {"id": "skill-b", "name": "docker", "description": "build container image"},
        ]
        matcher.fit(pool)
        assert "skill-a" in matcher._candidate_vectors
        assert "skill-b" in matcher._candidate_vectors
