"""Machine-enforced architectural invariants preventing entropy regression.

Each test in this suite corresponds to a consolidated canonical implementation
established in ADR-006. If a future contributor or Agent re-introduces a
divergent copy, dead wiring, or known anti-pattern, CI fails immediately.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "vibesop"


def _imported_from(path: Path) -> set[tuple[str, str]]:
    """Return {(module, imported_name)} for Import and ImportFrom (incl. relative) in *path*."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    rel_parts = path.relative_to(SRC_ROOT).with_suffix("").parts
    pkg_parts = ("vibesop", *rel_parts[:-1])
    imports: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add((alias.name, "*"))
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                base = pkg_parts[: len(pkg_parts) - (node.level - 1)]
                mod = ".".join((*base, node.module)) if node.module else ".".join(base)
            else:
                mod = node.module or ""
            if mod:
                for alias in node.names:
                    imports.add((mod, alias.name))
    return imports


class TestQueryNormalizationSingleSource:
    """Batch 1 (T1): cache & tracker modules must reuse canonical query normalizers
    while preserving technical symbols where semantically required (market search)."""

    def test_triage_cache_uses_canonical_normalize_query(self) -> None:
        imports = _imported_from(SRC_ROOT / "core" / "routing" / "triage_cache.py")
        assert ("vibesop.core.observability.task_id", "normalize_query") in imports

    def test_market_cache_preserves_technical_symbols(self) -> None:
        from vibesop.market.cache import normalize_query

        assert normalize_query("C++") != normalize_query("C#")
        assert normalize_query("C++") != normalize_query("C")
        assert normalize_query("  C++  ") == normalize_query("c++")

    def test_missed_query_tracker_reuses_miss_counter_normalizer(self) -> None:
        imports = _imported_from(SRC_ROOT / "core" / "skills" / "missed_query_tracker.py")
        assert ("vibesop.core.skills.miss_counter", "normalize_miss_query") in imports


