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

test('sticky deterministic replay keeps Prompt Cache prefix byte-identical across Turn 1 -> Turn 2 (tool_result) -> Turn 3 in all 4 protocols', async () => {
  resetState();
  let routeCalls = 0;
  let observeCalls = 0;

  const daemon = await startMockDaemon(async (req, body) => {
    if (req.url === '/v1/route') {
      routeCalls += 1;
      return {
        status: 200,
        json: {
          matched: true,
          skill_id: 'builtin/systematic-debugging',
          skill_file: '/repo/core/skills/systematic-debugging/SKILL.md',
          confidence: 0.91,
          layer: 'keyword',
          excerpt: 'Reproduce -> isolate -> verify with a regression test.',
        },
      };
    }
    if (req.url === '/v1/observe') {
      observeCalls += 1;
      return { status: 200, json: { recorded: true } };
    }
    return { status: 404, json: {} };
  });

  try {
    const baseOpts = { daemonUrl: daemon.url, stickyReplay: true };

    // 1. Anthropic: Turn 1 -> Turn 2 (tool_result) -> Turn 3 (tool_result) -> Turn 1 retry
    const anthTurn1 = {
      model: 'claude-sonnet-4-5',
      system: [{ type: 'text', text: 'SYS', cache_control: { type: 'ephemeral' } }],
      tools: [{ name: 'Read' }],
      messages: [{ role: 'user', content: [{ type: 'text', text: 'debug race condition in cache.py' }] }],
    };
    const anthCtx1 = {
      protocol: 'anthropic',
      origin: 'local',
      kind: 'subagent',
      session: 'sticky-anth',
      cwd: '/repo',
      state: {},
      options: baseOpts,
    };
    const anthOut1 = await onRequest(anthTurn1, anthCtx1);
    assert.ok(anthOut1);
    assert.equal(routeCalls, 1);
    assert.equal(anthCtx1.state.vibesop.replayed, false);
    await onResponse({ content: [{ type: 'text', text: 'reading systematic-debugging' }] }, anthCtx1);
    assert.equal(observeCalls, 1);

    // Client sends Turn 2 WITHOUT the gateway-injected block in messages[0]
    const anthTurn2 = {
      ...anthTurn1,
      messages: [
        { role: 'user', content: [{ type: 'text', text: 'debug race condition in cache.py' }] },
        { role: 'assistant', content: [{ type: 'tool_use', id: 'tu_1', name: 'Read', input: {} }] },
        { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'tu_1', content: 'ok' }] },
      ],
    };
    const anthCtx2 = { ...anthCtx1, state: {} };
    const anthOut2 = await onRequest(anthTurn2, anthCtx2);
    assert.ok(anthOut2, 'Turn 2 must replay byte-identical skill block into messages[0]');
    assert.equal(routeCalls, 1, 'Turn 2 replay must NOT make a daemon /v1/route call');
    assert.equal(anthCtx2.state.vibesop.replayed, true);
    assert.deepEqual(
      anthOut2.messages[0],
      anthOut1.messages[0],
      'messages[0] MUST be byte-identical between Turn 1 and Turn 2 for 100% KV cache hit',
    );
    assert.deepEqual(anthOut2.messages[2], anthTurn2.messages[2], 'tool_result turn stays untouched');
    // onResponse on replay-only turn must NOT inflate /v1/observe counters
    await onResponse({ content: [{ type: 'text', text: 'fixed' }] }, anthCtx2);
    assert.equal(observeCalls, 1, 'replay-only turn must not double-count /v1/observe');

    // Turn 1 retry (e.g. after 429): replays immediately with 0 extra daemon calls
    const anthRetryCtx = { ...anthCtx1, state: {} };
    const anthRetryOut = await onRequest(anthTurn1, anthRetryCtx);
    assert.deepEqual(anthRetryOut.messages[0], anthOut1.messages[0]);
    assert.equal(routeCalls, 1);

    // 2. OpenAI Chat: Turn 1 -> Turn 2 (tool role)
    const chatT1 = {
      model: 'gpt-4.1',
      messages: [
        { role: 'system', content: 'SYS' },
        { role: 'user', content: 'debug cache lock' },
      ],
    };
    const chatCtx = {
      protocol: 'chat',
      origin: 'local',
      kind: 'subagent',
      session: 'sticky-chat',
      cwd: '/repo',
      state: {},
      options: baseOpts,
    };
    const chatOut1 = await onRequest(chatT1, chatCtx);
    assert.ok(chatOut1);
    const chatT2 = {
      model: 'gpt-4.1',
      messages: [
        { role: 'system', content: 'SYS' },
        { role: 'user', content: 'debug cache lock' },
        { role: 'assistant', tool_calls: [{ id: 'c1', type: 'function', function: { name: 'Read', arguments: '{}' } }] },
        { role: 'tool', tool_call_id: 'c1', content: 'file text' },
      ],
    };
    const chatOut2 = await onRequest(chatT2, { ...chatCtx, state: {} });
    assert.deepEqual(chatOut2.messages[1], chatOut1.messages[1]);
    assert.equal(chatOut2.messages[0].content, 'SYS');

    // 3. OpenAI Responses: Turn 1 (string input) -> Turn 2 (array input with function_call_output)
    const respCtx = {
      protocol: 'responses',
      origin: 'local',
      kind: 'subagent',
      session: 'sticky-resp',
      cwd: '/repo',
      state: {},
      options: baseOpts,
    };
    const respOut1 = await onRequest(
      { model: 'o4-mini', instructions: 'SYS', input: 'debug deadlock' },
      respCtx,
    );
    assert.ok(respOut1);
    const respOut2 = await onRequest(
      {
        model: 'o4-mini',
        instructions: 'SYS',
        input: [
          { type: 'message', role: 'user', content: 'debug deadlock' },
          { type: 'function_call_output', call_id: 'fc_1', output: 'trace' },
        ],
      },
      { ...respCtx, state: {} },
    );
    assert.equal(respOut2.input[0].content, respOut1.input);

    // 4. Gemini: Turn 1 -> Turn 2 (functionResponse)
    const gemCtx = {
      protocol: 'gemini',
      origin: 'local',
      kind: 'subagent',
      session: 'sticky-gem',
      cwd: '/repo',
      state: {},
      options: baseOpts,
    };
    const gemOut1 = await onRequest(
      {
        systemInstruction: { parts: [{ text: 'SYS' }] },
        contents: [{ role: 'user', parts: [{ text: 'debug timeout' }] }],
      },
      gemCtx,
    );
    assert.ok(gemOut1);
    const gemOut2 = await onRequest(
      {
        systemInstruction: { parts: [{ text: 'SYS' }] },
        contents: [
          { role: 'user', parts: [{ text: 'debug timeout' }] },
          { role: 'model', parts: [{ functionCall: { name: 'Read', args: {} } }] },
          { role: 'user', parts: [{ functionResponse: { name: 'Read', response: { ok: true } } }] },
        ],
      },
      { ...gemCtx, state: {} },
    );
    assert.deepEqual(gemOut2.contents[0], gemOut1.contents[0]);
  } finally {
    await daemon.close();
  }
});

