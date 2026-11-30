"""Tests for explicit override layer (Layer 0)."""

from __future__ import annotations

from vibesop.core.routing.explicit_layer import check_explicit_override


class TestCheckExplicitOverride:
    """Test explicit skill override detection."""

    def test_prefix_override(self) -> None:
        """!skill_id prefix routes directly to the skill."""
        candidates = [{"id": "systematic-debugging"}, {"id": "review"}]
        skill_id, cleaned = check_explicit_override(
            "!systematic-debugging debug this error", candidates
        )
        assert skill_id == "systematic-debugging"
        assert cleaned == "debug this error"

    def test_prefix_override_invalid_skill(self) -> None:
        """!skill_id with unknown skill returns None."""
        candidates = [{"id": "review"}]
        skill_id, cleaned = check_explicit_override("!unknown-skill do something", candidates)
        assert skill_id is None
        assert cleaned is None

    def test_verb_use_override(self) -> None:
        """'use <skill_id>' triggers explicit override."""
        candidates = [{"id": "omx/ralph"}, {"id": "review"}]
        skill_id, cleaned = check_explicit_override("use omx/ralph to implement this", candidates)
        assert skill_id == "omx/ralph"
        assert cleaned == "use omx/ralph to implement this"

    def test_verb_run_override(self) -> None:
        """'run <skill_id>' triggers explicit override."""
        candidates = [{"id": "benchmark"}, {"id": "review"}]
        skill_id, _cleaned = check_explicit_override("Run benchmark on this code", candidates)
        assert skill_id == "benchmark"

    def test_verb_execute_override(self) -> None:
        """'execute <skill_id>' triggers explicit override."""
        candidates = [{"id": "deploy"}]
        skill_id, _ = check_explicit_override("execute deploy now", candidates)
        assert skill_id == "deploy"

    def test_verb_try_override(self) -> None:
        """'try <skill_id>' triggers explicit override."""
        candidates = [{"id": "tdd"}]
        skill_id, _ = check_explicit_override("try tdd for this feature", candidates)
        assert skill_id == "tdd"

    def test_verb_with_colon(self) -> None:
        """'use skill:<skill_id>' extracts skill after colon."""
        candidates = [{"id": "systematic-debugging"}]
        skill_id, _ = check_explicit_override("use skill:systematic-debugging", candidates)
        assert skill_id == "systematic-debugging"

    def test_verb_invalid_skill(self) -> None:
        """Verb pattern with unknown skill returns None."""
        candidates = [{"id": "review"}]
        skill_id, cleaned = check_explicit_override("use unknown-skill to do something", candidates)
        assert skill_id is None
        assert cleaned is None

    def test_no_explicit_override(self) -> None:
        """Plain query without prefix or verb returns None."""
        candidates = [{"id": "review"}]
        skill_id, cleaned = check_explicit_override("help me review this code", candidates)
        assert skill_id is None
        assert cleaned is None

    def test_empty_candidates(self) -> None:
        """Empty candidates list returns None for any query."""
        skill_id, cleaned = check_explicit_override("!systematic-debugging help", [])
        assert skill_id is None
        assert cleaned is None

    def test_prefix_with_multiple_spaces(self) -> None:
        """Prefix with extra spaces should still work."""
        candidates = [{"id": "debug"}]
        skill_id, cleaned = check_explicit_override("!debug    fix this error", candidates)
        assert skill_id == "debug"
        assert cleaned == "fix this error"

    def test_slash_flattened_id_match(self) -> None:
        """/<ns>-<name> (flattened ns/name) resolves to the namespaced id."""
        candidates = [{"id": "builtin/session-end"}, {"id": "review"}]
        skill_id, cleaned = check_explicit_override("/builtin-session-end", candidates)
        assert skill_id == "builtin/session-end"
        assert cleaned == ""

    def test_slash_flattened_id_with_remainder(self) -> None:
        """Flattened-id match keeps the trailing text as remainder."""
        candidates = [{"id": "builtin/skill-craft"}]
        skill_id, cleaned = check_explicit_override(
            "/builtin-skill-craft draft a skill", candidates
        )
        assert skill_id == "builtin/skill-craft"
        assert cleaned == "draft a skill"

    def test_slash_unknown_flattened_id_misses(self) -> None:
        """Flattened form of an unknown skill still misses."""
        candidates = [{"id": "builtin/session-end"}]
        skill_id, cleaned = check_explicit_override("/builtin-no-such-skill", candidates)
        assert skill_id is None
        assert cleaned is None

    def test_slash_endswith_wins_over_flattened(self) -> None:
        """Pin the priority between the two loose slash matchers (review
        2026-10-07, T1): the namespace-suffix (endswith) loop runs before the
        flattened-id loop, so /vibe-help resolves to a skill literally named
        vibe-help (acme/vibe-help) even when vibe/help flattens to the same
        string. Reordering the loops must break this test."""
        candidates = [{"id": "acme/vibe-help"}, {"id": "vibe/help"}]
        skill_id, cleaned = check_explicit_override("/vibe-help", candidates)
        assert skill_id == "acme/vibe-help"
        assert cleaned == ""

    def test_at_prefix_resolves_short_and_full_id(self) -> None:
        candidates = [{"id": "builtin/code-review"}, {"id": "builtin/systematic-debugging"}]
        skill_id, cleaned = check_explicit_override("@code-review check this PR", candidates)
        assert skill_id == "builtin/code-review"
        assert cleaned == "check this PR"

    def test_chinese_verb_resolves_short_and_full_id(self) -> None:
        candidates = [{"id": "builtin/systematic-debugging"}, {"id": "builtin/code-review"}]
        skill_id, _ = check_explicit_override("调用 systematic-debugging 排查报错", candidates)
        assert skill_id == "builtin/systematic-debugging"
        skill_id2, _ = check_explicit_override("请使用 code-review 检查变更", candidates)
        assert skill_id2 == "builtin/code-review"

    def test_negated_chinese_verb_does_not_override(self) -> None:
        candidates = [{"id": "builtin/code-review"}]
        skill_id, _ = check_explicit_override("不要使用 code-review 检查这个文件", candidates)
        assert skill_id is None

    def test_bang_and_english_verb_resolve_namespace_suffix(self) -> None:
        candidates = [{"id": "builtin/systematic-debugging"}]
        assert check_explicit_override("!systematic-debugging fix", candidates)[0] == (
            "builtin/systematic-debugging"
        )
        assert check_explicit_override("use systematic-debugging here", candidates)[0] == (
            "builtin/systematic-debugging"
        )

    def test_prose_run_and_bare_ambiguous_suffix_do_not_hijack(self) -> None:
        """Review 2 P1-1 & P1-2: ordinary prose and ambiguous bare pack suffixes fail closed."""
        from vibesop.core.routing.explicit_layer import extract_explicit_skill_token

        assert (
            extract_explicit_skill_token("run 2 parallel agents to audit security and write tests")
            is None
        )
        assert extract_explicit_skill_token("run unit tests and then deploy to staging") is None
        assert extract_explicit_skill_token("// TODO: refactor and test") is None
        assert extract_explicit_skill_token("用中文调用 code-review") == "code-review"

        # Bare "review" in prose must NOT hijack to arbitrary pack skill via suffix
        pack_cands = [{"id": "gstack/review"}, {"id": "mattpocock/review"}]
        assert check_explicit_override("run review on this PR", pack_cands) == (None, None)
        # Ambiguous suffix fails closed even with explicit "skill" marker
        assert check_explicit_override("use skill review", pack_cands) == (None, None)
        # Single-pack unambiguous explicit skill marker succeeds
        assert check_explicit_override("use skill review", [{"id": "gstack/review"}])[0] == (
            "gstack/review"
        )