class TestCacheWiringInvariants:
    """Batch 2 (T2): dead CacheManager must not be wired on hot routing path,
    cache path helpers must not double .vibe/, and matcher caches must be safe."""

    def test_router_factory_and_unified_do_not_import_dead_cache_manager(self) -> None:
        for rel in ("core/routing/router_factory.py", "core/routing/unified.py"):
            imports = _imported_from(SRC_ROOT / rel)
            assert not any(mod == "vibesop.core.routing.cache" for mod, _ in imports), (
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

        # Verify bounded LRU eviction past _MAX_CACHE_SIZE.
        for i in range(matcher._MAX_CACHE_SIZE + 25):
            matcher.match(f"debug sql query {i}", pool_a)
        assert len(matcher._cache) <= matcher._MAX_CACHE_SIZE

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


class TestDecompositionSkillRecallInvariants:
    """Batch 3 (T3): decomposition skill shortlisting must reuse canonical bm25_recall
    and EmbeddingRecall writes must use per-PID atomic temp files."""

    def test_unified_router_reuses_bm25_recall_without_hardcoded_cjk_list(self) -> None:
        unified_path = SRC_ROOT / "core" / "routing" / "unified.py"
        imports = _imported_from(unified_path)
        assert ("vibesop.core.routing.lexical_recall", "bm25_recall") in imports
        source = unified_path.read_text(encoding="utf-8")
        assert "cjk_keywords" not in source

    def test_decomposition_skills_ranks_query_match_above_unrelated_review_skills(
        self, tmp_path: Path
    ) -> None:
        from vibesop.core.routing.unified import UnifiedRouter

        router = UnifiedRouter(project_root=tmp_path)
        candidates = [
            {
                "id": "generic/design-review-test",
                "description": "design review analyze test plan workflow",
                "keywords": ["design", "review", "test", "plan"],
                "priority": "P1",
            },
            {
                "id": "ops/helm-deploy",
                "description": "deploy kubernetes helm chart to cluster",
                "keywords": ["kubernetes", "helm"],
                "priority": "P2",
            },
        ]
        ranked = router.build_decomposition_skills(
            candidates=candidates,
            limit=2,
            query="deploy kubernetes helm chart",
        )
        assert ranked[0].startswith("ops/helm-deploy:")

    def test_triage_recall_sweeps_stale_pid_tmp_and_writes_atomically(self, tmp_path: Path) -> None:
        from vibesop.core.routing.triage_recall import EmbeddingRecall

        recall = EmbeddingRecall(tmp_path)
        stale_tmp = tmp_path / "skill_embeddings.999999.tmp"
        stale_tmp.write_text('{"partial": true', encoding="utf-8")

        recall._write_cache({"skill-a": {"content_hash": "abc", "model": "m", "embedding": [1.0]}})
        loaded = recall._read_cache()
        assert "skill-a" in loaded
        assert not stale_tmp.exists()
        assert list(tmp_path.glob("skill_embeddings.*.tmp")) == []


class TestRecommenderAndMultiIntentInvariants:
    """Batch 4 (T4): synthetic recommendations must never false-trigger MultiIntentDetector,
    and QuerySkillRecommender must not compare keywords directly against domain names."""

    def test_skill_recommender_does_not_compare_keywords_against_matched_domains(self) -> None:
        source = (SRC_ROOT / "integrations" / "skill_recommender.py").read_text(encoding="utf-8")
        assert "if kw in matched_domains" not in source

    def test_multi_intent_detector_ignores_synthetic_recommendation_alternatives(self) -> None:
        from vibesop.core.models import RoutingLayer, RoutingResult, SkillRoute
        from vibesop.core.orchestration.multi_intent_detector import MultiIntentDetector

        detector = MultiIntentDetector()
        result = RoutingResult(
            primary=SkillRoute(
                skill_id="builtin/systematic-debugging",
                confidence=0.65,
                layer=RoutingLayer.KEYWORD,
                source="builtin",
            ),
            alternatives=[
                SkillRoute(
                    skill_id="external/recommended-noise",
                    confidence=0.60,
                    layer=RoutingLayer.KEYWORD,
                    source="external",
                    metadata={"recommended": True},
                ),
                SkillRoute(
                    skill_id="external/discovery-noise",
                    confidence=0.58,
                    layer=RoutingLayer.KEYWORD,
                    source="external",
                    metadata={"discovery": True},
                ),
            ],
            routing_path=[RoutingLayer.KEYWORD],
            query="debug one issue",
            duration_ms=1.0,
        )
        assert detector.should_decompose("debug one issue", result) is False


class TestExplicitSkillParsingSingleSource:
    """Batch 5 (T5): explicit skill parsing must live in core/routing/explicit_layer.py."""

    def test_intent_interceptor_delegates_to_explicit_layer(self) -> None:
        imports = _imported_from(SRC_ROOT / "agent" / "runtime" / "intent_interceptor.py")
        assert ("vibesop.core.routing.explicit_layer", "extract_explicit_skill_token") in imports

    def test_patterns_reexports_explicit_patterns_from_explicit_layer(self) -> None:
        imports = _imported_from(SRC_ROOT / "core" / "orchestration" / "patterns.py")
        assert ("vibesop.core.routing.explicit_layer", "EXPLICIT_SKILL_PATTERNS") in imports

    def test_hyphenated_and_namespaced_slash_tokens_not_truncated(self) -> None:
        from vibesop.agent.runtime.intent_interceptor import IntentInterceptor

        interceptor = IntentInterceptor()
        assert interceptor._extract_explicit_skill("/code-review check") == "code-review"
        assert (
            interceptor._extract_explicit_skill("/builtin/session-end now") == "builtin/session-end"
        )


class TestSubAgentAndOrchestrationContractInvariants:
    """Batch 6 (T6): PARALLEL_KEYWORDS must stay disjoint from SEQUENTIAL_KEYWORDS,
    management skill filtering must use is_management_skill_id, and LightweightRouter
    must default to single-task adaptation when no plan_annotator is injected."""

    def test_parallel_and_sequential_keywords_are_disjoint(self) -> None:
        from vibesop.core.orchestration.patterns import PARALLEL_KEYWORDS, SEQUENTIAL_KEYWORDS

        overlap = PARALLEL_KEYWORDS & SEQUENTIAL_KEYWORDS
        assert not overlap, f"Sequential keywords leaked into PARALLEL_KEYWORDS: {overlap}"

    def test_plan_builder_uses_canonical_is_management_skill_id(self) -> None:
        pb_path = SRC_ROOT / "core" / "orchestration" / "plan_builder.py"
        imports = _imported_from(pb_path)
        assert ("vibesop.core.matching.strategies", "is_management_skill_id") in imports
        assert "_MANAGEMENT_SKILL_IDS" not in pb_path.read_text(encoding="utf-8")

    def test_lightweight_router_defaults_to_single_task_route_without_annotator(self) -> None:
        from unittest.mock import MagicMock

        from vibesop.core.models import RoutingLayer, RoutingResult, SkillRoute
        from vibesop.core.routing.lightweight_api import LightweightRouter

        lw = LightweightRouter()
        mock_router = MagicMock()
        mock_router.route.return_value = RoutingResult(
            primary=SkillRoute(
                skill_id="builtin/systematic-debugging",
                confidence=0.9,
                layer=RoutingLayer.KEYWORD,
                source="builtin",
            ),
            query="先分析日志再排查死锁",
            duration_ms=1.0,
        )
        lw._router = mock_router

        out = lw.route("先分析日志再排查死锁")
        assert out["mode"] == "single"
        assert out["skill_id"] == "builtin/systematic-debugging"
        mock_router.route.assert_called_once()
        mock_router.orchestrate.assert_not_called()


class TestRouterConfigAndLLMWiringInvariants:
    """Batch 7 (T7): routing_config setter must propagate to child services/matchers,
    resolve_llm must bridge llm_factory to orchestrator/decomposer, and
    enable_quality_boost=False must be honored."""

    def test_routing_config_setter_propagates_to_all_subcomponents(self, tmp_path: Path) -> None:
        from vibesop.core.config import RoutingConfig
        from vibesop.core.models import RoutingLayer
        from vibesop.core.routing.unified import UnifiedRouter

        router = UnifiedRouter(project_root=tmp_path)
        updated = router.routing_config.model_copy(
            update={
                "min_confidence": 0.12,
                "degradation_auto_threshold": 0.77,
                "use_cache": False,
                "enable_embedding": True,
                "ai_triage_circuit_breaker_failure_threshold": 7,
                "ai_triage_circuit_breaker_cooldown_seconds": 120,
            }
        )
        assert isinstance(updated, RoutingConfig)
        router.routing_config = updated

        assert router._triage_service.config.min_confidence == 0.12
        assert router._triage_service._circuit_breaker.failure_threshold == 7
        assert router._triage_service._circuit_breaker.cooldown_seconds == 120
        assert router._embedding_enabled is True
        assert any(layer == RoutingLayer.EMBEDDING for layer, _ in router._matchers)
        assert router._matcher_pipeline._config.min_confidence == 0.12
        assert router._optimization_service._config.min_confidence == 0.12
        assert router._degradation_manager._auto_threshold == 0.77
        for _layer, matcher in router._matchers:
            m_cfg = getattr(matcher, "_config", None)
            if m_cfg is not None:
                assert m_cfg.min_confidence == 0.12
                assert m_cfg.use_cache is False

    def test_resolve_llm_invokes_llm_factory_and_respects_triage_env_disable(
        self, tmp_path: Path, monkeypatch: Any
    ) -> None:
        from unittest.mock import MagicMock

        from vibesop.core.routing.unified import UnifiedRouter

        monkeypatch.setenv("VIBE_AI_TRIAGE_ENABLED", "0")
        fake_llm = MagicMock()
        fake_llm.configured.return_value = True
        router = UnifiedRouter(project_root=tmp_path)
        router.set_llm_factory(lambda: fake_llm)

        resolved = router.resolve_llm()
        assert resolved is not None
        assert router._init_decomposer_llm() is resolved
        # Calling resolve_llm() for orchestration/decomposition must NOT bypass
        # VIBE_AI_TRIAGE_ENABLED=0 on TriageService.
        assert router._triage_service._llm is None
        assert router._triage_service.try_ai_triage("help me debug", []) is None

        # AST-verify Orchestrator resolves LLM via resolve_llm (direct call or
        # getattr(..., "resolve_llm", ...)) and instantiates ClassifierAgent once
        # (never reading self._router._llm directly).
        orch_path = SRC_ROOT / "core" / "routing" / "orchestrator.py"
        orch_tree = ast.parse(orch_path.read_text(encoding="utf-8"), filename=str(orch_path))
        resolve_refs = [
            n
            for n in ast.walk(orch_tree)
            if isinstance(n, ast.Call)
            and (
                (isinstance(n.func, ast.Attribute) and n.func.attr == "resolve_llm")
                or (
                    isinstance(n.func, ast.Name)
                    and n.func.id == "getattr"
                    and len(n.args) >= 2
                    and isinstance(n.args[1], ast.Constant)
                    and n.args[1].value == "resolve_llm"
                )
            )
        ]
        classifier_calls = [
            n
            for n in ast.walk(orch_tree)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "ClassifierAgent"
        ]
        direct_llm_reads = [
            n.lineno
            for n in ast.walk(orch_tree)
            if isinstance(n, ast.Attribute)
            and n.attr == "_llm"
            and isinstance(n.value, ast.Attribute)
            and n.value.attr == "_router"
        ]
        assert len(resolve_refs) >= 1
        assert len(classifier_calls) == 1
        assert not direct_llm_reads, f"Orchestrator reads _router._llm at lines {direct_llm_reads}"

        # Swapping llm_factory clears cached LLM from the previous factory.
        fake_llm2 = MagicMock()
        fake_llm2.configured.return_value = True
        router.set_llm_factory(lambda: fake_llm2)
        assert router.resolve_llm() is not resolved

    def test_quality_boost_respects_enable_quality_boost_false(self) -> None:
        from unittest.mock import MagicMock

        from vibesop.core.config import OptimizationConfig, RoutingConfig
        from vibesop.core.matching import MatchResult, MatcherType
        from vibesop.core.routing.optimization_service import OptimizationService

        svc = OptimizationService(
            config=RoutingConfig(enable_quality_boost=False),
            optimization_config=OptimizationConfig(),
            preference_booster=MagicMock(),
            cluster_index=MagicMock(),
            conflict_resolver=MagicMock(),
            get_instinct_learner=MagicMock(),
        )
        m = MatchResult(
            skill_id="builtin/code-review",
            confidence=0.8,
            matcher_type=MatcherType.KEYWORD,
        )
        out = svc._apply_quality_boost([m])
        assert out == [m]
        assert svc._evaluator is None


class TestEmbeddingSingletonAndCosineSingleSource:
    """Batch 8 (T8): cosine similarity must have a single canonical implementation
    in core/matching/similarity.py, and all SentenceTransformer sites must share
    the process-level cached singleton loader."""

    def test_no_duplicate_cosine_similarity_definitions_outside_similarity_module(self) -> None:
        canonical = (SRC_ROOT / "core" / "matching" / "similarity.py").resolve()
        offenders: list[str] = []
        for py_file in sorted(SRC_ROOT.rglob("*.py")):
            if py_file.resolve() == canonical:
                continue
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and (
                    "cosine_similarity" in node.name or node.name in {"_cosine", "cosine"}
                ):
                    offenders.append(f"{py_file.relative_to(SRC_ROOT)}:{node.lineno}:{node.name}")
        assert not offenders, f"Duplicate cosine definitions found: {offenders}"

    def test_all_sentence_transformer_call_sites_use_cached_singleton(self) -> None:
        loader_file = (SRC_ROOT / "core" / "embedding_loader.py").resolve()
        direct_offenders: list[str] = []
        for py_file in sorted(SRC_ROOT.rglob("*.py")):
            if py_file.resolve() == loader_file:
                continue
            imports = _imported_from(py_file)
            if ("sentence_transformers", "SentenceTransformer") in imports or (
                "vibesop.core.embedding_loader",
                "load_sentence_transformer",
            ) in imports:
                direct_offenders.append(str(py_file.relative_to(SRC_ROOT)))
        assert not direct_offenders, (
            f"All SentenceTransformer loads must go through get_cached_sentence_transformer, "
            f"found direct imports in: {direct_offenders}"
        )

    def test_get_cached_sentence_transformer_returns_process_singleton_and_preserves_monkeypatch(
        self, monkeypatch: Any
    ) -> None:
        import sys
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from vibesop.core import embedding_loader
        from vibesop.core.embedding_loader import (
            clear_sentence_transformer_cache,
            get_cached_sentence_transformer,
        )

        sentinel = object()
        st_mock = MagicMock(return_value=sentinel)
        monkeypatch.setitem(
            sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=st_mock)
        )
        clear_sentence_transformer_cache()
        try:
            m1 = get_cached_sentence_transformer("test-model")
            m2 = get_cached_sentence_transformer("test-model")
            assert m1 is sentinel
            assert m2 is sentinel
            assert st_mock.call_count == 1

            # Monkeypatching load_sentence_transformer must work even when
            # sentence_transformers is absent/None in sys.modules.
            monkeypatch.setitem(sys.modules, "sentence_transformers", None)
            patched_sentinel = object()
            monkeypatch.setattr(
                embedding_loader, "load_sentence_transformer", lambda _name: patched_sentinel
            )
            assert get_cached_sentence_transformer("test-model") is patched_sentinel
        finally:
            clear_sentence_transformer_cache()


