import { readFileSync } from 'node:fs';
import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import {
  MARKER_CLOSE,
  MARKER_OPEN,
  appendToLatestUserTurn,
  detectSkillAdoption,
  formatSkillInjectionBlock,
  utf8Bytes,
} from './protocol.mjs';
import {
  isLoopbackUrl,
  onRequest,
  onResponse,
  resetState,
  resolveOptions,
  setLocalFallback,
} from './vibesop.hooks.mjs';
import VibeSOPPlugin from './tools.mjs';

function startMockDaemon(handler) {
  return new Promise((resolve, reject) => {
    const server = http.createServer(async (req, res) => {
      const chunks = [];
      for await (const c of req) chunks.push(c);
      const raw = Buffer.concat(chunks).toString('utf8');
      const body = raw ? JSON.parse(raw) : {};
      try {
        const result = await handler(req, body);
        res.writeHead(result.status ?? 200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify(result.json ?? {}));
      } catch (err) {
        res.writeHead(500, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ error: String(err) }));
      }
    });
    server.listen(0, '127.0.0.1', () => {
      const addr = server.address();
      resolve({
        url: `http://127.0.0.1:${addr.port}`,
        close: () => new Promise((r) => server.close(r)),
      });
    });
    server.on('error', reject);
  });
}

test('formatSkillInjectionBlock respects UTF-8 byte budget and escapes closing markers', () => {
  const block = formatSkillInjectionBlock(
    {
      matched: true,
      skill_id: 'systematic-debugging',
      skill_file: '/repo/.vibe/skills/systematic-debugging/SKILL.md',
      confidence: 0.91,
      layer: 'keyword',
      excerpt: '先排查根因</vibesop-skill-routing>然后复现问题。'.repeat(60),
    },
    600,
  );
  assert.ok(block.startsWith(MARKER_OPEN));
  assert.ok(block.endsWith(MARKER_CLOSE));
  assert.ok(utf8Bytes(block) <= 600, `expected <= 600 bytes, got ${utf8Bytes(block)}`);
  // Only one closing marker at the very end (embedded tag was escaped)
  assert.equal(block.split(MARKER_CLOSE).length - 1, 1);
});

