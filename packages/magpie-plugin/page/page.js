import {
  FEATURED_SKILLS,
  filterFeaturedSkills,
  getAvailableStacks,
} from './featured-catalog.mjs';

const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '::1', '[::1]']);

let daemonOnline = false;
let currentSkills = FEATURED_SKILLS.map((s) => ({ ...s, installed: false }));
let currentPolicy = {
  allow_install: true,
  allow_untrusted_install: false,
  global_scope_allowed: true,
};
let builtinCount = 0;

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

function setInstallStatus(message, kind = '') {
  const el = document.getElementById('install-status');
  if (!el) return;
  el.textContent = message;
  el.className = kind ? `status-msg ${kind}` : 'status-msg';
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

function buildHeaders(json = false) {
  const headers = {};
  if (json) headers['Content-Type'] = 'application/json';
  const tokenInput = document.getElementById('daemon-token');
  const token = String(tokenInput?.value || '').trim();
  if (token) headers.Authorization = `Bearer ${token}`;
  return headers;
}

function populateStackFilter(stacks) {
  const select = document.getElementById('filter-stack');
  if (!select) return;
  const currentVal = select.value;
  while (select.options.length > 1) {
    select.remove(1);
  }
  for (const st of stacks) {
    const opt = document.createElement('option');
    opt.value = st;
    opt.textContent = st;
    select.appendChild(opt);
  }
  if (stacks.includes(currentVal)) {
    select.value = currentVal;
  }
}

async function installSource(source, triggerBtn = null) {
  const trimmed = String(source || '').trim();
  if (!trimmed) {
    setInstallStatus('请先输入可信包名或 GitHub HTTPS 地址', 'err');
    return;
  }
  const { baseUrl, bridged } = resolveServiceBase();
  if (!bridged && !isLoopback(baseUrl)) {
    setInstallStatus('安全拦截：仅允许连接本机 Loopback 伴生服务', 'err');
    return;
  }
  if (!daemonOnline) {
    setInstallStatus('伴生服务离线：请先运行 vibe serve 后再执行审计安装', 'err');
    return;
  }
  const scopeSelect = document.getElementById('install-scope');
  const scope = scopeSelect?.value === 'global' ? 'global' : 'project';

  if (triggerBtn) triggerBtn.disabled = true;
  setInstallStatus(`正在对 ${trimmed} 执行安全审计并安装（${scope}）…`);
  try {
    const resp = await fetch(`${baseUrl}/v1/skills/install`, {
      method: 'POST',
      headers: buildHeaders(true),
      body: JSON.stringify({ source: trimmed, scope }),
      redirect: 'error',
      signal: AbortSignal.timeout(60000),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const detail = data?.detail || `HTTP ${resp.status}`;
      setInstallStatus(`安装被拒绝：${detail}`, 'err');
      return;
    }
    if (data.installed) {
      setInstallStatus(`✓ 已通过安全审计并安装 ${data.pack_name}（${data.scope}）`, 'ok');
      await refresh();
    } else {
      setInstallStatus(`安装未完成：${data.message || '未知原因'}`, 'err');
    }
  } catch (err) {
    setInstallStatus(`安装请求失败：${err instanceof Error ? err.message : String(err)}`, 'err');
  } finally {
    if (triggerBtn) triggerBtn.disabled = !daemonOnline || !currentPolicy.allow_install;
  }
}

function renderRecommendedSkills() {
  const container = document.getElementById('recommended-list');
  if (!container) return;
  const stack = document.getElementById('filter-stack')?.value || '';
  const query = document.getElementById('filter-query')?.value || '';

  const filtered = filterFeaturedSkills({ stack, query }, currentSkills);
  container.textContent = '';

  const customBtn = document.getElementById('btn-install-custom');
  if (customBtn) {
    customBtn.disabled = !daemonOnline || !currentPolicy.allow_install;
  }
  const scopeSelect = document.getElementById('install-scope');
  if (scopeSelect) {
    const globalOpt = scopeSelect.querySelector('option[value="global"]');
    if (globalOpt) {
      globalOpt.disabled = !currentPolicy.global_scope_allowed;
      if (!currentPolicy.global_scope_allowed && scopeSelect.value === 'global') {
        scopeSelect.value = 'project';
      }
    }
  }

  const summaryParts = [`精选推荐 ${filtered.length}/${currentSkills.length} 项`];
  if (daemonOnline && builtinCount > 0) {
    summaryParts.push(`内置核心技能 ${builtinCount} 项`);
  } else if (!daemonOnline) {
    summaryParts.push('离线目录浏览模式（启动 vibe serve 后可一键审计安装）');
  }
  setText('catalog-summary', summaryParts.join(' · '));

  if (filtered.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'note';
    empty.textContent = '没有匹配的推荐技能，可尝试清空筛选条件。';
    container.appendChild(empty);
    return;
  }

  for (const skill of filtered) {
    const card = document.createElement('div');
    card.className = 'skill-item';

    const head = document.createElement('div');
    head.className = 'skill-head';

    const titleWrap = document.createElement('div');
    const title = document.createElement('div');
    title.className = 'skill-title';
    title.textContent = skill.name || skill.skill_id;
    const meta = document.createElement('div');
    meta.className = 'skill-meta';
    const rating = Math.round(Number(skill.quality_rating || 0) * 100);
    meta.textContent = `${skill.skill_id} · ${skill.category || 'general'} · 评分 ${rating}`;
    titleWrap.appendChild(title);
    titleWrap.appendChild(meta);

    const pill = document.createElement('span');
    pill.className = skill.installed ? 'pill installed' : 'pill';
    pill.textContent = skill.installed ? '已安装' : `包: ${skill.install_source}`;

    head.appendChild(titleWrap);
    head.appendChild(pill);

    const desc = document.createElement('div');
    desc.className = 'skill-desc';
    desc.textContent = skill.description || '';

    const foot = document.createElement('div');
    foot.className = 'skill-foot';

    const stackText = document.createElement('span');
    stackText.className = 'skill-meta';
    stackText.textContent =
      Array.isArray(skill.stacks) && skill.stacks.length > 0
        ? `技术栈: ${skill.stacks.join(', ')}`
        : '通用工程技能';

    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = skill.installed ? 'secondary' : '';
    btn.textContent = skill.installed ? '重新校验安装' : '审计并安装';
    btn.disabled = !daemonOnline || !currentPolicy.allow_install;
    if (!daemonOnline) {
      btn.title = '请先启动 vibe serve';
    }
    btn.addEventListener('click', () => {
      void installSource(skill.install_source, btn);
    });

    foot.appendChild(stackText);
    foot.appendChild(btn);

    card.appendChild(head);
    card.appendChild(desc);
    card.appendChild(foot);
    container.appendChild(card);
  }
}

async function refresh() {
  const badge = document.getElementById('status-badge');
  const { baseUrl, bridged } = resolveServiceBase();

  if (!bridged && !isLoopback(baseUrl)) {
    daemonOnline = false;
    badge.className = 'badge err';
    badge.textContent = '仅允许本机 Loopback 地址';
    renderRecommendedSkills();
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
      daemonOnline = false;
      badge.className = 'badge err';
      badge.textContent = `在线 · v${health.version || '?'}（需 Bearer Token）`;
      renderRecommendedSkills();
      return;
    }
    if (!statsRes.ok) {
      daemonOnline = false;
      badge.className = 'badge err';
      badge.textContent = `统计读取失败 (HTTP ${statsRes.status})`;
      renderRecommendedSkills();
      return;
    }

    daemonOnline = true;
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

    // Fetch live recommended skills + installed status + policy (fail closed on error)
    try {
      const recRes = await fetch(`${baseUrl}/v1/skills/recommended`, {
        headers: buildHeaders(),
        redirect: 'error',
        signal: AbortSignal.timeout(3000),
      });
      if (!recRes.ok) {
        currentPolicy = {
          allow_install: false,
          allow_untrusted_install: false,
          global_scope_allowed: false,
        };
        setInstallStatus(`推荐目录与安装策略加载失败 (HTTP ${recRes.status})，已禁用安装操作`, 'err');
      } else {
        const rec = await recRes.json();
        if (Array.isArray(rec.featured)) {
          currentSkills = rec.featured;
        }
        if (Array.isArray(rec.stacks_available)) {
          populateStackFilter(rec.stacks_available);
        }
        if (rec.install_policy && typeof rec.install_policy === 'object') {
          currentPolicy = { ...currentPolicy, ...rec.install_policy };
        }
        builtinCount = Number(rec.total_builtin || 0);
      }
    } catch {
      currentPolicy = {
        allow_install: false,
        allow_untrusted_install: false,
        global_scope_allowed: false,
      };
      setInstallStatus('无法读取伴生服务安装策略，已暂禁安装按钮', 'err');
    }
    renderRecommendedSkills();
  } catch {
    daemonOnline = false;
    builtinCount = 0;
    currentSkills = FEATURED_SKILLS.map((s) => ({ ...s, installed: false }));
    badge.className = 'badge err';
    badge.textContent = '离线（纯 JS 快速模式）';
    renderRecommendedSkills();
  }
}

populateStackFilter(getAvailableStacks(FEATURED_SKILLS));
renderRecommendedSkills();

document.getElementById('btn-refresh')?.addEventListener('click', () => {
  void refresh();
});
document.getElementById('filter-stack')?.addEventListener('change', () => {
  renderRecommendedSkills();
});
document.getElementById('filter-query')?.addEventListener('input', () => {
  renderRecommendedSkills();
});
document.getElementById('btn-install-custom')?.addEventListener('click', () => {
  const input = document.getElementById('install-source');
  const btn = document.getElementById('btn-install-custom');
  void installSource(input?.value || '', btn);
});

void refresh();
