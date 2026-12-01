/**
 * Built-in curated recommended skills catalog for VibeSOP Magpie plugin.
 *
 * Mirrors `DEFAULT_FEATURED_SKILLS` (14 entries) and `TRUSTED_PACKS` (4 packs)
 * from `src/vibesop/core/skills/featured_registry.py` and `src/vibesop/constants.py`.
 * Parity is machine-enforced by `TestMagpieGatewayAndPluginInvariants`.
 *
 * Stored inside `page/` so Magpie's sandboxed iframe static server can import
 * `./featured-catalog.mjs` directly without escaping the `page/` root, while
 * `tools.mjs` imports `./page/featured-catalog.mjs` as a single source of truth.
 */

export const TRUSTED_PACKS = Object.freeze({
  superpowers: 'https://github.com/obra/superpowers',
  gstack: 'https://github.com/anthropics/gstack',
  omx: 'https://github.com/Yeachan-Heo/oh-my-codex',
  mattpocock: 'https://github.com/mattpocock/skills',
});

export const FEATURED_SKILLS = Object.freeze([
  Object.freeze({
    skill_id: 'mattpocock/tdd',
    name: 'TDD (Red-Green-Refactor)',
    description:
      'Test-driven development with red-green-refactor loop. Use when building features or fixing bugs with TDD.',
    category: 'development',
    stacks: ['typescript', 'javascript', 'python', 'go', 'rust'],
    quality_rating: 0.92,
    install_source: 'mattpocock',
    tags: ['tdd', 'testing', 'development'],
    priority: 85,
  }),
  Object.freeze({
    skill_id: 'mattpocock/diagnosing-bugs',
    name: 'Diagnosing Bugs',
    description:
      'Systematic diagnosis loop for hard bugs and performance regressions. Reproduction, minimisation, hypothesising, instrumentation, fix, regression-test.',
    category: 'debugging',
    stacks: ['typescript', 'javascript', 'python', 'go', 'rust'],
    quality_rating: 0.9,
    install_source: 'mattpocock',
    tags: ['debugging', 'diagnosis', 'performance'],
    priority: 80,
  }),
  Object.freeze({
    skill_id: 'mattpocock/grill-with-docs',
    name: 'Grill With Docs',
    description:
      'Planning session that challenges your approach against the domain model. Updates CONTEXT.md and ADRs.',
    category: 'design',
    stacks: ['typescript', 'javascript'],
    quality_rating: 0.88,
    install_source: 'mattpocock',
    tags: ['planning', 'architecture', 'design', 'documentation'],
    priority: 75,
  }),
  Object.freeze({
    skill_id: 'mattpocock/improve-codebase-architecture',
    name: 'Improve Architecture',
    description:
      'Find deepening opportunities in a codebase informed by domain language and prior ADRs.',
    category: 'design',
    stacks: ['typescript', 'javascript', 'python'],
    quality_rating: 0.85,
    install_source: 'mattpocock',
    tags: ['architecture', 'refactoring', 'design'],
    priority: 70,
  }),
  Object.freeze({
    skill_id: 'superpowers/test-driven-development',
    name: 'Test-Driven Development',
    description:
      'Test-driven development with red-green-refactor. Write the test first, watch it fail, write minimal code to pass.',
    category: 'development',
    stacks: ['python', 'typescript', 'javascript'],
    quality_rating: 0.82,
    install_source: 'superpowers',
    tags: ['tdd', 'testing'],
    priority: 80,
  }),
  Object.freeze({
    skill_id: 'mattpocock/handoff',
    name: 'Conversation Handoff',
    description:
      'Compact conversation into a handoff document so another agent can pick up the work.',
    category: 'general',
    stacks: [],
    quality_rating: 0.83,
    install_source: 'mattpocock',
    tags: ['productivity', 'handoff', 'collaboration'],
    priority: 65,
  }),
  Object.freeze({
    skill_id: 'mattpocock/grill-me',
    name: 'Grill Me',
    description:
      'Get relentlessly interviewed about a plan or design until every branch is resolved.',
    category: 'design',
    stacks: [],
    quality_rating: 0.86,
    install_source: 'mattpocock',
    tags: ['planning', 'interview', 'design-review'],
    priority: 68,
  }),
  Object.freeze({
    skill_id: 'mattpocock/wayfinder',
    name: 'Wayfinder',
    description:
      'Chart the path to a goal as a decision map (tickets on the issue tracker), then work through them one by one. Forces planning before execution — counters vibe coding.',
    category: 'design',
    stacks: [],
    quality_rating: 0.91,
    install_source: 'mattpocock',
    tags: ['planning', 'wayfinder', 'decision-map', 'discipline'],
    priority: 88,
  }),
  Object.freeze({
    skill_id: 'mattpocock/grilling',
    name: 'Grilling',
    description:
      'Relentless interview technique that surfaces hidden assumptions and edge cases. Core dependency of wayfinder — used to pin destinations and explore breadth-first.',
    category: 'design',
    stacks: [],
    quality_rating: 0.88,
    install_source: 'mattpocock',
    tags: ['planning', 'interview', 'wayfinder-dependency'],
    priority: 82,
  }),
  Object.freeze({
    skill_id: 'mattpocock/domain-modeling',
    name: 'Domain Modeling',
    description:
      'Pin the domain model — system boundaries, entities, invariants. Wayfinder dependency for grounding decisions in the actual problem space.',
    category: 'design',
    stacks: [],
    quality_rating: 0.86,
    install_source: 'mattpocock',
    tags: ['planning', 'domain-modeling', 'wayfinder-dependency'],
    priority: 78,
  }),
  Object.freeze({
    skill_id: 'mattpocock/to-spec',
    name: 'To Spec',
    description:
      'Convert grilling / planning output into a structured spec document. Output artifact of the wayfinder pipeline.',
    category: 'design',
    stacks: [],
    quality_rating: 0.84,
    install_source: 'mattpocock',
    tags: ['spec', 'planning', 'wayfinder-output'],
    priority: 72,
  }),
  Object.freeze({
    skill_id: 'mattpocock/to-tickets',
    name: 'To Tickets',
    description:
      'Convert a spec into actionable tickets wired with blocking edges. Output artifact of the wayfinder pipeline.',
    category: 'general',
    stacks: [],
    quality_rating: 0.83,
    install_source: 'mattpocock',
    tags: ['tickets', 'planning', 'wayfinder-output'],
    priority: 70,
  }),
  Object.freeze({
    skill_id: 'mattpocock/research',
    name: 'Research Subagent',
    description:
      'Spin up a research subagent to fan out across sources for a specific question. Wayfinder creates research tickets that this skill resolves.',
    category: 'general',
    stacks: [],
    quality_rating: 0.82,
    install_source: 'mattpocock',
    tags: ['research', 'subagent', 'wayfinder-dependency'],
    priority: 65,
  }),
  Object.freeze({
    skill_id: 'mattpocock/prototype',
    name: 'Prototype',
    description:
      'Throwaway prototype to validate a decision before committing to implementation. Captures findings on a research branch, then discards.',
    category: 'development',
    stacks: [],
    quality_rating: 0.8,
    install_source: 'mattpocock',
    tags: ['prototype', 'validation', 'wayfinder-dependency'],
    priority: 62,
  }),
]);