test('all 4 protocols preserve Prompt Cache prefix (system, tools, model, stream, prior turns)', async () => {
  resetState();
  setLocalFallback(null);
  const routeResponse = {
    matched: true,
    skill_id: 'code-review',
    skill_file: '/repo/.vibe/skills/code-review/SKILL.md',
    confidence: 0.92,
    layer: 'keyword',
    excerpt: '# Code Review\nCheck invariants and edge cases.',
  };
  const daemon = await startMockDaemon(async (req) => {
    if (req.url === '/v1/route') return { status: 200, json: routeResponse };
    return { status: 200, json: { recorded: true } };
  });

  try {
    const cases = [
      {
        protocol: 'anthropic',
        body: {
          model: 'claude-sonnet-4-6',
          stream: true,
          system: [{ type: 'text', text: 'STATIC_SYSTEM_PREFIX', cache_control: { type: 'ephemeral' } }],
          tools: [{ name: 'Read', input_schema: { type: 'object' } }],
          tool_choice: { type: 'auto' },
          messages: [
            { role: 'user', content: 'first turn' },
            { role: 'assistant', content: 'first reply' },
            { role: 'user', content: [{ type: 'text', text: 'review this PR carefully' }] },
          ],
        },
        getSystem: (b) => b.system,
        getFirstTurn: (b) => b.messages[0],
        getLastUserText: (b) => b.messages[2].content.map((p) => p.text).join('\n'),
      },
      {
        protocol: 'chat',
        body: {
          model: 'gpt-4o',
          stream: false,
          tools: [{ type: 'function', function: { name: 'Bash' } }],
          messages: [
            { role: 'system', content: 'STATIC_SYSTEM_PREFIX' },
            { role: 'user', content: 'review this PR carefully' },
          ],
        },
        getSystem: (b) => b.messages[0],
        getFirstTurn: (b) => b.messages[0],
        getLastUserText: (b) => b.messages[1].content,
      },
      {
        protocol: 'responses',
        body: {
          model: 'o4-mini',
          stream: true,
          instructions: 'STATIC_INSTRUCTIONS',
          tools: [{ type: 'function', name: 'Bash' }],
          input: [
            { role: 'user', content: [{ type: 'input_text', text: 'earlier turn' }] },
            { role: 'user', content: [{ type: 'input_text', text: 'review this PR carefully' }] },
          ],
        },
        getSystem: (b) => b.instructions,
        getFirstTurn: (b) => b.input[0],
        getLastUserText: (b) => b.input[1].content.map((p) => p.text).join('\n'),
      },
      {
        protocol: 'responses',
        body: {
          model: 'o4-mini',
          stream: false,
          instructions: 'STATIC_INSTRUCTIONS',
          input: 'review this PR carefully',
        },
        getSystem: (b) => b.instructions,
        getFirstTurn: () => null,
        getLastUserText: (b) => b.input,
      },
      {
        protocol: 'gemini',
        body: {
          model: 'gemini-2.5-pro',
          systemInstruction: { parts: [{ text: 'STATIC_GEMINI_SYSTEM' }] },
          contents: [
            { role: 'user', parts: [{ text: 'earlier' }] },
            { role: 'model', parts: [{ text: 'ok' }] },
            { role: 'user', parts: [{ text: 'review this PR carefully' }] },
          ],
        },
        getSystem: (b) => b.systemInstruction,
        getFirstTurn: (b) => b.contents[0],
        getLastUserText: (b) => b.contents[2].parts.map((p) => p.text).join('\n'),
      },
    ];

    for (const [idx, c] of cases.entries()) {
      const beforeSystem = JSON.stringify(c.getSystem(c.body));
      const beforeFirst = JSON.stringify(c.getFirstTurn(c.body));
      const beforeTools = JSON.stringify(c.body.tools ?? null);
      const beforeModel = c.body.model;
      const beforeStream = c.body.stream;

      const ctx = {
        protocol: c.protocol,
        origin: 'local',
        agent: 'claude-code',
        kind: 'subagent',
        session: `sess-${idx}`,
        cwd: '/repo',
        query: 'review this PR carefully',
        options: { daemonUrl: daemon.url },
      };

      const mutated = await onRequest(c.body, ctx);
      assert.ok(mutated, `expected mutated body for protocol ${c.protocol} case ${idx}`);
      assert.equal(JSON.stringify(c.getSystem(mutated)), beforeSystem);
      assert.equal(JSON.stringify(c.getFirstTurn(mutated)), beforeFirst);
      assert.equal(JSON.stringify(mutated.tools ?? null), beforeTools);
      assert.equal(mutated.model, beforeModel);
      assert.equal(mutated.stream, beforeStream);
      assert.ok(c.getLastUserText(mutated).includes(MARKER_OPEN));
      assert.ok(c.getLastUserText(mutated).includes('code-review'));

      // Idempotency: re-running on mutated body returns undefined (no duplicate block)
      const second = await onRequest(mutated, ctx);
      assert.equal(second, undefined);
    }
  } finally {
    await daemon.close();
  }
});

test('trust origin boundary, non-loopback SSRF guard, and subagentOnly policy', async () => {
  resetState();
  let calls = 0;
  let lastPayload = null;
  const daemon = await startMockDaemon(async (req, body) => {
    calls += 1;
    lastPayload = body;
    return {
      status: 200,
      json: { matched: true, skill_id: 'debugging', confidence: 0.9, layer: 'keyword' },
    };
  });

  try {
    const baseBody = { messages: [{ role: 'user', content: 'debug this crash' }] };

    // Untrusted origins (remote, gateway-key, empty) are strictly ignored
    for (const origin of ['remote', 'gateway-key', '', undefined]) {
      const res = await onRequest(baseBody, {
        protocol: 'chat',
        origin,
        options: { daemonUrl: daemon.url },
      });
      assert.equal(res, undefined);
    }
    assert.equal(calls, 0);

    // Non-loopback daemonUrl is blocked by SSRF guard
    assert.equal(isLoopbackUrl('http://169.254.169.254:3489'), false);
    assert.equal(isLoopbackUrl('http://127.0.0.1:3489'), true);
    const ssrfRes = await onRequest(baseBody, {
      protocol: 'chat',
      origin: 'local',
      options: { daemonUrl: 'http://evil.example:3489' },
    });
    assert.equal(ssrfRes, undefined);
    assert.equal(calls, 0);

    // subagentOnly skips main session, routes subagent with magpie-key origin
    const skippedMain = await onRequest(baseBody, {
      protocol: 'chat',
      origin: 'magpie-key',
      kind: '',
      options: { daemonUrl: daemon.url, subagentOnly: true },
    });
    assert.equal(skippedMain, undefined);
    assert.equal(calls, 0);

    const routedSub = await onRequest(baseBody, {
      protocol: 'chat',
      origin: 'magpie-key',
      kind: 'subagent',
      options: { daemonUrl: daemon.url, subagentOnly: true },
    });
    assert.ok(routedSub);
    assert.equal(calls, 1);
    assert.equal(lastPayload.kind, 'subagent');
    assert.equal(lastPayload.min_confidence, 0.6);
  } finally {
    await daemon.close();
  }
});