class TestCandidateDiscoveryAndSafetyInvariants:
    """Batch 9 (T9): CandidateManager disk cache must use atomic_writer, external
    roots must be audited and fingerprinted, and core packages must have no import cycles."""

    def test_candidate_disk_cache_uses_atomic_writer_not_raw_write_text(self) -> None:
        cm_path = SRC_ROOT / "core" / "routing" / "candidate_manager.py"
        tree = ast.parse(cm_path.read_text(encoding="utf-8"), filename=str(cm_path))
        save_fn = next(
            (
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.FunctionDef) and node.name == "_save_to_disk_cache"
            ),
            None,
        )
        assert save_fn is not None
        raw_write_calls = [
            node.lineno
            for node in ast.walk(save_fn)
            if isinstance(node, ast.Call)
            and (
                (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"write_text", "write_bytes", "write"}
                )
                or (isinstance(node.func, ast.Name) and node.func.id == "open")
            )
        ]
        assert not raw_write_calls, (
            f"_save_to_disk_cache must use vibesop.utils.atomic_writer, "
            f"found non-atomic write at lines {raw_write_calls}"
        )
        atomic_imports = [
            node
            for node in ast.walk(save_fn)
            if isinstance(node, ast.ImportFrom) and node.module == "vibesop.utils.atomic_writer"
        ]
        assert atomic_imports, "_save_to_disk_cache must import from vibesop.utils.atomic_writer"

    def test_candidate_build_search_paths_does_not_include_external_roots(
        self, tmp_path: Path
    ) -> None:
        from vibesop.core.routing.candidate_manager import CandidateManager
        from vibesop.core.skills.external_loader import ExternalSkillLoader

        mgr = CandidateManager(tmp_path)
        local_roots = {p.resolve() for p in mgr._build_search_paths()}
        ext_roots = {p.resolve() for p in ExternalSkillLoader.EXTERNAL_PATHS}
        overlap = local_roots & ext_roots
        assert not overlap, (
            f"_build_search_paths must not bypass ExternalSkillLoader with external roots: {overlap}"
        )

    def test_no_circular_import_on_cli_or_orchestration_entrypoint(self) -> None:
        import subprocess
        import sys

        for mod in ("vibesop.core.orchestration", "vibesop.cli.main"):
            proc = subprocess.run(
                [sys.executable, "-c", f"import {mod}"],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, f"Fresh import of {mod} failed:\n{proc.stderr}"


class TestMatcherIdfAndTokenizerInvariants:
    """Batch 10 (T10): KeywordMatcher and TFIDFMatcher must share
    IDFTable.build_for_anchor_gate; LevenshteinMatcher and _layers._tokenize_query
    must delegate to canonical tokenize_cjk_bigrams."""

    def test_matchers_share_idf_anchor_gate_builder_and_support_small_pools(self) -> None:
        from vibesop.core.matching.strategies import KeywordMatcher, TFIDFMatcher

        strat_path = SRC_ROOT / "core" / "matching" / "strategies.py"
        tree = ast.parse(strat_path.read_text(encoding="utf-8"), filename=str(strat_path))
        direct_build_calls = [
            n.lineno
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "build"
        ]
        anchor_gate_calls = [
            n.lineno
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "build_for_anchor_gate"
        ]
        assert not direct_build_calls, (
            f"strategies.py must use IDFTable.build_for_anchor_gate(), "
            f"found direct .build() at lines {direct_build_calls}"
        )
        assert len(anchor_gate_calls) >= 2, (
            "Both KeywordMatcher.warm_up and TFIDFMatcher.fit must call build_for_anchor_gate()"
        )

        # Small pool (N=4 < 8): both KeywordMatcher and TFIDFMatcher disable anchor IDF
        candidates = [
            {
                "id": "custom/sql-deadlock",
                "name": "sql-deadlock",
                "description": "Diagnose PostgreSQL transaction deadlock and lock contention",
                "keywords": ["postgresql", "deadlock", "lock", "transaction"],
            },
            {
                "id": "custom/css-layout",
                "name": "css-layout",
                "description": "Fix flexbox grid styling issues",
                "keywords": ["css", "flexbox", "grid"],
            },
            {
                "id": "custom/docker-build",
                "name": "docker-build",
                "description": "Optimize container multi-stage image layers",
                "keywords": ["docker", "container", "dockerfile"],
            },
            {
                "id": "custom/k8s-helm",
                "name": "k8s-helm",
                "description": "Deploy helm charts on kubernetes clusters",
                "keywords": ["kubernetes", "helm", "k8s"],
            },
        ]
        kw = KeywordMatcher()
        kw.warm_up(candidates)
        assert kw._idf is None
        tfidf = TFIDFMatcher()
        tfidf.fit(candidates)
        assert tfidf._idf is None
        matches = tfidf.match("diagnose postgresql transaction deadlock", candidates)
        assert matches and matches[0].skill_id == "custom/sql-deadlock"

        # Large enough pool (N=8): anchor IDF activates consistently on both matchers
        pool8 = candidates + [
            {
                "id": f"custom/extra-{i}",
                "name": f"extra-{i}",
                "description": f"Extra skill {i}",
                "keywords": [f"kw{i}"],
            }
            for i in range(4)
        ]
        kw.warm_up(pool8)
        tfidf.fit(pool8)
        assert kw._idf is not None
        assert tfidf._idf is not None

    def test_levenshtein_and_index_layer_share_cjk_bigram_tokenizer(self) -> None:
        from vibesop.core.matching.strategies import LevenshteinMatcher
        from vibesop.core.routing._layers import _tokenize_query

        for rel in ("core/matching/strategies.py", "core/routing/_layers.py"):
            imports = _imported_from(SRC_ROOT / rel)
            assert ("vibesop.core.matching.tokenizers", "tokenize_cjk_bigrams") in imports, (
                f"{rel} must import canonical tokenize_cjk_bigrams"
            )

        lev = LevenshteinMatcher()
        tokens = lev._tokenize("帮我排查数据库死锁问题")
        assert "数据" in tokens and "死锁" in tokens
        assert "帮我排查数据库死锁问题" not in tokens

        # snake_case preserves compound + sub-parts; pure underscores rejected; multilingual works
        snake_tokens = lev._tokenize("code_review ___ résumé テスト")
        assert "code_review" in snake_tokens and "review" in snake_tokens
        assert "___" not in snake_tokens
        assert "résumé" in snake_tokens
        assert "テス" in snake_tokens

        idx_tokens = _tokenize_query("升级 http2 和 k8s_v2 架构")
        assert "http2" in idx_tokens
        assert "k8s_v2" in idx_tokens and "k8s" in idx_tokens
        assert "升级" in idx_tokens and "架构" in idx_tokens


class TestOrchestrationSingleSourceInvariants:
    """Batch 11 (T11): ROLE_DEFAULT_SKILLS must live solely in skill_composer.py,
    LLM JSON extraction must use vibesop.utils.json_extract.extract_first_json_object,
    and ClassifierAgent must reuse SemanticIntentAnalyzer / accept precomputed IntentAnalysis."""

    def test_role_default_skills_single_source_and_all_roles_aligned(self) -> None:
        from vibesop.core.orchestration.semantic_intent_analyzer import SemanticIntentAnalyzer
        from vibesop.core.orchestration.skill_composer import ROLE_DEFAULT_SKILLS

        sia_path = SRC_ROOT / "core" / "orchestration" / "semantic_intent_analyzer.py"
        imports = _imported_from(sia_path)
        assert ("vibesop.core.orchestration.skill_composer", "infer_skills_for_role") in imports, (
            "semantic_intent_analyzer.py must import infer_skills_for_role from skill_composer"
        )

        analyzer = SemanticIntentAnalyzer()
        resolved = analyzer._skills_for_roles(list(ROLE_DEFAULT_SKILLS))
        assert resolved == ROLE_DEFAULT_SKILLS
        assert "api-doc" in ROLE_DEFAULT_SKILLS["documenter"]

    def test_orchestration_uses_canonical_extract_first_json_object(self) -> None:
        from vibesop.core.orchestration.classifier import ClassifierAgent
        from vibesop.core.orchestration.semantic_intent_analyzer import SemanticIntentAnalyzer
        from vibesop.utils.json_extract import extract_first_json_object

        for rel in (
            "core/orchestration/semantic_intent_analyzer.py",
            "core/orchestration/classifier.py",
            "core/orchestration/collaboration_protocol.py",
        ):
            imports = _imported_from(SRC_ROOT / rel)
            assert ("vibesop.utils.json_extract", "extract_first_json_object") in imports, (
                f"{rel} must import extract_first_json_object from vibesop.utils.json_extract"
            )

        # String-embedded closing braces, trailing comments in fences, and fenced step responses
        assert extract_first_json_object('```json\n{"a": 1}\n// note\n```') == '{"a": 1}'
        assert (
            extract_first_json_object('```json\n{"a": "fix ``` block"}\n```')
            == '{"a": "fix ``` block"}'
        )

        payload = (
            'Here is the result: {"complexity": "simple", "reasoning": "fix } brace bug", '
            '"facets": ["test"], "suggested_roles": ["tester"], "squad_needed": false, '
            '"collaboration_protocol": "sequential", "per_agent_skills": {}, "handoff_points": []}'
        )
        parsed = SemanticIntentAnalyzer()._parse_response(payload)
        assert parsed.reasoning == "fix } brace bug"

        cls_payload = (
            'Output: {"pattern": "fan_out", "confidence": 0.9, '
            '"reasoning": "handles } safely", "task_type": "review"}'
        )
        cls_res = ClassifierAgent()._parse_llm_response(cls_payload, "review")
        assert cls_res.reasoning == "handles } safely"

        step_res = ClassifierAgent()._parse_step_response(
            'Sure!\n```json\n{"role": "reviewer", "confidence": 0.9}\n```'
        )
        assert step_res == {"role": "reviewer", "confidence": 0.9}

    def test_classifier_reuses_analyzer_cache_and_precomputed_intent_analysis(self) -> None:
        from unittest.mock import MagicMock

        from vibesop.core.models import IntentAnalysis, WorkflowPattern
        from vibesop.core.orchestration.classifier import ClassifierAgent

        mock_analyzer = MagicMock()
        classifier = ClassifierAgent(semantic_analyzer=mock_analyzer)
        precomputed = IntentAnalysis(
            complexity="multi_agent",
            facets=["security_audit"],
            suggested_roles=["architect", "red_team"],
            squad_needed=True,
            collaboration_protocol="red_team",
            per_agent_skills={"red_team": ["security_audit"]},
            handoff_points=[],
            confidence=0.92,
            reasoning="precomputed",
        )
        res = classifier.classify(
            "run multi-agent security review",
            intent_analysis=precomputed,
        )
        assert res.pattern == WorkflowPattern.RED_TEAM
        mock_analyzer.analyze.assert_not_called()
        # Mutating returned metadata must not poison precomputed IntentAnalysis
        res.metadata["intent_analysis"]["facets"].append("mutated")
        assert precomputed.facets == ["security_audit"]

        # Repeated classify() on same ClassifierAgent reuses cached SemanticIntentAnalyzer
        real_cls = ClassifierAgent()
        real_cls.classify("run multi-agent architecture review")
        assert len(real_cls._semantic_analyzer._cache) == 1
        real_cls.classify("run multi-agent architecture review")
        assert len(real_cls._semantic_analyzer._cache) == 1


class TestCircuitBreakerPersistenceInvariants:
    """Batch 12 (T12): TriageService must wire persistent storage_dir into
    TriageCircuitBreaker so CLI/Hook invocations share failure/cooldown state."""

    def test_triage_service_wires_persistent_circuit_breaker(self, tmp_path: Path) -> None:
        from unittest.mock import MagicMock

        from vibesop.core.config import RoutingConfig
        from vibesop.core.routing.triage_service import TriageService

        vibe_dir = tmp_path / ".vibe"
        ts1 = TriageService(
            config=RoutingConfig(ai_triage_circuit_breaker_failure_threshold=2),
            cost_tracker=MagicMock(),
            prefilter=MagicMock(),
            storage_dir=vibe_dir,
        )
        assert ts1._circuit_breaker.storage_dir == vibe_dir
        ts1._circuit_breaker.record_failure(reason="err1")
        ts1._circuit_breaker.record_failure(reason="err2")

        ts2 = TriageService(
            config=RoutingConfig(ai_triage_circuit_breaker_failure_threshold=2),
            cost_tracker=MagicMock(),
            prefilter=MagicMock(),
            storage_dir=vibe_dir,
        )
        assert ts2._circuit_breaker.can_execute() is False

    def test_circuit_breaker_uses_atomic_writer_and_cross_process_lock(self) -> None:
        cb_path = SRC_ROOT / "core" / "routing" / "circuit_breaker.py"
        imports = _imported_from(cb_path)
        assert ("vibesop.utils.atomic_writer", "write_text") in imports
        assert ("vibesop.utils.file_lock", "cross_process_lock") in imports

        tree = ast.parse(cb_path.read_text(encoding="utf-8"), filename=str(cb_path))
        non_atomic_writes = [
            n.lineno
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and (
                (
                    isinstance(n.func, ast.Attribute)
                    and n.func.attr in {"write_text", "write_bytes", "write"}
                )
                or (isinstance(n.func, ast.Name) and n.func.id == "open")
            )
        ]
        assert not non_atomic_writes, (
            f"circuit_breaker.py must only write via atomic_writer, "
            f"found raw writes at lines {non_atomic_writes}"
        )


class TestCandidateSearchTextAndCliJsonInvariants:
    """Batch 13 (T13): semantic recall & embedding matching must share canonical
    candidate_search_text(), and get_llm_for_understanding() / vibe route --json
    must never pollute machine-readable JSON output with console prints."""

    def test_semantic_recall_and_embedding_matcher_share_candidate_search_text(self) -> None:
        from vibesop.core.matching.strategies import EmbeddingMatcher
        from vibesop.core.matching.tokenizers import candidate_search_text
        from vibesop.core.routing.triage_recall import EmbeddingRecall

        for rel in (
            "core/routing/triage_recall.py",
            "core/routing/lexical_recall.py",
            "core/matching/strategies.py",
            "core/observability/promote_verifier.py",
        ):
            path = SRC_ROOT / rel
            imports = _imported_from(path)
            assert ("vibesop.core.matching.tokenizers", "candidate_search_text") in imports, (
                f"{rel} must import canonical candidate_search_text"
            )
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            calls = [
                n
                for n in ast.walk(tree)
                if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Name)
                and n.func.id == "candidate_search_text"
            ]
            assert calls, f"{rel} imports candidate_search_text but never calls it"

        sample = {
            "id": "builtin/sql-debug",
            "name": "SQL Deadlock Debugger",
            "description": "Diagnose database lock waits",
            "intent": "Resolve PostgreSQL deadlocks",
            "triggers": ["deadlock", "lock timeout"],
            "keywords": ["postgres", "mutex"],
            "scenarios": ["db-incident"],
        }
        expected = candidate_search_text(sample)
        assert EmbeddingRecall._candidate_text(sample) == expected
        assert EmbeddingMatcher()._candidate_to_text(sample) == expected
        for field in (
            "builtin/sql-debug",
            "SQL Deadlock Debugger",
            "deadlock",
            "postgres",
            "db-incident",
        ):
            assert field in expected

        # Edge cases: None fields, duplicate id==name, whitespace, str/set values
        edge = {
            "id": "  my/skill  ",
            "name": "my/skill",
            "description": None,
            "intent": "   ",
            "triggers": "run check",
            "keywords": {"zeta", "alpha"},
            "scenarios": ["  "],
        }
        assert candidate_search_text(edge) == "my/skill run check alpha zeta"

    def test_get_llm_for_understanding_does_not_console_print(self) -> None:
        cfg_path = SRC_ROOT / "core" / "llm_config.py"
        tree = ast.parse(cfg_path.read_text(encoding="utf-8"), filename=str(cfg_path))
        fn = next(
            (
                n
                for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef) and n.name == "get_llm_for_understanding"
            ),
            None,
        )
        assert fn is not None
        print_calls = [
            n.lineno
            for n in ast.walk(fn)
            if isinstance(n, ast.Call)
            and (
                (isinstance(n.func, ast.Attribute) and n.func.attr == "print")
                or (isinstance(n.func, ast.Name) and n.func.id == "print")
            )
        ]
        assert not print_calls, (
            f"get_llm_for_understanding() must use logger.debug(), "
            f"found console/print calls at lines {print_calls}"
        )

    def test_cli_route_json_minimal_outputs_pure_parseable_json(self, tmp_path: Path) -> None:
        import json
        import os
        import subprocess
        import sys

        isolated_env = {
            k: v
            for k, v in os.environ.items()
            if not k.endswith("_API_KEY")
            and k not in {"CLAUDECODE", "CLAUDE_CODE", "ANTHROPIC_MODEL", "OPENAI_BASE_URL"}
        }
        isolated_env["HOME"] = str(tmp_path)
        isolated_env["VIBE_AI_TRIAGE_ENABLED"] = "0"

        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "vibesop.cli.main",
                "route",
                "帮我排查数据库死锁问题",
                "--json",
                "--minimal",
            ],
            cwd=tmp_path,
            env=isolated_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"CLI exited {proc.returncode}: {proc.stderr}"
        parsed = json.loads(proc.stdout)
        assert isinstance(parsed, dict)
        assert "skill_id" in parsed
        for banner in (
            "Using Agent's LLM",
            "Using env LLM",
            "Using default LLM",
            "Using VibeSOP config",
        ):
            assert banner not in proc.stdout
            assert banner not in proc.stderr