test('sticky replay isolates parallel sub-agents sharing one session, skips edited history, preserves Turn 1 on casual follow-up, and respects stickyReplay:false', async () => {
  resetState();
  const daemon = await startMockDaemon(async (_req, body) => {
    if (body.query.includes('auth')) {
      return {
        json: { matched: true, skill_id: 'builtin/code-review', confidence: 0.9, layer: 'keyword', excerpt: 'Auth review SOP' },
      };
    }
    if (body.query.includes('tests')) {
      return {
        json: { matched: true, skill_id: 'builtin/test-generation', confidence: 0.9, layer: 'keyword', excerpt: 'Unit test SOP' },
      };
    }
    return { json: { matched: false } };
  });

  try {
    const opts = { daemonUrl: daemon.url, stickyReplay: true };
    // Parallel sub-agent A & B share the exact same parent session + kind='subagent'
    const sharedCtx = { protocol: 'anthropic', origin: 'local', kind: 'subagent', session: 'parent-sess', cwd: '/repo', options: opts };

    const outA1 = await onRequest({ messages: [{ role: 'user', content: 'review auth.py' }] }, { ...sharedCtx, state: {} });
    const outB1 = await onRequest({ messages: [{ role: 'user', content: 'write unit tests for cache.py' }] }, { ...sharedCtx, state: {} });
    assert.ok(outA1.messages[0].content.includes('builtin/code-review'));
    assert.ok(outB1.messages[0].content.includes('builtin/test-generation'));

    // Both sub-agents continue with tool_result -> each replays its own exact block without cross-talk
    const outA2 = await onRequest(
      {
        messages: [
          { role: 'user', content: 'review auth.py' },
          { role: 'assistant', content: [{ type: 'tool_use', id: 'a1', name: 'Read', input: {} }] },
          { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'a1', content: 'ok' }] },
        ],
      },
      { ...sharedCtx, state: {} },
    );
    const outB2 = await onRequest(
      {
        messages: [
          { role: 'user', content: 'write unit tests for cache.py' },
          { role: 'assistant', content: [{ type: 'tool_use', id: 'b1', name: 'Read', input: {} }] },
          { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'b1', content: 'ok' }] },
        ],
      },
      { ...sharedCtx, state: {} },
    );
    assert.equal(outA2.messages[0].content, outA1.messages[0].content);
    assert.equal(outB2.messages[0].content, outB1.messages[0].content);

    // Casual unmatched user follow-up on Turn 3 still preserves M0 replay while leaving Turn 3 untouched
    const outFollowUp = await onRequest(
      {
        messages: [
          { role: 'user', content: 'review auth.py' },
          { role: 'assistant', content: 'Found 2 issues.' },
          { role: 'user', content: 'looks good, thanks' },
        ],
      },
      { ...sharedCtx, state: {} },
    );
    assert.equal(outFollowUp.messages[0].content, outA1.messages[0].content);
    assert.equal(outFollowUp.messages[2].content, 'looks good, thanks');

    // Edited / compacted historical messages[0] has different hash -> replay skips safely (returns undefined)
    const edited = await onRequest(
      {
        messages: [
          { role: 'user', content: '[compacted summary of auth review]' },
          { role: 'assistant', content: [{ type: 'tool_use', id: 'a2', name: 'Read', input: {} }] },
          { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'a2', content: 'ok' }] },
        ],
      },
      { ...sharedCtx, state: {} },
    );
    assert.equal(edited, undefined);

    // stickyReplay: false disables replay completely
    const optOut = await onRequest(
      {
        messages: [
          { role: 'user', content: 'review auth.py' },
          { role: 'assistant', content: [{ type: 'tool_use', id: 'a3', name: 'Read', input: {} }] },
          { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'a3', content: 'ok' }] },
        ],
      },
      { ...sharedCtx, options: { daemonUrl: daemon.url, stickyReplay: false }, state: {} },
    );
    assert.equal(optOut, undefined);
  } finally {
    await daemon.close();
  }
});