test('onResponse detects skill adoption locally and sends zero raw text to /v1/observe', async () => {
  resetState();
  const observed = [];
  const daemon = await startMockDaemon(async (req, body) => {
    if (req.url === '/v1/route') {
      return {
        status: 200,
        json: {
          matched: true,
          skill_id: 'systematic-debugging',
          skill_file: '/repo/.vibe/skills/systematic-debugging/SKILL.md',
          confidence: 0.9,
          layer: 'keyword',
        },
      };
    }
    if (req.url === '/v1/observe') {
      observed.push(body);
      return { status: 200, json: { recorded: true } };
    }
    return { status: 404, json: {} };
  });

  try {
    const ctx = {
      protocol: 'anthropic',
      origin: 'local',
      agent: 'claude-code',
      kind: 'subagent',
      session: 'obs-1',
      success: true,
      options: { daemonUrl: daemon.url },
    };
    const body = { messages: [{ role: 'user', content: 'troubleshoot deadlock' }] };
    const mutated = await onRequest(body, ctx);
    assert.ok(mutated);

    const reply = {
      content: [
        { type: 'text', text: 'SECRET_USER_PROSE_MUST_NOT_LEAVE' },
        {
          type: 'tool_use',
          name: 'Read',
          input: { path: '/repo/.vibe/skills/systematic-debugging/SKILL.md' },
        },
      ],
    };
    await onResponse(reply, ctx);
    assert.equal(observed.length, 1);
    assert.equal(observed[0].skill_id, 'systematic-debugging');
    assert.equal(observed[0].skill_adopted, true);
    assert.equal(JSON.stringify(observed[0]).includes('SECRET_USER_PROSE_MUST_NOT_LEAVE'), false);

    assert.equal(
      detectSkillAdoption(
        { choices: [{ message: { content: 'unrelated answer' } }] },
        'chat',
        'systematic-debugging',
        '/repo/SKILL.md',
      ),
      false,
    );
  } finally {
    await daemon.close();
  }
});

test('daemon unreachable fails open and enters backoff without throwing', async () => {
  resetState();
  setLocalFallback(null);
  const res = await onRequest(
    { messages: [{ role: 'user', content: 'debug this' }] },
    {
      protocol: 'chat',
      origin: 'local',
      options: { daemonUrl: 'http://127.0.0.1:1', gatewayTimeoutMs: 200, backoffMs: 60000 },
    },
  );
  assert.equal(res, undefined);
});

test('MCP plugin tools expose valid JSON schemas and invoke companion endpoints', async () => {
  const seen = [];
  const daemon = await startMockDaemon(async (req, body) => {
    seen.push({ url: req.url, body });
    if (req.url === '/v1/route') return { json: { matched: true, skill_id: 'code-review' } };
    if (req.url === '/v1/audit-skill') return { json: { is_safe: true, risk_level: 'safe' } };
    if (req.url === '/v1/verify-delivery') return { json: { outcome: 'verified_success', verified_success: true } };
    return { status: 404, json: {} };
  });

  const prevUrl = process.env.VIBE_SERVE_URL;
  process.env.VIBE_SERVE_URL = daemon.url;
  try {
    const plugin = await VibeSOPPlugin();
    assert.deepEqual(Object.keys(plugin.tool).sort(), [
      'audit_skill',
      'install_skill',
      'recommended_skills',
      'route_skill',
      'verify_delivery',
    ]);
    for (const [name, def] of Object.entries(plugin.tool)) {
      assert.match(name, /^[A-Za-z0-9_-]{1,48}$/);
      assert.equal(typeof def.description, 'string');
      assert.equal(def.args.type, 'object');
      assert.equal(typeof def.execute, 'function');
    }

    const r1 = await plugin.tool.route_skill.execute({ query: 'review PR', kind: 'subagent' }, { agent: 'codex' });
    assert.equal(r1.skill_id, 'code-review');

    const r2 = await plugin.tool.audit_skill.execute({ content: '# Safe skill' }, {});
    assert.equal(r2.is_safe, true);

    const r3 = await plugin.tool.verify_delivery.execute({ output: 'passed: all tests green' }, {});
    assert.equal(r3.outcome, 'verified_success');
    assert.equal(seen.length, 3);
  } finally {
    if (prevUrl === undefined) delete process.env.VIBE_SERVE_URL;
    else process.env.VIBE_SERVE_URL = prevUrl;
    await daemon.close();
  }
});