class TestExceptionsAndPublicExportsInvariants:
    """Batch 14 (T14): core/exceptions.py must export every VibeSOPError subclass
    without shadowing Python builtins, and canonical routing/matching modules
    must declare valid __all__ exports."""

    def test_all_vibesop_exceptions_exported_and_no_builtin_shadowing(self) -> None:
        import builtins

        from vibesop.core import exceptions

        exc_path = SRC_ROOT / "core" / "exceptions.py"
        tree = ast.parse(exc_path.read_text(encoding="utf-8"), filename=str(exc_path))
        defined_classes = {node.name for node in tree.body if isinstance(node, ast.ClassDef)}
        exported = set(exceptions.__all__)

        missing = defined_classes - exported
        assert not missing, f"core/exceptions.py classes missing from __all__: {sorted(missing)}"

        shadowed = exported & set(dir(builtins))
        assert not shadowed, (
            f"core/exceptions.py __all__ shadows Python builtins: {sorted(shadowed)}"
        )

        # 1-version backward-compat alias preserved for explicit imports
        assert exceptions.PermissionError is exceptions.VibePermissionError

    def test_canonical_routing_and_matching_modules_declare_valid_dunder_all(self) -> None:
        import importlib

        modules = (
            "vibesop.core.exceptions",
            "vibesop.core.embedding_loader",
            "vibesop.core.vector_store",
            "vibesop.core.matching.idf",
            "vibesop.core.matching.similarity",
            "vibesop.core.matching.strategies",
            "vibesop.core.matching.tokenizers",
            "vibesop.core.routing.candidate_manager",
            "vibesop.core.routing.circuit_breaker",
            "vibesop.core.routing.explicit_layer",
            "vibesop.core.routing.lexical_recall",
            "vibesop.core.routing.triage_cache",
            "vibesop.core.routing.triage_recall",
            "vibesop.core.routing.triage_service",
        )
        for mod_name in modules:
            mod = importlib.import_module(mod_name)
            exported = getattr(mod, "__all__", None)
            assert isinstance(exported, list) and exported, (
                f"{mod_name} must define a non-empty __all__"
            )
            assert len(exported) == len(set(exported)), (
                f"{mod_name}.__all__ contains duplicate entries: {exported}"
            )
            for sym in exported:
                assert hasattr(mod, sym), f"{mod_name}.__all__ lists missing symbol {sym!r}"

    def test_canonical_implementations_doc_symbols_all_resolve(self) -> None:
        import importlib
        import re

        doc_path = SRC_ROOT.parent.parent / "docs" / "architecture" / "canonical-implementations.md"
        text = doc_path.read_text(encoding="utf-8")
        # Extract all backtick-quoted `vibesop.<dotted.path>` references in section 1 table
        table_section = text.split("## 2.", maxsplit=1)[0]
        refs = sorted(set(re.findall(r"`(vibesop\.[a-zA-Z0-9_.]+)(?:\([^`]*\))?`", table_section)))
        assert refs, (
            "Expected canonical vibesop.* symbol references in canonical-implementations.md"
        )

        unresolved: list[str] = []
        for ref in refs:
            # Try importing as a module first; otherwise peel off attributes from the right
            parts = ref.split(".")
            resolved = False
            for split_idx in range(len(parts), 1, -1):
                mod_name = ".".join(parts[:split_idx])
                attrs = parts[split_idx:]
                try:
                    obj: Any = importlib.import_module(mod_name)
                except ImportError:
                    continue
                ok = True
                for attr in attrs:
                    if not hasattr(obj, attr):
                        ok = False
                        break
                    obj = getattr(obj, attr)
                if ok:
                    resolved = True
                    break
            if not resolved:
                unresolved.append(ref)
        assert not unresolved, (
            f"canonical-implementations.md lists unresolved vibesop symbols: {unresolved}"
        )

    def test_dead_routing_config_knobs_removed_but_legacy_configs_tolerated(self) -> None:
        from vibesop.core.config.manager import RoutingConfig

        assert "default_strategy" not in RoutingConfig.model_fields
        assert "degradation_fallback_always_ask" not in RoutingConfig.model_fields
        # Legacy TOML/YAML configs passing removed keys must still parse via TolerantConfig
        legacy = RoutingConfig.model_validate(
            {"default_strategy": "parallel", "degradation_fallback_always_ask": False}
        )
        assert legacy.degradation_enabled is True

    def test_single_canonical_prompt_chain_generator_class_definition(self) -> None:
        import pytest

        from vibesop.core import prompt_chain
        from vibesop.core.orchestration.prompt_chain_generator import PromptChainGenerator
        from vibesop.core.prompt_chain import FeaturePhaseChainGenerator

        # Exactly one `class PromptChainGenerator` across the entire codebase
        canonical = (SRC_ROOT / "core" / "orchestration" / "prompt_chain_generator.py").resolve()
        offenders: list[str] = []
        for py_file in sorted(SRC_ROOT.rglob("*.py")):
            if py_file.resolve() == canonical:
                continue
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef) and node.name == "PromptChainGenerator":
                    offenders.append(f"{py_file.relative_to(SRC_ROOT)}:{node.lineno}")
        assert not offenders, f"Duplicate class PromptChainGenerator found: {offenders}"
        assert PromptChainGenerator is not FeaturePhaseChainGenerator
        # 1-version deprecated alias emits DeprecationWarning and resolves cleanly
        from vibesop.core.prompt_chain import generator as prompt_chain_gen

        with pytest.warns(DeprecationWarning, match="FeaturePhaseChainGenerator"):
            assert prompt_chain.PromptChainGenerator is FeaturePhaseChainGenerator
        with pytest.warns(DeprecationWarning, match="FeaturePhaseChainGenerator"):
            assert prompt_chain_gen.PromptChainGenerator is FeaturePhaseChainGenerator