export function getAvailableStacks(skills = FEATURED_SKILLS) {
  const set = new Set();
  for (const s of skills) {
    for (const st of s.stacks || []) {
      set.add(String(st).toLowerCase());
    }
  }
  return [...set].sort();
}

export function filterFeaturedSkills(
  { stack = '', category = '', query = '' } = {},
  skills = FEATURED_SKILLS,
) {
  const stackLc = String(stack || '').trim().toLowerCase();
  const catLc = String(category || '').trim().toLowerCase();
  const kw = String(query || '').trim().toLowerCase();

  return skills
    .filter((s) => {
      if (stackLc && !(s.stacks || []).some((st) => st.toLowerCase() === stackLc)) {
        return false;
      }
      if (catLc && String(s.category || '').toLowerCase() !== catLc) {
        return false;
      }
      if (kw) {
        const hit =
          String(s.skill_id || '').toLowerCase().includes(kw) ||
          String(s.name || '').toLowerCase().includes(kw) ||
          String(s.description || '').toLowerCase().includes(kw) ||
          String(s.category || '').toLowerCase().includes(kw) ||
          (s.tags || []).some((t) => String(t).toLowerCase().includes(kw));
        if (!hit) return false;
      }
      return true;
    })
    .slice()
    .sort(
      (a, b) =>
        (b.priority || 0) - (a.priority || 0) ||
        (b.quality_rating || 0) - (a.quality_rating || 0),
    );
}