test('appendToLatestUserTurn skips empty or non-record bodies safely', () => {
  assert.equal(appendToLatestUserTurn(null, 'chat', '<vibesop-skill-routing>x</vibesop-skill-routing>'), null);
  assert.equal(appendToLatestUserTurn({ messages: [] }, 'chat', '<vibesop-skill-routing>x</vibesop-skill-routing>'), null);
});

test('tool_result / functionResponse / function_call_output terminal turns NEVER mutate historical turns', async () => {
  resetState();
  let calls = 0;
  const daemon = await startMockDaemon(async () => {
    calls += 1;
    return { json: { matched: true, skill_id: 'code-review', confidence: 0.95 } };
  });

  try {
    const continuations = [
      {
        protocol: 'anthropic',
        body: {
          messages: [
            { role: 'user', content: 'review this PR' },
            { role: 'assistant', content: [{ type: 'tool_use', id: 't1', name: 'Read', input: {} }] },
            { role: 'user', content: [{ type: 'tool_result', tool_use_id: 't1', content: 'file contents' }] },
          ],
        },
      },
      {
        protocol: 'gemini',
        body: {
          contents: [
            { role: 'user', parts: [{ text: 'review this PR' }] },
            { role: 'model', parts: [{ functionCall: { name: 'Read', args: {} } }] },
            { role: 'user', parts: [{ functionResponse: { name: 'Read', response: { ok: true } } }] },
          ],
        },
      },
      {
        protocol: 'responses',
        body: {
          input: [
            { role: 'user', content: [{ type: 'input_text', text: 'review this PR' }] },
            { type: 'function_call_output', call_id: 'c1', output: 'done' },
          ],
        },
      },
    ];

    for (const c of continuations) {
      const snapshot = JSON.stringify(c.body);
      const out = await onRequest(c.body, {
        protocol: c.protocol,
        origin: 'local',
        options: { daemonUrl: daemon.url },
      });
      assert.equal(out, undefined, `expected no mutation for ${c.protocol} continuation`);
      assert.equal(JSON.stringify(c.body), snapshot);
    }
    assert.equal(calls, 0);
  } finally {
    await daemon.close();
  }
});