class TestArchivedOrchestrationBoundaryInvariants:
    """ADR-007: archived heavy-orchestration modules must emit DeprecationWarning
    and must not gain any new callers in hooks/, adapters/, core/routing/, or cli/."""

    # Scoped (relative_posix_path, archived_module) pairs for frozen legacy CLI wiring
    # (scheduled for removal/relocation in 9.0).
    _FROZEN_LEGACY_IMPORT_PAIRS = frozenset(
        {
            ("cli/commands/prompt_chain_cmd.py", "vibesop.core.prompt_chain"),
            ("cli/orchestration_report.py", "vibesop.core.orchestration.agent_capability"),
            ("cli/main.py", "vibesop.core.orchestration.role_templates"),
            ("cli/main.py", "vibesop.core.orchestration.agent_squad_composer"),
        }
    )

    # Re-exported archived symbols on vibesop.core.orchestration package root
    _ARCHIVED_ORCHESTRATION_ROOT_SYMBOLS = frozenset(
        {
            "WorkflowEngine",
            "TournamentRunner",
            "Reorchestrator",
            "ParallelScheduler",
            "PlanCommandHandler",
            "VerifierAgent",
            "CollaborationProtocol",
            "SequentialProtocol",
            "ParallelProtocol",
            "ReviewGateProtocol",
            "DebateProtocol",
            "create_protocol",
            "AgentSquadComposer",
            "RoleToPlatformMapper",
            "render_role_prompt",
            "execute_plan_sync",
            "verify_step_with_retry",
        }
    )

    def test_no_new_archived_orchestration_imports_in_core_surfaces(self) -> None:
        from vibesop.core.orchestration._deprecation import ARCHIVED_ORCHESTRATION_MODULES

        offenders: list[str] = []
        for sub in ("hooks", "adapters", "core/routing", "cli"):
            root = SRC_ROOT / sub
            if not root.exists():
                continue
            for py_file in sorted(root.rglob("*.py")):
                rel = py_file.relative_to(SRC_ROOT).as_posix()
                for mod, name in _imported_from(py_file):
                    qualified = f"{mod}.{name}" if name else mod
                    matched_mod: str | None = None
                    if mod in ARCHIVED_ORCHESTRATION_MODULES:
                        matched_mod = mod
                    elif qualified in ARCHIVED_ORCHESTRATION_MODULES:
                        matched_mod = qualified
                    elif (
                        mod == "vibesop.core.orchestration"
                        and name in self._ARCHIVED_ORCHESTRATION_ROOT_SYMBOLS
                    ):
                        matched_mod = f"{mod}.{name}"
                    if (
                        matched_mod is not None
                        and (rel, matched_mod) not in self._FROZEN_LEGACY_IMPORT_PAIRS
                    ):
                        offenders.append(f"{rel} -> {matched_mod}")
        assert not offenders, (
            f"New callers of ADR-007 archived orchestration modules are forbidden: {offenders}"
        )

    def test_archived_orchestration_classes_emit_deprecation_warning(self, tmp_path: Path) -> None:
        from unittest.mock import MagicMock

        import pytest

        from vibesop.core.orchestration.agent_capability import RoleToPlatformMapper
        from vibesop.core.orchestration.agent_squad_composer import AgentSquadComposer
        from vibesop.core.orchestration.collaboration_protocol import ReviewGateProtocol
        from vibesop.core.orchestration.commands import PlanCommandHandler
        from vibesop.core.orchestration.parallel_scheduler import ParallelScheduler
        from vibesop.core.orchestration.reorchestrator import Reorchestrator
        from vibesop.core.orchestration.role_templates import render_role_prompt
        from vibesop.core.orchestration.tournament import TournamentRunner
        from vibesop.core.orchestration.verifier import VerifierAgent
        from vibesop.core.orchestration.workflow_engine import WorkflowEngine
        from vibesop.core.prompt_chain import ContainerValidator, FeaturePhaseChainGenerator

        factories = [
            WorkflowEngine,
            lambda: TournamentRunner(MagicMock()),
            lambda: Reorchestrator(MagicMock()),
            lambda: ReviewGateProtocol(MagicMock()),
            AgentSquadComposer,
            RoleToPlatformMapper,
            lambda: render_role_prompt("reviewer", ["code-review"]),
            ParallelScheduler,
            lambda: PlanCommandHandler(MagicMock(), MagicMock()),
            lambda: VerifierAgent(MagicMock()),
            lambda: FeaturePhaseChainGenerator(project_root=tmp_path),
            lambda: ContainerValidator(project_root=tmp_path),
        ]
        for factory in factories:
            with pytest.warns(DeprecationWarning, match="ADR-007"):
                factory()