test('sticky replay hardening: Anthropic cache_control relocation, responses previous_response_id & input_text[], LRU refresh, index>0 isolation, ctx.query override, ordered markers, maxBytes ceiling', async () => {
  resetState();
  let calls = 0;
  const daemon = await startMockDaemon(async (_req, body) => {
    calls += 1;
    return {
      json: {
        matched: true,
        skill_id: `skill/${body.query.slice(0, 24).replace(/\s+/g, '-')}`,
        confidence: 0.9,
        layer: 'keyword',
        excerpt: 'A'.repeat(400),
      },
    };
  });

  try {
    const opts = { daemonUrl: daemon.url, stickyReplay: true, maxBytes: 1200 };

    // P0-1: Anthropic cache_control moves to appended block so M0+skill is cached on Turn 1 & Turn 2
    const anthCacheBody = {
      model: 'claude-sonnet-4-5',
      messages: [
        {
          role: 'user',
          content: [{ type: 'text', text: 'debug lock', cache_control: { type: 'ephemeral' } }],
        },
      ],
    };
    const anthCacheCtx = { protocol: 'anthropic', origin: 'local', kind: 'subagent', session: 'cc-sess', cwd: '/repo', options: opts };
    const ccOut1 = await onRequest(anthCacheBody, { ...anthCacheCtx, state: {} });
    assert.equal(ccOut1.messages[0].content.length, 2);
    assert.equal(ccOut1.messages[0].content[0].cache_control, undefined, 'cache_control moved off prev block');
    assert.deepEqual(ccOut1.messages[0].content[1].cache_control, { type: 'ephemeral' }, 'cache_control placed on appended skill block');
    const ccOut2 = await onRequest(
      {
        model: 'claude-sonnet-4-5',
        messages: [
          ...anthCacheBody.messages,
          { role: 'assistant', content: [{ type: 'tool_use', id: 't1', name: 'Read', input: {} }] },
          { role: 'user', content: [{ type: 'tool_result', tool_use_id: 't1', content: 'ok' }] },
        ],
      },
      { ...anthCacheCtx, state: {} },
    );
    assert.deepEqual(ccOut2.messages[0], ccOut1.messages[0]);

    // P0-2: Responses previous_response_id isolates stateful delta turns at index 0
    const prevCalls = calls;
    const statefulCtx = { protocol: 'responses', origin: 'local', session: 'resp-stateful', cwd: '/repo', options: opts };
    const st1 = await onRequest({ model: 'o4-mini', input: 'fix the failing test' }, { ...statefulCtx, state: {} });
    assert.ok(st1);
    assert.equal(calls, prevCalls + 1);
    // Stateful continuation with previous_response_id & same text must NOT collide with Turn 1 anchor
    const st2 = await onRequest(
      { model: 'o4-mini', previous_response_id: 'resp_001', input: 'fix the failing test' },
      { ...statefulCtx, state: {} },
    );
    assert.ok(st2);
    assert.equal(calls, prevCalls + 2, 'stateful delta turn with previous_response_id must route freshly');

    // P1-6: Responses string -> input_text[] transition merges into single input_text part
    const stArrCtx = { protocol: 'responses', origin: 'local', session: 'resp-arr', cwd: '/repo', options: opts };
    const stArr1 = await onRequest({ model: 'o4-mini', input: 'audit parser' }, { ...stArrCtx, state: {} });
    const stArr2 = await onRequest(
      {
        model: 'o4-mini',
        input: [
          { type: 'message', role: 'user', content: [{ type: 'input_text', text: 'audit parser' }] },
          { type: 'function_call_output', call_id: 'f1', output: 'ok' },
        ],
      },
      { ...stArrCtx, state: {} },
    );
    assert.equal(stArr2.input[0].content.length, 1, 'single merged input_text block');
    assert.equal(stArr2.input[0].content[0].text, stArr1.input);

    // P1-4: Parallel sub-agents sharing session do NOT cross-replay at index > 0 (rootHash isolation)
    const parCtx = { protocol: 'anthropic', origin: 'local', kind: 'subagent', session: 'par-root', cwd: '/repo', options: opts };
    await onRequest(
      {
        messages: [
          { role: 'user', content: 'subagent A root task' },
          { role: 'assistant', content: 'done step 1' },
          { role: 'user', content: 'run tests now' },
        ],
      },
      { ...parCtx, state: {} },
    );
    // Sub-agent B has different root task at index 0, same follow-up text at index 2 -> must NOT replay A's index 2 anchor
    const parB = await onRequest(
      {
        messages: [
          { role: 'user', content: 'subagent B different root' },
          { role: 'assistant', content: 'done step 1' },
          { role: 'user', content: 'run tests now' },
          { role: 'assistant', content: [{ type: 'tool_use', id: 'x', name: 'Bash', input: {} }] },
          { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'x', content: 'ok' }] },
        ],
      },
      { ...parCtx, state: {} },
    );
    assert.equal(parB, undefined, 'Sub-agent B must never inherit Sub-agent A index:2 anchor');

    // P1-5: Distinct ctx.query overrides on identical messages[0] do NOT collide
    const qCtx = { protocol: 'chat', origin: 'local', session: 'q-override', cwd: '/repo', options: opts };
    const q1 = await onRequest({ messages: [{ role: 'user', content: 'proceed' }] }, { ...qCtx, query: 'route alpha task', state: {} });
    const q2 = await onRequest({ messages: [{ role: 'user', content: 'proceed' }] }, { ...qCtx, query: 'route beta task', state: {} });
    assert.ok(q1.messages[0].content.includes('skill/route-alpha-task'));
    assert.ok(q2.messages[0].content.includes('skill/route-beta-task'));

    // P1-3: Active Turn-0 anchor LRU refresh survives >16 subsequent anchors in same session
    const lruCtx = { protocol: 'chat', origin: 'local', kind: 'subagent', session: 'lru-sess', cwd: '/repo', options: opts };
    const lruHot1 = await onRequest({ messages: [{ role: 'user', content: 'hot root task' }] }, { ...lruCtx, state: {} });
    for (let i = 0; i < 18; i += 1) {
      // Touch hot root task periodically via tool_result so LRU refreshes it
      if (i % 5 === 0) {
        const hit = await onRequest(
          {
            messages: [
              { role: 'user', content: 'hot root task' },
              { role: 'assistant', tool_calls: [{ id: `c${i}`, type: 'function', function: { name: 'Read', arguments: '{}' } }] },
              { role: 'tool', tool_call_id: `c${i}`, content: 'ok' },
            ],
          },
          { ...lruCtx, state: {} },
        );
        assert.ok(hit);
      }
      await onRequest({ messages: [{ role: 'user', content: `ephemeral subagent task ${i}` }] }, { ...lruCtx, state: {} });
    }
    const lruHotAfter = await onRequest(
      {
        messages: [
          { role: 'user', content: 'hot root task' },
          { role: 'assistant', tool_calls: [{ id: 'cf', type: 'function', function: { name: 'Read', arguments: '{}' } }] },
          { role: 'tool', tool_call_id: 'cf', content: 'ok' },
        ],
      },
      { ...lruCtx, state: {} },
    );
    assert.ok(lruHotAfter, 'actively replayed Turn-0 anchor must survive >16 anchors via LRU refresh');
    assert.equal(lruHotAfter.messages[0].content, lruHot1.messages[0].content);

    // P2-7: Reversed closing/opening markers in user prose do NOT suppress routing
    const revOut = await onRequest(
      { messages: [{ role: 'user', content: 'discuss </vibesop-skill-routing> before <vibesop-skill-routing>' }] },
      { protocol: 'chat', origin: 'local', session: 'rev-marker', cwd: '/repo', options: opts, state: {} },
    );
    assert.ok(revOut, 'reversed markers must not falsely set hasOwnBlock');

    // P2-9: Reduced opts.maxBytes skips oversized stored anchor; whitespace session is ignored
    const reducedMax = await onRequest(
      {
        messages: [
          { role: 'user', content: 'hot root task' },
          { role: 'assistant', tool_calls: [{ id: 'cm', type: 'function', function: { name: 'Read', arguments: '{}' } }] },
          { role: 'tool', tool_call_id: 'cm', content: 'ok' },
        ],
      },
      { ...lruCtx, options: { ...opts, maxBytes: 256 }, state: {} },
    );
    assert.equal(reducedMax, undefined, 'oversized anchor must not replay when maxBytes shrunk');
  } finally {
    await daemon.close();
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