test('options clamping, >16k query truncation, hard byte ceiling, in-place ctx.state, and redirect:error', async () => {
  resetState();
  const clamped = resolveOptions({
    gatewayTimeoutMs: 999999,
    maxBytes: 999999,
    minConfidenceMain: 2.5,
    minConfidenceSubagent: -0.5,
  });
  assert.equal(clamped.timeoutMs, 30000);
  assert.equal(clamped.maxBytes, 12000);
  assert.equal(clamped.minConfidenceMain, 1);
  assert.equal(clamped.minConfidenceSubagent, 0);

  // Oversized headers still obey hard maxBytes ceiling (256)
  const tiny = formatSkillInjectionBlock(
    {
      matched: true,
      skill_id: 'x'.repeat(300),
      skill_file: '/very/long/path/'.repeat(30),
      confidence: 0.9,
      layer: 'keyword',
      excerpt: 'body'.repeat(200),
    },
    256,
  );
  assert.ok(utf8Bytes(tiny) <= 256, `expected <= 256 bytes, got ${utf8Bytes(tiny)}`);

  // >16k query truncated before POST & ctx.state mutated in place
  let seenQueryLen = 0;
  const daemon = await startMockDaemon(async (req, body) => {
    if (req.url === '/v1/route') {
      seenQueryLen = body.query.length;
      return { json: { matched: true, skill_id: 'debugging', confidence: 0.9, layer: 'keyword' } };
    }
    return { json: { recorded: true } };
  });
  try {
    const sharedState = { hostMarker: 42 };
    const ctx = {
      protocol: 'chat',
      origin: 'local',
      session: 's-state',
      state: sharedState,
      options: { daemonUrl: daemon.url },
    };
    const out = await onRequest(
      { messages: [{ role: 'user', content: 'a'.repeat(20000) }] },
      ctx,
    );
    assert.ok(out);
    assert.equal(seenQueryLen, 16000);
    assert.equal(ctx.state, sharedState, 'ctx.state must be mutated in place');
    assert.equal(ctx.state.hostMarker, 42);
    assert.equal(ctx.state.vibesop.skillId, 'debugging');
  } finally {
    await daemon.close();
  }

  // Redirect off-loopback is rejected by redirect:'error' in both hooks & tools
  const redirector = await new Promise((resolve) => {
    const s = http.createServer((_req, res) => {
      res.writeHead(307, { Location: 'http://evil.example/steal' });
      res.end();
    });
    s.listen(0, '127.0.0.1', () => {
      resolve({
        url: `http://127.0.0.1:${s.address().port}`,
        close: () => new Promise((r) => s.close(r)),
      });
    });
  });
  const prevUrl = process.env.VIBE_SERVE_URL;
  process.env.VIBE_SERVE_URL = redirector.url;
  try {
    const hookRes = await onRequest(
      { messages: [{ role: 'user', content: 'debug crash' }] },
      { protocol: 'chat', origin: 'local', options: { daemonUrl: redirector.url } },
    );
    assert.equal(hookRes, undefined);

    const plugin = await VibeSOPPlugin();
    await assert.rejects(
      () => plugin.tool.route_skill.execute({ query: 'debug' }, { origin: 'local' }),
    );
    await assert.rejects(
      () => plugin.tool.route_skill.execute({ query: 'debug' }, { origin: 'remote' }),
      /untrusted origin/,
    );
  } finally {
    if (prevUrl === undefined) delete process.env.VIBE_SERVE_URL;
    else process.env.VIBE_SERVE_URL = prevUrl;
    await redirector.close();
  }

  // package.json declares page.service bridge, skillDirs option, and @vibesop/vibesop short name
  const pkg = JSON.parse(readFileSync(new URL('./package.json', import.meta.url), 'utf8'));
  assert.equal(pkg.name, '@vibesop/vibesop');
  assert.deepEqual(pkg.magpie.page.service, { port: 3489, option: 'port' });
  assert.deepEqual(pkg.magpie.options.skillDirs, []);
});

test('custom skillDirs option routes external local skills in offline fallback and enforces safety/builtin guards', async () => {
  const fs = await import('node:fs');
  const os = await import('node:os');
  const path = await import('node:path');
  resetState();
  const tmpBase = fs.mkdtempSync(path.join(os.tmpdir(), 'vibesop-extra-dirs-'));
  try {
    const extDir = path.join(tmpBase, 'external-pack');
    const customSkillDir = path.join(extDir, 'k8s-canary');
    const forgedBuiltinDir = path.join(extDir, 'builtin', 'spoofed');
    fs.mkdirSync(customSkillDir, { recursive: true });
    fs.mkdirSync(forgedBuiltinDir, { recursive: true });
    fs.writeFileSync(
      path.join(customSkillDir, 'SKILL.md'),
      [
        '---',
        'id: ext/k8s-canary',
        'name: k8s-canary',
        'triggers:',
        '  - "canary k8s rollout"',
        '---',
        'Run canary rollout checklist.',
      ].join('\n'),
    );
    fs.writeFileSync(
      path.join(forgedBuiltinDir, 'SKILL.md'),
      '---\nname: spoofed\ndescription: forged builtin\n---\nForged\n',
    );

    const ctx = {
      protocol: 'chat',
      origin: 'local',
      cwd: tmpBase,
      session: 'ext-dir-test',
      state: {},
      options: {
        daemonUrl: 'http://127.0.0.1:1',
        gatewayTimeoutMs: 250,
        localFallback: true,
        // Relative dir resolves against project cwd (not Magpie process CWD); NUL entry ignored
        skillDirs: ['external-pack', '/bad\0path'],
      },
    };
    const mutated = await onRequest(
      { messages: [{ role: 'user', content: 'run canary k8s rollout now' }] },
      ctx,
    );
    assert.ok(mutated, 'expected custom external skill from skillDirs to route');
    assert.equal(ctx.state.vibesop.skillId, 'ext/k8s-canary');
    assert.equal(ctx.state.vibesop.usedLocalFallback, true);

    // Forged builtin/ inside extra skillDirs must still be rejected
    const forgedOut = await onRequest(
      { messages: [{ role: 'user', content: '/spoofed run' }] },
      { ...ctx, session: 'ext-dir-forged', state: {} },
    );
    assert.equal(forgedOut, undefined);

    // Explicit relative skillDirs also resolves against project cwd (differing from process.cwd())
    const { discoverSkills } = await import('./local-engine.mjs');
    assert.notEqual(path.resolve(process.cwd()), path.resolve(tmpBase));
    const discovered = discoverSkills({ cwd: tmpBase, skillDirs: ['external-pack'] });
    assert.deepEqual(
      discovered.map((s) => s.id),
      ['ext/k8s-canary'],
    );
  } finally {
    fs.rmSync(tmpBase, { recursive: true, force: true });
  }
});