class TestUnifiedEmbeddingBackendAndVectorStoreInvariants:
    """Item 2: Only core/embedding_loader.py may import fastembed or sentence_transformers,
    and only core/vector_store.py may directly persist .npz vector archives."""

    def test_no_direct_fastembed_or_sentence_transformer_imports_outside_loader(self) -> None:
        offenders: list[str] = []
        allowed = SRC_ROOT / "core" / "embedding_loader.py"
        for py_file in sorted(SRC_ROOT.rglob("*.py")):
            if py_file == allowed:
                continue
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    if node.module.startswith(("fastembed", "sentence_transformers")):
                        offenders.append(
                            f"{py_file.relative_to(SRC_ROOT)}:{node.lineno} ({node.module})"
                        )
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith(("fastembed", "sentence_transformers")):
                            offenders.append(
                                f"{py_file.relative_to(SRC_ROOT)}:{node.lineno} ({alias.name})"
                            )
        assert not offenders, (
            "All fastembed and sentence_transformers imports must route through "
            f"core/embedding_loader.py: {offenders}"
        )

    def test_only_local_vector_store_calls_np_savez(self) -> None:
        offenders: list[str] = []
        allowed = SRC_ROOT / "core" / "vector_store.py"
        for py_file in sorted(SRC_ROOT.rglob("*.py")):
            if py_file == allowed:
                continue
            text = py_file.read_text(encoding="utf-8")
            if "savez" in text:
                offenders.append(str(py_file.relative_to(SRC_ROOT)))
        assert not offenders, (
            f"Persistent .npz vector storage must use core/vector_store.py:LocalVectorStore: {offenders}"
        )

    def test_observability_embedding_cache_uses_local_vector_store(self) -> None:
        target = SRC_ROOT / "core" / "observability" / "embedding.py"
        imports = _imported_from(target)
        assert ("vibesop.core.vector_store", "LocalVectorStore") in imports
        assert '.with_suffix(".npz.tmp")' not in target.read_text(encoding="utf-8")

    def test_triage_cache_semantic_l2_uses_canonical_embedding_and_vector_store(self) -> None:
        target = SRC_ROOT / "core" / "routing" / "triage_cache.py"
        imports = _imported_from(target)
        assert ("vibesop.core.embedding_loader", "encode_texts") in imports
        assert ("vibesop.core.vector_store", "LocalVectorStore") in imports
        assert ("vibesop.core.matching.similarity", "cosine_similarity_vectors") in imports


