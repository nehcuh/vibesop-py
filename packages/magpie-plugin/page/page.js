const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '::1', '[::1]']);

function isLoopback(raw) {
  try {
    const u = new URL(raw);
    return (u.protocol === 'http:' || u.protocol === 'https:') && LOOPBACK_HOSTS.has(u.hostname.toLowerCase());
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

async function refresh() {
  const input = document.getElementById('daemon-url');
  const badge = document.getElementById('status-badge');
  const baseUrl = String(input?.value || 'http://127.0.0.1:3489').trim().replace(/\/+$/, '');

  if (!isLoopback(baseUrl)) {
    badge.className = 'badge err';
    badge.textContent = '仅允许本机 Loopback 地址';
    return;
  }

  try {
    const healthRes = await fetch(`${baseUrl}/health`, { signal: AbortSignal.timeout(2000) });
    if (!healthRes.ok) throw new Error(`HTTP ${healthRes.status}`);
    const health = await healthRes.json();
    badge.className = 'badge ok';
    badge.textContent = `在线 · v${health.version || '?'}`;

    const statsRes = await fetch(`${baseUrl}/v1/stats`, { signal: AbortSignal.timeout(2000) });
    if (!statsRes.ok) return;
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