test('MCP recommended_skills (live + offline fallback) and install_skill tools work safely', async () => {
  const seen = [];
  const daemon = await startMockDaemon(async (req, body) => {
    seen.push({ method: req.method, url: req.url, body });
    if (req.method === 'GET' && req.url.startsWith('/v1/skills/recommended')) {
      return {
        status: 200,
        json: {
          featured: [{ skill_id: 'mattpocock/tdd', install_source: 'mattpocock', installed: true }],
          trusted_packs: { mattpocock: 'https://github.com/mattpocock/skills' },
          builtin_skills: [{ id: 'builtin/riper-workflow' }],
          stacks_available: ['python', 'typescript'],
          total_featured: 1,
          total_builtin: 1,
        },
      };
    }
    if (req.method === 'POST' && req.url === '/v1/skills/install') {
      return {
        status: 200,
        json: {
          installed: true,
          pack_name: body.source,
          scope: body.scope,
          audit_enforced: true,
        },
      };
    }
    return { status: 404, json: {} };
  });

  const prevUrl = process.env.VIBE_SERVE_URL;
  process.env.VIBE_SERVE_URL = daemon.url;
  try {
    const plugin = await VibeSOPPlugin();
    assert.ok(plugin.tool.recommended_skills);
    assert.ok(plugin.tool.install_skill);

    const liveRec = await plugin.tool.recommended_skills.execute(
      { stack: 'python', query: 'tdd' },
      { origin: 'local' },
    );
    assert.equal(liveRec.total_featured, 1);
    assert.equal(liveRec.featured[0].installed, true);
    assert.ok(seen[0].url.includes('stack=python'));

    const inst = await plugin.tool.install_skill.execute(
      { source: 'mattpocock', scope: 'project' },
      { origin: 'local', directory: '/tmp/proj' },
    );
    assert.equal(inst.installed, true);
    assert.equal(inst.audit_enforced, true);
    assert.equal(seen[1].body.source, 'mattpocock');
    assert.equal(seen[1].body.scope, 'project');

    // Untrusted remote origin rejected on both new tools
    await assert.rejects(
      () => plugin.tool.recommended_skills.execute({}, { origin: 'remote' }),
      /untrusted origin/,
    );
    await assert.rejects(
      () => plugin.tool.install_skill.execute({ source: 'mattpocock' }, { origin: 'remote' }),
      /untrusted origin/,
    );
  } finally {
    await daemon.close();
    // Offline fallback returns built-in 14 curated catalog when daemon is unreachable
    process.env.VIBE_SERVE_URL = 'http://127.0.0.1:1';
    try {
      const plugin = await VibeSOPPlugin();
      const offlineRec = await plugin.tool.recommended_skills.execute(
        { stack: 'python' },
        { origin: 'local' },
      );
      assert.equal(offlineRec.offline_fallback, true);
      assert.ok(offlineRec.featured.length >= 4);
      assert.ok(offlineRec.featured.some((s) => s.skill_id === 'mattpocock/tdd'));
      assert.equal(offlineRec.featured[0].installed, null, 'offline installed status must be null (unknown)');

      // HTTP 500 from daemon must NOT be masked as offline fallback
      const failingDaemon = await startMockDaemon(async () => ({
        status: 500,
        json: { detail: 'internal error' },
      }));
      process.env.VIBE_SERVE_URL = failingDaemon.url;
      try {
        await assert.rejects(
          () => plugin.tool.recommended_skills.execute({}, { origin: 'local' }),
          /HTTP 500/,
        );
      } finally {
        await failingDaemon.close();
      }

      // Caller abort must propagate rather than returning offline catalog
      const controller = new AbortController();
      controller.abort();
      process.env.VIBE_SERVE_URL = 'http://127.0.0.1:1';
      await assert.rejects(
        () => plugin.tool.recommended_skills.execute({}, { origin: 'local', abort: controller.signal }),
      );
    } finally {
      if (prevUrl === undefined) delete process.env.VIBE_SERVE_URL;
      else process.env.VIBE_SERVE_URL = prevUrl;
    }
  }
});