class TestMagpieGatewayAndPluginInvariants:
    """ADR-008: Magpie LLM provider, local companion gateway (`vibe serve`), and
    `packages/magpie-plugin/` must reuse canonical VibeSOP primitives, enforce
    loopback-by-default security boundaries, and keep plugin manifests aligned."""

    def test_gateway_server_reuses_canonical_routing_audit_and_plan_primitives(self) -> None:
        from vibesop.gateway.server import DEFAULT_HOST, DEFAULT_PORT, validate_bind_host

        server_path = SRC_ROOT / "gateway" / "server.py"
        imports = _imported_from(server_path)
        required_imports = {
            ("vibesop.core.routing.lightweight_api", "LightweightRouter"),
            ("vibesop.security.skill_auditor", "SkillSecurityAuditor"),
            ("vibesop.core.orchestration.plan_tracker", "PlanTracker"),
            ("vibesop.core.orchestration.verification_loop", "is_acceptance_failure"),
            ("vibesop.core.orchestration.verification_loop", "is_verified_success"),
            ("vibesop.core.skills.featured_registry", "FeaturedRegistry"),
            ("vibesop.installer.pack_installer", "PackInstaller"),
            ("vibesop.constants", "TRUSTED_PACKS"),
            ("vibesop.utils.pack_name", "sanitize_pack_name"),
        }
        missing = required_imports - imports
        assert not missing, (
            f"vibesop.gateway.server must reuse canonical routing/audit/verification primitives, "
            f"missing imports: {sorted(missing)}"
        )

        # Must never default to binding non-loopback interfaces
        assert DEFAULT_HOST == "127.0.0.1"
        assert DEFAULT_PORT == 3489
        validate_bind_host("127.0.0.1", allow_remote=False)
        try:
            validate_bind_host("0.0.0.0", allow_remote=False)
            raise AssertionError("validate_bind_host must reject 0.0.0.0 when allow_remote=False")
        except ValueError:
            pass

    def test_magpie_provider_and_gateway_exports_and_loopback_guard(self, monkeypatch: Any) -> None:
        import importlib

        for mod_name in ("vibesop.llm.magpie", "vibesop.gateway", "vibesop.gateway.server"):
            mod = importlib.import_module(mod_name)
            exports = getattr(mod, "__all__", None)
            assert isinstance(exports, list) and exports, (
                f"{mod_name} must define non-empty __all__"
            )
            assert len(exports) == len(set(exports)), f"{mod_name}.__all__ contains duplicates"
            for sym in exports:
                assert hasattr(mod, sym), f"{mod_name}.__all__ exports missing symbol {sym}"

        from vibesop.llm.factory import detect_provider_from_env
        from vibesop.llm.magpie import discover_magpie_base_url

        # Non-loopback VIBE_MAGPIE_URL must be rejected without probing (SSRF protection)
        monkeypatch.setenv("VIBE_MAGPIE_URL", "http://169.254.169.254:80")
        monkeypatch.delenv("VIBE_MAGPIE_ALLOW_REMOTE", raising=False)
        assert discover_magpie_base_url() is None

        # detect_provider_from_env() must remain pure env-var detection (never probe Magpie network)
        def _forbid_probe(*_args: Any, **_kwargs: Any) -> str | None:
            raise AssertionError(
                "detect_provider_from_env must not invoke discover_magpie_base_url"
            )

        monkeypatch.setattr("vibesop.llm.magpie.discover_magpie_base_url", _forbid_probe)
        monkeypatch.delenv("VIBE_MAGPIE_URL", raising=False)
        detect_provider_from_env()

    def test_magpie_plugin_manifest_and_entry_files_valid(self) -> None:
        import json

        plugin_dir = SRC_ROOT.parents[1] / "packages" / "magpie-plugin"
        manifest_path = plugin_dir / "package.json"
        assert manifest_path.is_file(), "packages/magpie-plugin/package.json must exist"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        assert manifest.get("name") == "@vibesop/vibesop"
        assert manifest.get("type") == "module"
        assert manifest.get("main") == "./tools.mjs"

        magpie = manifest.get("magpie") or {}
        assert magpie.get("hooks") == "./vibesop.hooks.mjs"
        page = magpie.get("page") or {}
        assert page.get("file") == "page/index.html"
        service = page.get("service") or {}
        assert service.get("port") == 3489
        assert service.get("option") == "port"

        options = magpie.get("options") or {}
        assert options.get("daemonUrl") == "http://127.0.0.1:3489"
        assert options.get("maxBytes") == 3200
        assert options.get("minConfidenceMain") == 0.72
        assert options.get("minConfidenceSubagent") == 0.6
        assert options.get("localFallback") is True
        assert options.get("stickyReplay") is True
        assert options.get("trustRemote") is False
        assert options.get("skillDirs") == []

        declared_files = set(manifest.get("files") or [])
        required_files = {
            "protocol.mjs",
            "local-engine.mjs",
            "vibesop.hooks.mjs",
            "tools.mjs",
            "page",
            "README.md",
        }
        assert required_files.issubset(declared_files), (
            f"packages/magpie-plugin/package.json 'files' missing: {sorted(required_files - declared_files)}"
        )
        for rel in (
            "protocol.mjs",
            "local-engine.mjs",
            "vibesop.hooks.mjs",
            "tools.mjs",
            "page/index.html",
            "page/page.js",
            "page/featured-catalog.mjs",
        ):
            assert (plugin_dir / rel).is_file(), f"Missing plugin runtime file: {rel}"

        tools_src = (plugin_dir / "tools.mjs").read_text(encoding="utf-8")
        for tool_name in (
            "route_skill",
            "audit_skill",
            "verify_delivery",
            "recommended_skills",
            "install_skill",
        ):
            assert tool_name in tools_src, f"tools.mjs must expose {tool_name}"

        # Sidebar UI must never use innerHTML (XSS defense)
        page_js = (plugin_dir / "page" / "page.js").read_text(encoding="utf-8")
        assert "innerHTML" not in page_js, "page/page.js must use safe DOM APIs, not innerHTML"

    def test_magpie_plugin_featured_catalog_matches_python_registry(self) -> None:
        import json
        import shutil
        import subprocess

        from vibesop.constants import TRUSTED_PACKS
        from vibesop.core.skills.featured_registry import DEFAULT_FEATURED_SKILLS

        catalog_path = (
            SRC_ROOT.parents[1] / "packages" / "magpie-plugin" / "page" / "featured-catalog.mjs"
        )
        assert catalog_path.is_file()

        node_bin = shutil.which("node")
        if node_bin:
            proc = subprocess.run(
                [
                    node_bin,
                    "--input-type=module",
                    "-e",
                    (
                        f"import {{ FEATURED_SKILLS, TRUSTED_PACKS }} from {json.dumps(catalog_path.as_uri())};"
                        "console.log(JSON.stringify({ featured: FEATURED_SKILLS, trusted: TRUSTED_PACKS }));"
                    ),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            data = json.loads(proc.stdout)
            js_pairs = [(s["skill_id"], s["install_source"]) for s in data["featured"]]
            py_pairs = [(s["skill_id"], s["install_source"]) for s in DEFAULT_FEATURED_SKILLS]
            assert js_pairs == py_pairs, (
                "packages/magpie-plugin/page/featured-catalog.mjs drifted from DEFAULT_FEATURED_SKILLS"
            )
            assert data["trusted"] == TRUSTED_PACKS, (
                "packages/magpie-plugin/page/featured-catalog.mjs TRUSTED_PACKS drifted from vibesop.constants"
            )
        else:
            # Fallback static check on Node-less CI runners
            text = catalog_path.read_text(encoding="utf-8")
            for entry in DEFAULT_FEATURED_SKILLS:
                assert entry["skill_id"] in text
            for pack_name, pack_url in TRUSTED_PACKS.items():
                assert pack_name in text and pack_url in text
