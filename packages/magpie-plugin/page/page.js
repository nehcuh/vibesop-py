const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '::1', '[::1]']);

function isLoopback(raw) {
  try {
    const u = new URL(raw);
    return (
      (u.protocol === 'http:' || u.protocol === 'https:') &&
      LOOPBACK_HOSTS.has(u.hostname.toLowerCase())
    );
  } catch {
    return false;
  }
}

function pct(val) {
  return `${Math.round(Number(val || 0) * 1000) / 10}%`;
}

function setText(id, text) {
  const el = document.getElementById(id);
  if (el) el.textContent = text;
}

/**
 * Resolve the companion API base URL:
 * - Inside Magpie's sandboxed iframe (`connect-src 'none'`), use the bridged
 *   same-origin service proxy exposed via `window.magpie?.service` (configured by
 *   `magpie.page.service` in package.json).
 * - Outside Magpie (standalone preview), validate loopback input URL.
 */
function resolveServiceBase() {
  const bridged = typeof window !== 'undefined' ? window.magpie?.service : '';
  if (typeof bridged === 'string' && bridged.trim()) {
    return { baseUrl: bridged.trim().replace(/\/+$/, ''), bridged: true };
  }
  const input = document.getElementById('daemon-url');
  const raw = String(input?.value || 'http://127.0.0.1:3489').trim().replace(/\/+$/, '');
  return { baseUrl: raw, bridged: false };
}

function buildHeaders() {
  const tokenInput = document.getElementById('daemon-token');
  const token = String(tokenInput?.value || '').trim();
  return token ? { Authorization: `Bearer ${token}` } : {};
}

async function refresh() {
  const badge = document.getElementById('status-badge');
  const { baseUrl, bridged } = resolveServiceBase();

  if (!bridged && !isLoopback(baseUrl)) {
    badge.className = 'badge err';
    badge.textContent = '仅允许本机 Loopback 地址';
    return;
  }

  try {
    const healthRes = await fetch(`${baseUrl}/health`, {
      redirect: 'error',
      signal: AbortSignal.timeout(2000),
    });
    if (!healthRes.ok) throw new Error(`HTTP ${healthRes.status}`);
    const health = await healthRes.json();

    const statsRes = await fetch(`${baseUrl}/v1/stats`, {
      headers: buildHeaders(),
      redirect: 'error',
      signal: AbortSignal.timeout(2000),
    });
    if (statsRes.status === 401 || statsRes.status === 403) {
      badge.className = 'badge err';
      badge.textContent = `在线 · v${health.version || '?'}（需 Bearer Token）`;
      return;
    }
    if (!statsRes.ok) {
      badge.className = 'badge err';
      badge.textContent = `统计读取失败 (HTTP ${statsRes.status})`;
      return;
    }

    badge.className = 'badge ok';
    badge.textContent = `在线 · v${health.version || '?'}${bridged ? ' (Magpie Bridge)' : ''}`;

    const stats = await statsRes.json();
    const t = stats.telemetry || {};
    const c = stats.cache || {};

    setText('m-match-rate', pct(t.match_rate));
    setText('m-tokens-saved', Number(t.estimated_tokens_saved || 0).toLocaleString());
    setText('m-subagent', `${t.subagent_matched || 0} / ${t.subagent_routes || 0}`);
    setText('m-cache-rate', pct(c.hit_rate));
    setText('m-adoption', pct(t.adoption_rate));
    setText('m-blocked', String(t.blocked_unsafe_skills || 0));
  } catch {
    badge.className = 'badge err';
    badge.textContent = '离线（未启动 vibe serve）';
  }
}

document.getElementById('btn-refresh')?.addEventListener('click', () => {
  void refresh();
});

void refresh();
