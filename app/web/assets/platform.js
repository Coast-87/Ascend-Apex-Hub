/* Ascend Apex Platform — Zero-Build ESM Console */
import { initCommanderModule } from './commander.js?v=28';

const SVG_NS = 'http://www.w3.org/2000/svg';
const THEME_KEY = 'apex-platform-theme-v3';
const TABS = new Set(['progress', 'compute', 'commander', 'team']);
let commanderApi = null;

const byId = (id) => document.getElementById(id);

const state = {
  me: null,
  activeWorkspace: null,
  isCaptain: false,
  activeTab: 'progress',
  ops: [],
  opConfigMap: new Map(),
  boardTeamName: '',
  nodes: [],
  queuedJobs: [],
  judge: null,
  runs: [],
  members: [],
  connectedAgents: [],
  invites: [],
  skills: null,
  events: [],
  eventIds: new Set(),
  sse: null,
  sseRetryMs: 1500,
  sseTimer: null,
  drawerOpSlug: null,
  drawerDetail: null,
  onboardToken: '',
  onboardTab: 'mcp',
  onboardNpuVis: 'team_shared',
  onboardSubKind: 'probe',
  confirmHandler: null,
  tickTimer: null,
};

/* ================================
   Theme & Clipboard & Toasts
   ================================ */
function loadSavedTheme() {
  try {
    const saved = localStorage.getItem(THEME_KEY);
    if (saved === 'dark' || saved === 'light') return saved;
  } catch {}
  return 'light';
}

function applyTheme(theme, persist = false) {
  document.documentElement.dataset.theme = theme;
  if (persist) {
    try {
      localStorage.setItem(THEME_KEY, theme);
    } catch {}
  }
}

function showToast(message, kind = 'info') {
  const stack = byId('toast-stack');
  if (!stack) return;
  const el = document.createElement('div');
  el.className = `toast toast-${kind}`;
  const dot = document.createElement('span');
  const dotKind =
    kind === 'success' ? 'emerald' : kind === 'warn' ? 'amber' : kind === 'error' ? 'crimson' : 'cobalt';
  dot.className = `dot dot-${dotKind}`;
  const text = document.createElement('span');
  text.textContent = message;
  el.append(dot, text);
  stack.appendChild(el);
  window.setTimeout(() => {
    el.remove();
  }, 3600);
}

async function copyText(text, successMsg = '已复制到剪贴板') {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.className = 'sr-only';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      ta.remove();
    }
    showToast(successMsg, 'success');
    return true;
  } catch {
    showToast('自动复制失败，请手动选中复制', 'warn');
    return false;
  }
}

/* ================================
   API Client Helpers
   ================================ */
async function apiFetch(path, options = {}) {
  const method = (options.method || 'GET').toUpperCase();
  const headers = { ...(options.headers || {}) };
  if (method !== 'GET' && method !== 'HEAD') {
    headers['X-Apex-Requested-With'] = 'web';
  }
  if (options.body && !(options.body instanceof FormData) && !headers['Content-Type']) {
    headers['Content-Type'] = 'application/json';
  }
  const res = await fetch(path, {
    credentials: 'same-origin',
    cache: 'no-store',
    ...options,
    method,
    headers,
  });
  if (res.status === 401) {
    const next = encodeURIComponent(window.location.pathname + window.location.hash);
    window.location.replace(`/login?next=${next}`);
    throw new Error('UNAUTHENTICATED');
  }
  let data = null;
  const ct = res.headers.get('content-type') || '';
  if (ct.includes('application/json')) {
    data = await res.json().catch(() => null);
  }
  if (!res.ok) {
    let detailMsg = '';
    if (Array.isArray(data?.detail)) {
      detailMsg = data.detail
        .map((d) => (typeof d === 'string' ? d : d?.msg || d?.message || ''))
        .filter(Boolean)
        .join('；');
    } else if (typeof data?.detail === 'string') {
      detailMsg = data.detail;
    }
    const msg =
      data?.message ||
      detailMsg ||
      data?.error?.message ||
      `请求失败 (${res.status})`;
    const err = new Error(String(msg));
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

async function apiGetOptional(path) {
  try {
    return await apiFetch(path);
  } catch {
    return null;
  }
}

/* ================================
   Formatting & DOM Builders
   ================================ */
function clearChildren(el) {
  if (!el) return;
  while (el.firstChild) el.removeChild(el.firstChild);
}

function makeEl(tag, className = '', text = null) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== null && text !== undefined) el.textContent = String(text);
  return el;
}

function makeBadge(text, variant = 'neutral', mono = false) {
  return makeEl('span', `badge badge-${variant}${mono ? ' mono num' : ''}`, text);
}

function makeSvg(tag, attrs = {}) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    el.setAttribute(k, String(v));
  }
  return el;
}

function fmtNum(val, digits = 2, fallback = '--') {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return fallback;
  return Number(val).toFixed(digits);
}

function fmtRole(role) {
  if (role === 'maintainer') return '队长';
  if (role === 'contributor') return '队员';
  if (role === 'reader') return '观察员';
  return '队员';
}

function fmtTrack(track) {
  const key = String(track || '').toUpperCase();
  const map = {
    BASIC_ARCH: '基础架构',
    PARADIGM_SWAP: '范式重构',
    FRAMEWORK_OPT: '框架破顶',
    BLIND_SPOT: '盲区补全',
    MICRO_OPT: '微架构优化',
    ALGO_BREAKTHROUGH: '算法破顶',
    STAGE_3_5: '框架破顶',
    SEALED: '已封口',
    CALIBRATE: '基准校准',
  };
  return map[key] || track || '基础架构';
}

function fmtRelativeAge(iso) {
  if (!iso) return '--';
  const ts = new Date(iso).getTime();
  if (Number.isNaN(ts)) return '--';
  const diffSec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  if (diffSec < 60) return `${diffSec}s 前`;
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}m 前`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}h 前`;
  return `${Math.floor(diffSec / 86400)}d 前`;
}

function fmtCountdown(iso) {
  if (!iso) return '--';
  const ts = new Date(iso).getTime();
  if (Number.isNaN(ts)) return '--';
  const remainSec = Math.floor((ts - Date.now()) / 1000);
  if (remainSec <= 0) return '已到期';
  const mins = Math.floor(remainSec / 60);
  const secs = remainSec % 60;
  if (mins >= 60) {
    return `${Math.floor(mins / 60)}h${String(mins % 60).padStart(2, '0')}m`;
  }
  if (mins > 0) return `${mins}m`;
  return `${secs}s`;
}

function isLeaseExpiring(iso) {
  if (!iso) return false;
  const ts = new Date(iso).getTime();
  if (Number.isNaN(ts)) return false;
  return ts - Date.now() <= 5 * 60 * 1000;
}

function fmtDateTime(iso) {
  if (!iso) return '--';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  const p = (n) => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function fmtTimeShort(iso) {
  if (!iso) return '--:--';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '--:--';
  const p = (n) => String(n).padStart(2, '0');
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function fmtCookieDays(expiresAt) {
  if (!expiresAt) return { text: '未上报', days: null, warn: false, expired: false };
  const ts = new Date(expiresAt).getTime();
  if (Number.isNaN(ts)) return { text: '未上报', days: null, warn: false, expired: false };
  const days = (ts - Date.now()) / 86400000;
  if (days <= 0) return { text: '已过期', days: 0, warn: true, expired: true };
  return {
    text: `剩余 ${days.toFixed(1)} 天`,
    days,
    warn: days <= 2.0,
    expired: false,
  };
}

function decisionMeta(decision) {
  const d = String(decision || 'pending').toLowerCase();
  const exact = {
    promoted: { label: '已晋升主号', variant: 'emerald' },
    queued_main: { label: '排队冲榜', variant: 'cobalt' },
    queued_probe: { label: '排队探针', variant: 'cobalt' },
    gate_failed: { label: '门禁失败', variant: 'crimson' },
    probe_rejected: { label: '探针驳回', variant: 'crimson' },
    no_gain: { label: '无显著增益', variant: 'neutral' },
    needs_rebase: { label: '需重基线', variant: 'amber' },
    calibrate_bench: { label: '需校准基准', variant: 'amber' },
    rolled_back: { label: '已回滚', variant: 'amber' },
  };
  if (exact[d]) return exact[d];
  if (['promote_main', 'main_promoted'].includes(d)) {
    return { label: '已晋升主号', variant: 'emerald' };
  }
  if (['passed', 'accepted', 'pass', 'win', 'keep'].includes(d)) {
    return { label: '通过', variant: 'emerald' };
  }
  if (['running', 'evaluating', 'probing', 'queued'].includes(d)) {
    return { label: '运行中', variant: 'cobalt' };
  }
  if (['pending', 'calibrate', 'needs_review', 'canary'].includes(d)) {
    return { label: '待裁决', variant: 'amber' };
  }
  if (d === 'rollback') {
    return { label: '已回滚', variant: 'amber' };
  }
  if (['rejected', 'failed', 'blocked', 'error'].includes(d)) {
    return { label: d === 'rejected' ? '驳回' : '阻断/失败', variant: 'crimson' };
  }
  return { label: decision || '待定', variant: 'neutral' };
}

function bucketStatusMeta(status) {
  const s = String(status || 'OPEN').toUpperCase();
  if (s === 'SUFFICIENT') return { label: 'SUFFICIENT', variant: 'emerald' };
  if (s === 'SATURATED') return { label: 'SATURATED', variant: 'amber' };
  if (s === 'FLOOR_LOCKED') return { label: 'FLOOR_LOCKED', variant: 'crimson' };
  return { label: 'OPEN', variant: 'cobalt' };
}

function skillStatusMeta(status) {
  const s = String(status || '').toUpperCase();
  if (s === 'STABLE') return { label: 'STABLE', variant: 'emerald', dot: 'emerald' };
  if (s === 'CANARY') return { label: 'CANARY', variant: 'amber', dot: 'amber' };
  if (s === 'REVOKED') return { label: 'REVOKED', variant: 'crimson', dot: 'crimson' };
  return { label: '未发布', variant: 'neutral', dot: 'muted' };
}

/* ================================
   Confirmation Modal
   ================================ */
function askConfirm(title, message, onConfirm) {
  state.confirmHandler = onConfirm;
  if (byId('confirm-title')) byId('confirm-title').textContent = title;
  if (byId('confirm-message')) byId('confirm-message').textContent = message;
  if (byId('confirm-modal')) byId('confirm-modal').hidden = false;
}

function closeConfirm() {
  state.confirmHandler = null;
  if (byId('confirm-modal')) byId('confirm-modal').hidden = true;
}

/* ================================
   Auth & Workspace Boot
   ================================ */
async function bootSession() {
  const me = await apiFetch('/api/v1/auth/me');
  if (!me?.authenticated) {
    window.location.replace('/login');
    return false;
  }
  state.me = me;
  const workspaces = Array.isArray(me.workspaces) ? me.workspaces : [];
  const activeWs = me.active_workspace || workspaces[0] || null;
  state.activeWorkspace = activeWs;
  state.isCaptain = activeWs?.role === 'maintainer';

  // Multi-team stealth: plain text when <= 1 team, dropdown ONLY when > 1 team
  const staticTeam = byId('team-name-static');
  const switcher = byId('team-switcher');
  const teamLabel = (ws) => ws?.team_name || ws?.team_slug || '当前战队';

  if (workspaces.length <= 1) {
    if (staticTeam) {
      staticTeam.textContent = teamLabel(activeWs);
      staticTeam.hidden = false;
    }
    if (switcher) switcher.hidden = true;
  } else {
    if (staticTeam) staticTeam.hidden = true;
    if (switcher) {
      clearChildren(switcher);
      for (const ws of workspaces) {
        const opt = document.createElement('option');
        opt.value = `${ws.space_id}::${ws.team_id}`;
        opt.textContent = teamLabel(ws);
        if (
          activeWs &&
          String(ws.space_id) === String(activeWs.space_id) &&
          String(ws.team_id) === String(activeWs.team_id)
        ) {
          opt.selected = true;
        }
        switcher.appendChild(opt);
      }
      switcher.hidden = false;
    }
  }

  // User chip
  const displayName = me.user?.display_name || me.user?.username || '成员';
  if (byId('user-avatar')) byId('user-avatar').textContent = displayName.slice(0, 1).toUpperCase();
  if (byId('user-name')) byId('user-name').textContent = displayName;
  const roleBadge = byId('user-role-badge');
  if (roleBadge) {
    roleBadge.textContent = fmtRole(activeWs?.role);
    roleBadge.className = state.isCaptain ? 'badge badge-amber' : 'badge badge-cobalt';
  }

  // Captain-gated visibility
  if (byId('captain-invite-section')) byId('captain-invite-section').hidden = !state.isCaptain;
  if (byId('invites-list-wrap')) byId('invites-list-wrap').hidden = !state.isCaptain;
  if (byId('policy-captain-actions')) byId('policy-captain-actions').hidden = !state.isCaptain;
  if (byId('skills-captain-actions')) byId('skills-captain-actions').hidden = !state.isCaptain;
  if (byId('drawer-captain-controls')) byId('drawer-captain-controls').hidden = !state.isCaptain;

  const policyInputs = [
    'policy-auto-promote',
    'policy-min-gain',
    'policy-daily-reserve',
    'policy-large-ratio',
  ];
  for (const id of policyInputs) {
    const el = byId(id);
    if (el) el.disabled = !state.isCaptain;
  }

  return true;
}

/* ================================
   Tab Routing
   ================================ */
function resolveHashTab() {
  const raw = (window.location.hash || '').replace(/^#/, '').trim().toLowerCase();
  return TABS.has(raw) ? raw : 'progress';
}

function activateTab(tabName, updateHash = true) {
  const tab = TABS.has(tabName) ? tabName : 'progress';
  state.activeTab = tab;

  if (updateHash && window.location.hash !== `#${tab}`) {
    window.history.replaceState(null, '', `#${tab}`);
  }

  for (const name of TABS) {
    const btn = byId(`tab-btn-${name}`);
    const panel = byId(`panel-${name}`);
    const active = name === tab;
    if (btn) {
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
    }
    if (panel) panel.hidden = !active;
  }
  document.querySelectorAll('.mobile-nav-item[data-tab]').forEach((btn) => {
    const active = btn.dataset.tab === tab;
    btn.classList.toggle('is-active', active);
    btn.setAttribute('aria-current', active ? 'page' : 'false');
  });

  if (tab === 'progress') loadProgressTab();
  else if (tab === 'compute') loadComputeTab();
  else if (tab === 'commander') commanderApi?.loadCommanderTab();
  else if (tab === 'team') loadTeamTab();
}

/* ================================
   Tab 1: 冲榜进度
   ================================ */
function normalizeOpsList(raw) {
  if (!raw) return [];
  if (Array.isArray(raw)) return raw;
  if (Array.isArray(raw.ops)) return raw.ops;
  if (Array.isArray(raw.items)) return raw.items;
  return [];
}

function isSealedOp(op) {
  if (op.sealed === true || op.is_sealed === true) return true;
  if (typeof op.online_rank === 'number' && op.online_rank > 0 && op.online_rank <= 5) return true;
  if (Array.isArray(op.buckets) && op.buckets.length > 0) {
    return op.buckets.every((b) => ['SUFFICIENT', 'SATURATED'].includes(String(b.status || '').toUpperCase()));
  }
  return false;
}

function renderKpiStrip(overview) {
  const kpi = overview?.kpis || overview?.summary || overview || {};

  // 1. Overall rank & gap to top 10
  const rank = kpi.team_rank ?? kpi.overall_rank ?? kpi.rank ?? null;
  const gapTop10 = kpi.gap_to_top10 ?? kpi.top10_gap ?? kpi.score_gap_top10 ?? null;
  const boardTeam = String(kpi.board_team_name || '').trim();
  state.boardTeamName = boardTeam;
  if (byId('kpi-rank')) {
    byId('kpi-rank').textContent = rank !== null && rank !== undefined ? `#${rank}` : '--';
  }
  if (byId('kpi-gap')) {
    if (gapTop10 !== null && gapTop10 !== undefined) {
      const n = Number(gapTop10);
      byId('kpi-gap').textContent = n <= 0 ? '已进前10' : `距前10 差 ${n.toFixed(2)} 分`;
    } else if (!boardTeam) {
      byId('kpi-gap').textContent = '未绑定榜单队名';
    } else {
      byId('kpi-gap').textContent = `榜单：${boardTeam}`;
    }
  }
  const boardBtn = byId('btn-kpi-board-action');
  if (boardBtn) {
    if (boardTeam) {
      boardBtn.textContent = '同步榜单';
      boardBtn.hidden = false;
    } else if (state.isCaptain) {
      boardBtn.textContent = '绑定队名';
      boardBtn.hidden = false;
    } else {
      boardBtn.hidden = true;
    }
  }

  // V2 Titanium Hero: Top-10 sprint arc + live 10-op score sparkline
  const rankArc = byId('hero-rank-arc');
  const rankPctEl = byId('hero-rank-pct');
  const arcLen = 216;
  if (rank !== null && rank !== undefined && Number.isFinite(Number(rank)) && Number(rank) > 0) {
    const r = Number(rank);
    const pct = r <= 10 ? 100 : Math.max(8, Math.min(96, Math.round(100 * (1 - (r - 10) / 50))));
    if (rankArc) rankArc.setAttribute('stroke-dashoffset', (arcLen * (1 - pct / 100)).toFixed(1));
    if (rankPctEl) rankPctEl.textContent = `${pct}%`;
  } else {
    if (rankArc) rankArc.setAttribute('stroke-dashoffset', String(arcLen));
    if (rankPctEl) rankPctEl.textContent = '--';
  }

  const sparkLine = byId('hero-spark-line');
  const sparkArea = byId('hero-spark-area');
  if (sparkLine && sparkArea) {
    const scores = [...(state.ops || [])]
      .sort((a, b) => String(a.op_slug || '').localeCompare(String(b.op_slug || '')))
      .map((op) => Number(op.main_best_score))
      .filter((v) => Number.isFinite(v) && v >= 0);
    if (scores.length >= 2) {
      const w = 420;
      const h = 56;
      const padY = 8;
      const minV = Math.max(0, Math.min(...scores) - 8);
      const maxV = Math.min(100, Math.max(...scores) + 8);
      const span = Math.max(10, maxV - minV);
      const pts = scores.map((val, i) => {
        const x = (i / (scores.length - 1)) * w;
        const y = h - padY - ((val - minV) / span) * (h - padY * 2);
        return [Number(x.toFixed(1)), Number(y.toFixed(1))];
      });
      let lineD = `M${pts[0][0]},${pts[0][1]}`;
      for (let i = 1; i < pts.length; i += 1) {
        const [x0, y0] = pts[i - 1];
        const [x1, y1] = pts[i];
        const cx = ((x0 + x1) / 2).toFixed(1);
        lineD += ` C${cx},${y0} ${cx},${y1} ${x1},${y1}`;
      }
      sparkLine.setAttribute('d', lineD);
      sparkArea.setAttribute('d', `${lineD} L${w},${h} L0,${h} Z`);
    } else {
      sparkLine.setAttribute('d', 'M0,40 L420,40');
      sparkArea.setAttribute('d', 'M0,56 L420,56 Z');
    }
  }

  // 2. Online agents (MCP connected + active bucket leases + recent runners)
  const leaseAgents = new Set();
  for (const op of state.ops) {
    for (const lease of op.active_leases || op.leases || []) {
      if (lease.holder_agent_id || lease.holder_name) {
        leaseAgents.add(lease.holder_agent_id || lease.holder_name);
      }
    }
  }
  const connectedList = Array.isArray(overview?.connected_agents)
    ? overview.connected_agents
    : state.connectedAgents || [];
  const mcpCount = kpi.mcp_connected_agents ?? connectedList.length;
  const leasedCount = kpi.leased_agents ?? leaseAgents.size;
  const onlineAgents = kpi.online_agents ?? kpi.active_agents ?? Math.max(mcpCount, leasedCount);
  if (byId('kpi-agents')) byId('kpi-agents').textContent = String(onlineAgents);
  const agentsSub = byId('kpi-agents-sub');
  if (agentsSub) {
    if (mcpCount > 0) {
      agentsSub.textContent = `MCP ${mcpCount} 在线 · ${leasedCount} 认领中`;
    } else {
      agentsSub.textContent = leasedCount > 0 ? `${leasedCount} 活跃认领中` : '等待 MCP 接入';
    }
    if (connectedList.length > 0) {
      agentsSub.title = connectedList
        .map((a) => `${a.owner_name || '队员'} (${a.user_agent || 'MCP'})`)
        .join(' / ');
    } else {
      agentsSub.removeAttribute('title');
    }
  }

  // 3. Active NPUs
  const nodes = state.nodes || [];
  const totalNpu = kpi.total_npus ?? kpi.npu_total ?? nodes.length;
  const activeNpu =
    kpi.active_npus ??
    kpi.npu_active ??
    nodes.filter((n) => n.status === 'online' || n.status === 'busy').length;
  if (byId('kpi-npu')) byId('kpi-npu').textContent = `${activeNpu} / ${totalNpu}`;
  const npuDot = byId('kpi-npu-dot');
  if (npuDot) {
    npuDot.className =
      activeNpu > 0 ? 'dot dot-emerald' : totalNpu > 0 ? 'dot dot-amber' : 'dot dot-muted';
  }
  const dieStrip = byId('kpi-npu-die-strip');
  if (dieStrip) {
    clearChildren(dieStrip);
    const list = nodes.length > 0 ? nodes.slice(0, 8) : Array.from({ length: 8 }, () => null);
    list.forEach((nd, idx) => {
      const tile = document.createElement('span');
      let cls = 'npu-die-tile is-offline';
      let title = '离线';
      let dieLabel = `D${idx}`;
      if (nd) {
        const nameMatch = String(nd.name || '').match(/(\d+)\s*$/);
        if (nameMatch) dieLabel = `D${nameMatch[1]}`;
        const st = String(nd.status || 'offline').toLowerCase();
        const pz = Boolean(nd.paused || nd.soc_info?.paused);
        const eb = Boolean(nd.external_busy) && st === 'online';
        if (pz) {
          cls = 'npu-die-tile is-paused';
          title = `${nd.name} · 暂停接单`;
        } else if (st === 'busy') {
          cls = 'npu-die-tile is-busy';
          title = `${nd.name} · 独占运行中`;
        } else if (eb) {
          cls = 'npu-die-tile is-ext';
          title = `${nd.name} · 外部占用 (${fmtNum(nd.health?.aicore_pct ?? 0, 0)}%)`;
        } else if (st === 'online') {
          cls = 'npu-die-tile is-idle';
          title = `${nd.name} · 空闲`;
        } else {
          title = `${nd.name} · 离线`;
        }
      }
      tile.className = cls;
      tile.title = title;
      tile.textContent = dieLabel;
      dieStrip.appendChild(tile);
    });
  }

  // 4. Main judge quota
  const mainSub = state.judge?.main || state.judge?.main_submitter || null;
  const used = kpi.main_daily_used ?? mainSub?.daily_used ?? 0;
  const limit = kpi.main_daily_limit ?? mainSub?.daily_limit ?? 50;
  const remain = Math.max(0, Number(limit) - Number(used));
  const safeLimit = Math.max(1, Number(limit));
  const remainRatio = Math.max(0, Math.min(1, remain / safeLimit));
  if (byId('kpi-quota')) byId('kpi-quota').textContent = `${used} / ${limit}`;
  if (byId('kpi-quota-sub')) {
    byId('kpi-quota-sub').textContent = remain > 0 ? `剩余 ${remain} · 6条件就绪` : '今日配额已用尽';
  }
  const quotaDot = byId('kpi-quota-dot');
  const quotaArc = byId('hero-quota-arc');
  const quotaColor =
    remain === 0
      ? 'var(--crimson)'
      : remain <= 5 || Number(used) / safeLimit >= 0.8
        ? 'var(--amber)'
        : 'var(--emerald)';
  if (quotaArc) {
    const qCirc = 138.2;
    quotaArc.setAttribute('stroke-dashoffset', (qCirc * (1 - remainRatio)).toFixed(1));
    quotaArc.style.stroke = quotaColor;
  }
  if (quotaDot) {
    quotaDot.className =
      remain === 0
        ? 'dot dot-crimson'
        : remain <= 5 || Number(used) / safeLimit >= 0.8
          ? 'dot dot-amber'
          : 'dot dot-emerald';
  }

  // 5. Skill version & status lamp
  const currentRel = state.skills?.current_release || state.skills?.latest_release || state.skills?.release || null;
  const ver = kpi.skill_release_seq ?? kpi.skill_version ?? currentRel?.release_seq ?? 0;
  const skStatus = kpi.skill_status ?? currentRel?.status ?? '';
  const meta = skillStatusMeta(skStatus);
  if (byId('kpi-skill-ver')) byId('kpi-skill-ver').textContent = `v${ver}`;
  const statusEl = byId('kpi-skill-status');
  if (statusEl) {
    statusEl.textContent = meta.label;
    statusEl.className = `badge badge-${meta.variant}`;
  }
  const skDot = byId('kpi-skill-dot');
  if (skDot) skDot.className = `dot dot-${meta.dot}`;
}

function buildOpCard(op) {
  const btn = document.createElement('button');
  btn.type = 'button';
  const locked = Boolean(op.rollback_locked ?? op.config?.rollback_locked);
  const benchMode = String(op.bench_mode || 'NORMAL').toUpperCase();
  const isCalibrate = benchMode !== 'NORMAL';
  btn.className = `op-card${locked ? ' is-locked' : isCalibrate ? ' is-calibrate' : ''}`;
  btn.addEventListener('click', () => openOpDrawer(op.op_slug));

  // Top row: Name + Difficulty + rev
  const top = makeEl('div', 'op-card-top');
  const nameWrap = makeEl('div', 'op-name-wrap');
  nameWrap.append(
    makeEl('span', 'op-name', op.display_name || op.op_slug),
    makeBadge(`×${op.difficulty_weight ?? 1}`, 'neutral', true)
  );
  const rightTop = makeEl('div', 'op-name-wrap');
  if (locked) {
    rightTop.appendChild(makeBadge('回滚保护锁', 'crimson'));
  }
  rightTop.appendChild(makeEl('span', 'op-rev mono num', `rev#${op.base_rev ?? 0}`));
  top.append(nameWrap, rightTop);

  // Metrics row: Rank / Score / Gap
  const metrics = makeEl('div', 'op-metrics-row');
  const mRank = makeEl('div', 'op-metric');
  mRank.append(
    makeEl('span', 'op-metric-label', '线上排名'),
    makeEl('span', 'op-metric-val mono num', op.online_rank ? `#${op.online_rank}` : '--')
  );

  const mScore = makeEl('div', 'op-metric');
  mScore.append(
    makeEl('span', 'op-metric-label', '主号最高分'),
    makeEl('span', 'op-metric-val mono num', fmtNum(op.main_best_score, 2))
  );

  const leaderRef = op.leader_score_clean ?? op.leader_score ?? op.target_cutoff;
  const gapVal =
    op.score_gap ??
    (leaderRef !== null && leaderRef !== undefined && op.main_best_score !== null && op.main_best_score !== undefined
      ? Number(leaderRef) - Number(op.main_best_score)
      : null);
  const mGap = makeEl('div', 'op-metric');
  mGap.append(
    makeEl('span', 'op-metric-label', '距榜首差'),
    makeEl('span', 'op-metric-val mono num', gapVal !== null ? `${gapVal > 0 ? '+' : ''}${fmtNum(gapVal, 2)}` : '--')
  );
  metrics.append(mRank, mScore, mGap);

  // Tags row: route track + correlation pill + ROI
  const tags = makeEl('div', 'op-tags-row');
  tags.appendChild(makeBadge(fmtTrack(op.route_track), 'cobalt'));

  const rho = op.corr_rho;
  const corrBadge = makeEl('span', 'badge mono num');
  const corrDot = makeEl('span', 'dot');
  const corrText = document.createElement('span');
  if (isCalibrate || (rho !== null && rho !== undefined && Number(rho) < 0.3)) {
    corrBadge.classList.add('badge-crimson');
    corrDot.classList.add('dot-crimson');
    corrText.textContent = rho !== null && rho !== undefined ? `需校准 ρ=${fmtNum(rho, 2)}` : '需校准';
  } else if (rho !== null && rho !== undefined && Number(rho) >= 0.5) {
    corrBadge.classList.add('badge-emerald');
    corrDot.classList.add('dot-emerald');
    corrText.textContent = `ρ=${fmtNum(rho, 2)}`;
  } else if (rho !== null && rho !== undefined) {
    corrBadge.classList.add('badge-amber');
    corrDot.classList.add('dot-amber');
    corrText.textContent = `ρ=${fmtNum(rho, 2)}`;
  } else {
    corrBadge.classList.add('badge-neutral');
    corrDot.classList.add('dot-muted');
    corrText.textContent = '未标定';
  }
  corrBadge.append(corrDot, corrText);
  tags.appendChild(corrBadge);

  if (op.estimated_roi !== null && op.estimated_roi !== undefined) {
    tags.appendChild(makeBadge(`ROI ${fmtNum(op.estimated_roi, 1)}`, 'neutral', true));
  }

  btn.append(top, metrics, tags);

  // Active bucket lease pills
  const leases = op.active_leases || op.leases || [];
  if (leases.length > 0) {
    const leaseRow = makeEl('div', 'op-leases-row');
    for (const lease of leases) {
      const holder = lease.holder_name || lease.holder_agent_id || 'Agent';
      const bucket = lease.bucket_key || lease.size_band || 'bucket';
      const hasExpires = Boolean(lease.expires_at);
      const expiring = hasExpires
        ? isLeaseExpiring(lease.expires_at)
        : lease.remaining_minutes != null && Number(lease.remaining_minutes) <= 5;
      const countdown = hasExpires
        ? fmtCountdown(lease.expires_at)
        : lease.remaining_minutes != null
          ? `${Math.round(Number(lease.remaining_minutes))}m`
          : '--';
      const pill = makeEl('span', `lease-pill mono num${expiring ? ' is-expiring' : ''}`);
      pill.dataset.leaseExpires = lease.expires_at || '';
      pill.dataset.leasePrefix = `${holder}: ${bucket}`;
      pill.textContent = `${holder}: ${bucket} [${countdown}]`;
      leaseRow.appendChild(pill);
    }
    btn.appendChild(leaseRow);
  }

  return btn;
}

function opNumberOrder(op) {
  const slug = String(op?.op_slug || '');
  const m = /^(\d+)-/.exec(slug);
  return m ? Number(m[1]) : 9999;
}

function sortOpsByNumber(ops) {
  return [...(ops || [])].sort((a, b) => {
    const na = opNumberOrder(a);
    const nb = opNumberOrder(b);
    if (na !== nb) return na - nb;
    return String(a?.op_slug || '').localeCompare(String(b?.op_slug || ''));
  });
}

function renderOpsMatrix() {
  const activeGrid = byId('ops-active-matrix');
  const sealedWrap = byId('ops-sealed-wrap');
  const sealedGrid = byId('ops-sealed-matrix');
  const emptyEl = byId('ops-empty');

  clearChildren(activeGrid);
  clearChildren(sealedGrid);

  const sorted = sortOpsByNumber(state.ops);

  if (sorted.length === 0) {
    if (emptyEl) emptyEl.hidden = false;
    if (sealedWrap) sealedWrap.hidden = true;
    return;
  }
  if (emptyEl) emptyEl.hidden = true;
  if (sealedWrap) sealedWrap.hidden = true;

  for (const op of sorted) {
    activeGrid?.appendChild(buildOpCard(op));
  }
}

function syncOpDropdowns() {
  const runFilter = byId('filter-run-op');
  const policySelect = byId('policy-op-select');
  const orderedOps = sortOpsByNumber(state.ops);

  if (runFilter) {
    const prev = runFilter.value;
    clearChildren(runFilter);
    const allOpt = document.createElement('option');
    allOpt.value = '';
    allOpt.textContent = '全部题目';
    runFilter.appendChild(allOpt);
    for (const op of orderedOps) {
      const opt = document.createElement('option');
      opt.value = op.op_slug;
      opt.textContent = `${op.op_slug} · ${op.display_name || op.op_slug}`;
      if (op.op_slug === prev) opt.selected = true;
      runFilter.appendChild(opt);
    }
  }

  if (policySelect) {
    const prev = policySelect.value;
    clearChildren(policySelect);
    for (const op of orderedOps) {
      const opt = document.createElement('option');
      opt.value = op.op_slug;
      opt.textContent = `${op.op_slug} · ${op.display_name || op.op_slug}`;
      if (op.op_slug === prev) opt.selected = true;
      policySelect.appendChild(opt);
    }
    if (policySelect.value) {
      populatePolicyForm(policySelect.value);
    }
  }
}

async function loadProgressTab() {
  const [overview, nodesRes, judgeRes, skillsRes] = await Promise.all([
    apiGetOptional('/api/v1/workflow/overview'),
    apiGetOptional('/api/v1/compute/nodes'),
    apiGetOptional('/api/v1/judge/status'),
    apiGetOptional('/api/v1/skills/status'),
  ]);

  const ops = normalizeOpsList(overview);
  state.ops = ops;
  if (Array.isArray(overview?.connected_agents)) {
    state.connectedAgents = overview.connected_agents;
  }
  for (const op of ops) {
    state.opConfigMap.set(op.op_slug, op);
  }

  if (nodesRes) {
    state.nodes = Array.isArray(nodesRes) ? nodesRes : nodesRes.items || nodesRes.nodes || [];
    state.queuedJobs = Array.isArray(nodesRes?.queued_jobs) ? nodesRes.queued_jobs : [];
  }
  if (judgeRes) state.judge = judgeRes;
  if (skillsRes) state.skills = skillsRes;

  renderKpiStrip(overview);
  renderOpsMatrix();
  syncOpDropdowns();

  // Seed feed if empty
  const seedEvents = overview?.recent_events || overview?.events || null;
  if (Array.isArray(seedEvents) && seedEvents.length > 0) {
    ingestEvents(seedEvents);
  } else if (state.events.length === 0) {
    const evRes = await apiGetOptional('/api/v1/command-center/events?limit=40');
    const items = Array.isArray(evRes) ? evRes : evRes?.items || evRes?.events || [];
    if (items.length > 0) ingestEvents(items);
  }
}

/* ================================
   Live Activity Feed (SSE)
   ================================ */
function setSseIndicator(status) {
  const dot = byId('sse-dot');
  const label = byId('sse-label');
  if (!dot || !label) return;
  if (status === 'connected') {
    dot.className = 'dot dot-emerald';
    label.textContent = '实时连接';
  } else if (status === 'reconnecting') {
    dot.className = 'dot dot-amber';
    label.textContent = '重连中';
  } else {
    dot.className = 'dot dot-crimson';
    label.textContent = '已断开';
  }
}

let sseRefreshTimer = null;
function scheduleLiveTabRefresh(events) {
  if (!Array.isArray(events) || events.length === 0) return;
  const kinds = events.map((e) => String(e?.kind || '').toLowerCase());
  const shouldRefreshCommander =
    state.activeTab === 'commander' &&
    kinds.some(
      (k) =>
        k.startsWith('commander.') ||
        k.startsWith('probe.') ||
        k.startsWith('judge.') ||
        k.startsWith('lease.') ||
        k.startsWith('run.') ||
        k.startsWith('eval.') ||
        k.startsWith('bench.') ||
        k === 'op.promoted' ||
        k === 'op.halted' ||
        k === 'op.rebase_required'
    );
  const shouldRefreshCompute =
    state.activeTab === 'compute' &&
    kinds.some((k) => k.startsWith('node.') || k.startsWith('eval.') || k.startsWith('judge.'));
  const shouldRefreshProgress =
    state.activeTab === 'progress' &&
    kinds.some((k) => k.startsWith('board.') || k.startsWith('op.') || k.startsWith('run.') || k.startsWith('judge.'));
  if (!shouldRefreshCommander && !shouldRefreshCompute && !shouldRefreshProgress) return;
  if (sseRefreshTimer) window.clearTimeout(sseRefreshTimer);
  sseRefreshTimer = window.setTimeout(() => {
    sseRefreshTimer = null;
    if (shouldRefreshCommander) commanderApi?.loadCommanderTab({ refreshDossier: false });
    else if (shouldRefreshCompute) loadComputeTab();
    else if (shouldRefreshProgress) loadProgressTab();
  }, 1500);
}

function ingestEvents(items, prepend = false) {
  let changed = false;
  const fresh = [];
  for (const ev of items) {
    if (!ev || typeof ev !== 'object') continue;
    const key = String(ev.id || `${ev.created_at || ''}-${ev.kind || ''}-${ev.summary || ''}`);
    if (state.eventIds.has(key)) continue;
    state.eventIds.add(key);
    if (prepend) state.events.unshift(ev);
    else state.events.push(ev);
    fresh.push(ev);
    changed = true;
  }
  if (changed) {
    state.events.sort(
      (a, b) => new Date(b.created_at || 0).getTime() - new Date(a.created_at || 0).getTime()
    );
    if (state.events.length > 80) state.events.length = 80;
    renderActivityFeed();
    if (prepend && fresh.length > 0) {
      scheduleLiveTabRefresh(fresh);
    }
  }
}

const ACTOR_NAME_MAP = {
  system: '系统',
  board_sync: '榜单同步',
  skill_engine: 'Skill 引擎',
  judge_arbiter: '提测仲裁',
  compute: '算力调度',
  captain: '队长',
  member: '队员',
  maintainer: '队长',
  contributor: '队员',
};

function fmtActorName(name) {
  const raw = String(name || '').trim();
  if (!raw) return '系统';
  const mapped = ACTOR_NAME_MAP[raw.toLowerCase()];
  return mapped || raw;
}

const EVENT_KIND_MAP = {
  'board.synced': '榜单同步',
  'board.team_bound': '队名绑定',
  'lease.claimed': '任务认领',
  'lease.progress': '进度播报',
  'lease.released': '释放认领',
  'lease.expired': '认领超时',
  'run.submitted': '提交实验',
  'run.needs_rebase': '需重基线',
  'eval.passed': '验证通过',
  'eval.failed': '门禁失败',
  'eval.no_gain': '无显著增益',
  'eval.veto': '验证驳回',
  'eval.ab_verify_completed': 'A/B 验证',
  'node.registered': '节点上线',
  'node.offline': '节点离线',
  'bucket.sealed_sufficient': '分桶达标',
  'bucket.floor_locked': '下限锁定',
  'bucket.level_escalated': '层级升级',
  'bucket.saturated': '分桶饱和',
  'op.promoted': '主号晋升',
  'op.rebase_required': '需重基线',
  'op.halted': '等待人工',
  'op.config_updated': '策略更新',
  'op.rollback_unlocked': '解锁保护',
  'snapshot.baseline_created': '基线更新',
  'bench.calibrated': '基准校准',
  'bench.calibration_required': '需校准基准',
  'strategy.blacklisted': '策略拉黑',
  'judge.cookie_expiring': 'Cookie 预警',
  'judge.submitter_registered': '提测端上线',
  'judge.submitter_offline': '提测端离线',
  'judge.submission_requeued': '提测重试',
  'judge.promote_canceled_stale': '取消过期冲榜',
  'judge.dispatch_error': '提测异常',
  'judge.probe_attempt_reported': '探针回传',
  'judge.auto_promote_queued': '入队冲榜',
  'judge.probe_passed_manual': '待手动晋升',
  'judge.probe_rejected': '探针驳回',
  'judge.auto_rollback_triggered': '自动回滚',
  'judge.main_no_gain': '主号无增益',
  'judge.rollback_completed': '回滚完成',
  'judge.local_submission_reported': '本地回传',
  'judge.manual_rollback_queued': '手动回滚',
  'skill.released': 'Skill 发布',
  'skill.canary_promoted': '规则晋升',
  'skill.canary_rolled_back': '灰度回滚',
  'skill.rule_demoted': '规则降级',
  'skill.conflict_ab_queued': '冲突仲裁',
  'skill.ab_resolved': '仲裁完成',
  'skill.stale_rules_demoted': '过期规则降级',
  'skill.rolled_back': 'Skill 回滚',
  'skill.llm_proposed': 'AI 提炼 Skill 提案',
  'skill.rule_approved': '批准 Skill 规则',
  'skill.rule_rejected': '驳回 Skill 规则',
  'commander.provider_saved': '模型接口更新',
  'commander.profile_saved': '总指挥策略更新',
  'commander.ticket_opened': '督察异常开单',
  'commander.directive_issued': '总指挥下发指令',
  'commander.directive_updated': '指令状态变更',
  'commander.directive_auto_fulfilled': '指令自动完成',
  'commander.dossier_updated': '单题档案更新',
  'probe.reserved': '探针防重预约',
  'probe.completed': '探针回流沉淀',
  'probe.fact_created': '新增探针事实',
  'probe.fact_added': '新增探针事实',
  'probe.fact_updated': '探针事实更新',
  'agent.mcp_connected': 'Agent 接入',
};

const EVENT_KIND_PREFIX_MAP = {
  agent: 'Agent 动态',
  board: '榜单更新',
  skill: '知识库动态',
  judge: '提测动态',
  node: '节点动态',
  eval: '评测动态',
  lease: '任务动态',
  bucket: '分桶动态',
  op: '题目动态',
  run: '实验动态',
  snapshot: '基线动态',
  bench: '基准动态',
  strategy: '策略动态',
  commander: '总指挥动态',
  probe: '探针动态',
};

function fmtEventKind(kind) {
  const raw = String(kind || '').trim().toLowerCase();
  if (!raw) return '状态更新';
  if (EVENT_KIND_MAP[raw]) return EVENT_KIND_MAP[raw];
  const prefix = raw.split('.')[0];
  return EVENT_KIND_PREFIX_MAP[prefix] || '状态更新';
}

const LEGACY_SUMMARY_RULES = [
  [
    /^Synced leaderboard for (\d+) operator\(s\)/i,
    (m) => `已同步 ${m[1]} 道算子的线上榜单数据`,
  ],
  [
    /^Published skill overlay release (?:#|v)(\d+)\s*\(([^)]+)\)\s*with (\d+) active\/canary rule\(s\) and (\d+) revoked\.?$/i,
    (m) => {
      const statusZh = String(m[2]).toUpperCase() === 'CANARY' ? '灰度' : '稳定';
      return `已发布 Skill 规则包 v${m[1]}（${statusZh}）：${m[3]} 条生效/灰度规则，${m[4]} 条已撤销`;
    },
  ],
  [
    /^Rolled back skill overlay to release (?:#|v)(\d+)\s*\(published monotonic STABLE release (?:#|v)(\d+)\)\.?$/i,
    (m) => `已将 Skill 规则包回滚至 v${m[1]}（并发布新稳定版 v${m[2]}）`,
  ],
  [
    /^Candidate rule '([^']+)' conflicts with '([^']+)'; queued A\/B verification job ([^.]+)\.?$/i,
    (m) => `候选规则「${m[1]}」与现行规则「${m[2]}」存在范围冲突，已入队 A/B 仲裁任务 ${m[3]}`,
  ],
  [
    /^Rule '([^']+)' decayed and demoted \(([^)]+)\)\.?$/i,
    (m) => `规则「${m[1]}」失败率超阈值（${m[2]}），已自动衰减降级`,
  ],
  [
    /^Rule '([^']+)' evicted by (\d+)-rule cap \(utility=([^)]+)\)\.?$/i,
    (m) => `规则「${m[1]}」触发 ${m[2]} 条上限淘汰（效用分 ${m[3]}），已自动降级`,
  ],
  [
    /^Canary rule '([^']+)' auto-rejected and rolled back \(([^)]+)\)\.?$/i,
    (m) => `灰度规则「${m[1]}」验证未通过，已自动驳回并回滚（${m[2]}）`,
  ],
  [
    /^Canary rule '([^']+)' passed (\d+) runs \(fails=(\d+)\) and promoted to ACTIVE\.?$/i,
    (m) => `灰度规则「${m[1]}」通过 ${m[2]} 次验证（失败 ${m[3]} 次），已正式晋升生效`,
  ],
  [
    /^Resolved A\/B conflict job ([^:]+): winner=([^,]+), loser=([^.]+)\.?$/i,
    (m) => `已完成 A/B 冲突仲裁任务 ${m[1]}：胜出 ${m[2]}，淘汰 ${m[3]}`,
  ],
  [
    /^Demoted (\d+) stale-scope rule\(s\) for cann=([^,]+), soc=([^.]+)\.?$/i,
    (m) => `已降级 ${m[1]} 条环境过期规则（CANN=${m[2]}，SoC=${m[3]}）`,
  ],
  [
    /^NPU node '([^']+)' went offline \(>(\d+)s stale\);\s*requeued (\d+) job\(s\)$/i,
    (m) => `NPU 节点「${m[1]}」心跳超时（>${m[2]}s）已离线，已重排 ${m[3]} 个评测任务`,
  ],
  [
    /^NPU node '([^']+)' went offline \(([^)]+)\);\s*requeued (\d+) job\(s\)$/i,
    (m) => `NPU 节点「${m[1]}」已离线（${m[2]}），已重排 ${m[3]} 个评测任务`,
  ],
  [
    /^NPU node '([^']+)' \(([^)]+)\) online$/i,
    (m) => `NPU 节点「${m[1]}」已上线（${m[2]}）`,
  ],
  [
    /^Reaped (\d+) expired bucket lease\(s\):\s*(.+)$/i,
    (m) => `已回收 ${m[1]} 条超时分桶认领：${m[2]}`,
  ],
  [
    /^(.+?) claimed ([^/]+)\/([^\s]+) \(([^)]+)\)$/i,
    (m) => `${fmtActorName(m[1])} 认领了 ${m[2]}/${m[3]}（${m[4]}）`,
  ],
  [
    /^Released bucket lease on ([^:]+)(?::\s*(.+))?$/i,
    (m) => `已释放 ${m[1]} 的分桶认领${m[2] ? `：${m[2]}` : ''}`,
  ],
  [
    /^(.+?) submitted candidate rev (\d+) on ([^/]+)\/([^\s]+) \(([^)]+)\)$/i,
    (m) => `${fmtActorName(m[1])} 提交了 ${m[3]}/${m[4]} 候选版本 rev#${m[2]}（${m[5]}）`,
  ],
  [
    /^Candidate on ([^\s]+) rejected for rebase:\s*(.+)$/i,
    (m) => `${m[1]} 候选改动因基线过期需重基线（${m[2]}）`,
  ],
  [
    /^Eval passed on ([^\s]+) \(local_proxy=([^)]+)\);\s*queued (\d+) probe attempt\(s\)$/i,
    (m) => `${m[1]} 本地评测通过（代理分 ${m[2]}），已入队 ${m[3]} 次探针复验`,
  ],
  [
    /^Eval gate failed on ([^\s]+) \(run ([^)]+)\):\s*(.+)$/i,
    (m) => `${m[1]} 本地门禁未通过：${m[3]}`,
  ],
  [
    /^Eval passed gates but no gain on ([^\s]+) \(local_proxy=([^)]+)\)$/i,
    (m) => `${m[1]} 门禁通过但暂无显著增益（代理分 ${m[2]}）`,
  ],
  [
    /^A\/B skill verification job ([^\s]+) finished with status '([^']+)'$/i,
    (m) => `A/B 规则验证任务 ${m[1]} 已结束（状态：${m[2]}）`,
  ],
  [
    /^Auto-sealed LARGE bucket ([^/]+)\/([^\s]+) as SUFFICIENT \(([^)]+)\)$/i,
    (m) => `大 Shape 桶 ${m[1]}/${m[2]} 已达标自动封口（${m[3]}）`,
  ],
  [
    /^Bucket ([^/]+)\/([^\s]+) marked FLOOR_LOCKED$/i,
    (m) => `分桶 ${m[1]}/${m[2]} 已标记为下限锁定`,
  ],
  [
    /^Bucket ([^/]+)\/([^\s]+) escalated ([^\s]+) -> ([^\s]+) after (\d+) failures$/i,
    (m) => `分桶 ${m[1]}/${m[2]} 连续失败 ${m[5]} 次，已从 ${m[3]} 升级至 ${m[4]}`,
  ],
  [
    /^Bucket ([^/]+)\/([^\s]+) marked SATURATED at L4$/i,
    (m) => `分桶 ${m[1]}/${m[2]} 在 L4 已达饱和`,
  ],
  [
    /^Main judge promoted ([^\s]+) to rev (\d+):\s*([^\s]+) -> ([^\s]+)$/i,
    (m) => `主号冲榜成功！${m[1]} 晋升至 rev#${m[2]}（${m[3]} → ${m[4]}）`,
  ],
  [
    /^Rebase required on ([^\s]+) -> rev (\d+) \((\d+) active lease\(s\) on older rev\)$/i,
    (m) => `${m[1]} 基线已更新至 rev#${m[2]}，${m[3]} 条在途认领需重基线`,
  ],
  [
    /^AUTO-ROLLBACK triggered on ([^\s]+):\s*(.+)$/i,
    (m) => `${m[1]} 触发主号自动回滚并加锁（${m[2]}）`,
  ],
  [
    /^Main judge Pass without gain on ([^\s]+):\s*(.+)$/i,
    (m) => `${m[1]} 主号评测通过但未超当前最高分（${m[2]}）`,
  ],
  [
    /^Rollback submission on ([^\s]+) completed:\s*(.+)$/i,
    (m) => `${m[1]} 主号回滚提测已完成（${m[2]}）`,
  ],
  [
    /^Probe median ([^\s]+) passed all 6 gates on ([^;]+);\s*queued promote_main$/i,
    (m) => `${m[2]} 探针中位分 ${m[1]} 通过全部 6 道门禁，已入队主号冲榜`,
  ],
  [
    /^Probe attempt (\d+)\/(\d+) for ([^:]+):\s*([^\s]+) \(score=([^)]+)\)$/i,
    (m) => `${m[3]} 探针复验 ${m[1]}/${m[2]} 回传：${m[4]}（分数 ${m[5]}）`,
  ],
  [
    /^Probe gained \(([^)]+)\) on ([^\s]+) but auto-promote paused:\s*(.+)$/i,
    (m) => `${m[2]} 探针已达标（${m[1]}），等待放行冲榜（${m[3]}）`,
  ],
  [
    /^Probe rejected on ([^\s]+) \(([^)]+)\):\s*(.+)$/i,
    (m) => `${m[1]} 探针复验被驳回（${m[2]}）：${m[3]}`,
  ],
  [
    /^Judge submitter '([^']+)' \(([^)]+)\) registered$/i,
    (m) => `本地提测端「${m[1]}」（${m[2] === 'main' ? '主号' : '探针'}）已上线`,
  ],
  [
    /^Judge submitter '([^']+)' \(([^)]+)\) went offline \(>(\d+)s stale\)$/i,
    (m) => `本地提测端「${m[1]}」（${m[2] === 'main' ? '主号' : '探针'}）心跳超时（>${m[3]}s）已离线`,
  ],
  [
    /^Judge submitter '([^']+)' \(([^)]+)\) went offline \(([^)]+)\)$/i,
    (m) => `本地提测端「${m[1]}」（${m[2] === 'main' ? '主号' : '探针'}）已离线（${m[3]}）`,
  ],
  [
    /^Submitter '([^']+)' \(([^)]+)\) local cookie expires in (\d+)h/i,
    (m) => `提测端「${m[1]}」（${m[2] === 'main' ? '主号' : '探针'}）本地 Cookie 将在 ${m[3]} 小时后过期`,
  ],
  [
    /^Requeued stale dispatched ([^\s]+) submission ([^\s]+) on ([^\s]+)/i,
    (m) => `${m[3]} 的 ${m[1]} 提测任务超时，已重新入队`,
  ],
  [
    /^Canceled stale promote_main for ([^\s]+) \(([^)]+)\)$/i,
    (m) => `已取消 ${m[1]} 的过期主号冲榜任务（${m[2]}）`,
  ],
  [
    /^Local dispatch error on ([^\s]+) \(([^)]+)\):\s*(.+)$/i,
    (m) => `${m[1]} 本地提测执行异常（${m[2]}）：${m[3]}`,
  ],
  [
    /^CALIBRATE_BENCH triggered on ([^:]+):\s*(.+)$/i,
    (m) => `${m[1]} 触发基准校准告警：${m[2]}`,
  ],
  [
    /^(.+?) calibrated ([^\s]+) local benchmark \(verified rho=([^)]+)\);\s*unlocked NORMAL mode$/i,
    (m) => `${fmtActorName(m[1])} 已完成 ${m[2]} 本地基准校准（ρ=${m[3]}），已恢复正常模式`,
  ],
  [
    /^(.+?) updated config for ([^\s]+)$/i,
    (m) => `${fmtActorName(m[1])} 更新了 ${m[2]} 的自动化策略配置`,
  ],
  [
    /^(.+?) unlocked rollback lock on ([^\s]+)(?: \(([^)]+)\))?$/i,
    (m) => `${fmtActorName(m[1])} 解除了 ${m[2]} 的回滚保护锁${m[3] ? `（${m[3]}）` : ''}`,
  ],
  [
    /^(.+?) uploaded golden baseline rev (\d+) for ([^\s]+)$/i,
    (m) => `${fmtActorName(m[1])} 上传了 ${m[3]} 的黄金基线 rev#${m[2]}`,
  ],
  [
    /^(.+?) uploaded snapshot rev (\d+) for ([^\s]+)$/i,
    (m) => `${fmtActorName(m[1])} 上传了 ${m[3]} 的代码快照 rev#${m[2]}`,
  ],
  [
    /^Operator ([^\s]+) (?:entered|remains in) HALT_FOR_HUMAN \(([^)]+)\)/i,
    (m) => `算子 ${m[1]} 已暂停等待人工介入（${m[2]}）`,
  ],
  [
    /^Operator ([^\s]+) halted for human:\s*(.+)$/i,
    (m) => `算子 ${m[1]} 已暂停等待人工介入（${m[2]}）`,
  ],
  [
    /^Run ([^\s]+) on ([^\s]+) became stale after probe;\s*rebase needed$/i,
    (m) => `${m[2]} 实验在探针复验后基线已过期，需要重基线`,
  ],
  [
    /^(.+?) reported local ([^\s]+) submission on ([^:]+):\s*(.+)$/i,
    (m) => `${fmtActorName(m[1])} 上报了 ${m[3]} 的本地${m[2] === 'main' ? '主号' : '探针'}提测结果：${m[4]}`,
  ],
  [
    /^(.+?) queued manual rollback on ([^\s]+) to rev (\d+)(?::\s*(.+))?$/i,
    (m) => `${fmtActorName(m[1])} 已将 ${m[2]} 手动回滚至 rev#${m[3]} 加入提测队列${m[4] ? `：${m[4]}` : ''}`,
  ],
];

function localizeLegacySummary(ev) {
  const raw = String(ev?.summary || '').trim();
  if (!raw) return fmtEventKind(ev?.kind);
  if (/[\u4e00-\u9fff]/.test(raw)) return raw;

  for (const [pattern, formatter] of LEGACY_SUMMARY_RULES) {
    const match = raw.match(pattern);
    if (match) return formatter(match);
  }

  const rawKind = String(ev?.kind || '').trim();
  if (rawKind && raw === rawKind) return fmtEventKind(rawKind);
  return rawKind ? `${fmtEventKind(rawKind)}：${raw}` : raw;
}

function renderActivityFeed() {
  const list = byId('activity-feed');
  if (!list) return;
  clearChildren(list);

  if (state.events.length === 0) {
    list.appendChild(makeEl('div', 'empty-state', '暂无团队动态事件'));
    return;
  }

  for (const ev of state.events) {
    const row = makeEl('div', 'feed-item');
    const sev = String(ev.severity || 'info').toLowerCase();
    const dotClass =
      sev === 'success' ? 'emerald' : sev === 'warn' ? 'amber' : sev === 'error' ? 'crimson' : 'cobalt';

    const rail = makeEl('span', `dot dot-${dotClass} feed-rail`);
    const content = makeEl('div', 'feed-content');

    const meta = makeEl('div', 'feed-meta');
    const leftMeta = makeEl('span', 'op-name-wrap');
    leftMeta.appendChild(makeEl('span', 'feed-actor', fmtActorName(ev.actor_name)));
    if (ev.kind) {
      const kindVariant =
        sev === 'success' ? 'emerald' : sev === 'warn' ? 'amber' : sev === 'error' ? 'crimson' : 'neutral';
      leftMeta.appendChild(makeBadge(fmtEventKind(ev.kind), kindVariant));
    }
    if (ev.op_slug) {
      leftMeta.appendChild(makeBadge(ev.op_slug, 'neutral', true));
    }
    const timeEl = makeEl('span', 'mono num', fmtTimeShort(ev.created_at));
    meta.append(leftMeta, timeEl);

    const summary = makeEl('div', 'feed-summary', localizeLegacySummary(ev));
    content.append(meta, summary);
    row.append(rail, content);
    list.appendChild(row);
  }
}

function connectEventStream() {
  if (state.sse) {
    try {
      state.sse.close();
    } catch {}
    state.sse = null;
  }
  if (state.sseTimer) {
    window.clearTimeout(state.sseTimer);
    state.sseTimer = null;
  }

  setSseIndicator('reconnecting');
  try {
    const es = new EventSource('/api/v1/events/stream');
    state.sse = es;

    const handlePayload = (event) => {
      if (!event?.data) return;
      try {
        const parsed = JSON.parse(event.data);
        if (parsed && (parsed.summary || parsed.kind)) {
          ingestEvents([parsed], true);
        }
      } catch {}
    };

    es.onopen = () => {
      state.sseRetryMs = 1500;
      setSseIndicator('connected');
    };
    es.onmessage = handlePayload;
    for (const evName of ['activity', 'event', 'op_updated', 'run_updated', 'judge_updated', 'skill_updated']) {
      es.addEventListener(evName, handlePayload);
    }

    es.onerror = () => {
      setSseIndicator('reconnecting');
      try {
        es.close();
      } catch {}
      state.sse = null;
      const delay = Math.min(state.sseRetryMs, 20000);
      state.sseRetryMs = Math.min(state.sseRetryMs * 1.8, 20000);
      state.sseTimer = window.setTimeout(connectEventStream, delay);
    };
  } catch {
    setSseIndicator('disconnected');
  }
}

/* ================================
   Slide-Over Op Detail Drawer
   ================================ */
async function openOpDrawer(opSlug) {
  state.drawerOpSlug = opSlug;
  const drawer = byId('op-drawer');
  if (drawer) drawer.hidden = false;

  const cached = state.opConfigMap.get(opSlug);
  if (cached) renderDrawerHeader(cached);

  const tbody = byId('drawer-buckets-tbody');
  if (tbody) {
    clearChildren(tbody);
    const tr = document.createElement('tr');
    const td = makeEl('td', 'empty-state', '正在加载题目详情...');
    td.colSpan = 6;
    tr.appendChild(td);
    tbody.appendChild(tr);
  }

  try {
    const detail = await apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(opSlug)}`);
    state.drawerDetail = detail;
    renderOpDrawer(detail);
  } catch (err) {
    showToast(`加载题目详情失败：${err.message}`, 'error');
  }
}

function closeOpDrawer() {
  state.drawerOpSlug = null;
  state.drawerDetail = null;
  if (byId('op-drawer')) byId('op-drawer').hidden = true;
}

function renderDrawerHeader(op) {
  const st = op.state || op;
  const cfg = op.config || op;
  const title = cfg.display_name || op.display_name || op.op_slug || '--';
  if (byId('drawer-op-title')) byId('drawer-op-title').textContent = title;
  if (byId('drawer-op-slug')) byId('drawer-op-slug').textContent = op.op_slug || cfg.op_slug || '--';
  if (byId('drawer-op-diff')) byId('drawer-op-diff').textContent = `×${cfg.difficulty_weight ?? op.difficulty_weight ?? 1}`;
  if (byId('drawer-op-rank')) byId('drawer-op-rank').textContent = st.online_rank ? `#${st.online_rank}` : '#--';
  if (byId('drawer-op-rev')) byId('drawer-op-rev').textContent = `rev#${st.base_rev ?? 0}`;

  if (byId('drawer-main-score')) byId('drawer-main-score').textContent = fmtNum(st.main_best_score, 2);
  if (byId('drawer-vis-hid')) {
    byId('drawer-vis-hid').textContent = `${fmtNum(st.vis_mean, 2)} / ${fmtNum(st.est_hid, 2)}`;
  }
  if (byId('drawer-leader-raw')) byId('drawer-leader-raw').textContent = fmtNum(st.leader_score, 2);
  if (byId('drawer-leader-clean')) byId('drawer-leader-clean').textContent = fmtNum(st.leader_score_clean, 2);
}

function renderCorrelationScatter(container, points, rho, tau) {
  clearChildren(container);

  const rhoBadge = byId('drawer-rho-badge');
  const tauBadge = byId('drawer-tau-badge');
  if (rhoBadge) {
    rhoBadge.textContent = `ρ = ${rho !== null && rho !== undefined ? fmtNum(rho, 2) : '--'}`;
    const v =
      rho === null || rho === undefined
        ? 'neutral'
        : Number(rho) >= 0.5
          ? 'emerald'
          : Number(rho) >= 0.3
            ? 'amber'
            : 'crimson';
    rhoBadge.className = `badge badge-${v} mono num`;
  }
  if (tauBadge) {
    tauBadge.textContent = `τ = ${tau !== null && tau !== undefined ? fmtNum(tau, 2) : '--'}`;
    tauBadge.className = 'badge badge-neutral mono num';
  }

  const W = 620;
  const H = 220;
  const pad = { top: 18, right: 20, bottom: 34, left: 48 };
  const plotW = W - pad.left - pad.right;
  const plotH = H - pad.top - pad.bottom;

  const svg = makeSvg('svg', {
    class: 'scatter-svg',
    viewBox: `0 0 ${W} ${H}`,
    role: 'img',
    'aria-label': '本地代理分数与线上隐藏估算分相关性散点图',
  });

  // Grid & axes
  for (let i = 0; i <= 4; i++) {
    const y = pad.top + (plotH * i) / 4;
    svg.appendChild(
      makeSvg('line', {
        x1: pad.left,
        y1: y,
        x2: W - pad.right,
        y2: y,
        stroke: 'var(--svg-grid)',
        'stroke-width': 1,
        'stroke-dasharray': i === 4 ? '' : '3 3',
      })
    );
  }
  for (let i = 0; i <= 4; i++) {
    const x = pad.left + (plotW * i) / 4;
    svg.appendChild(
      makeSvg('line', {
        x1: x,
        y1: pad.top,
        x2: x,
        y2: H - pad.bottom,
        stroke: 'var(--svg-grid)',
        'stroke-width': 1,
        'stroke-dasharray': i === 0 ? '' : '3 3',
      })
    );
  }

  svg.appendChild(
    makeSvg('line', {
      x1: pad.left,
      y1: H - pad.bottom,
      x2: W - pad.right,
      y2: H - pad.bottom,
      stroke: 'var(--svg-axis)',
      'stroke-width': 1.2,
    })
  );
  svg.appendChild(
    makeSvg('line', {
      x1: pad.left,
      y1: pad.top,
      x2: pad.left,
      y2: H - pad.bottom,
      stroke: 'var(--svg-axis)',
      'stroke-width': 1.2,
    })
  );

  const xAxisTitle = makeSvg('text', {
    x: pad.left + plotW / 2,
    y: H - 6,
    'text-anchor': 'middle',
    fill: 'var(--svg-label)',
    'font-size': 11,
  });
  xAxisTitle.textContent = '本地代理 (local_proxy)';
  svg.appendChild(xAxisTitle);

  const yAxisTitle = makeSvg('text', {
    x: 13,
    y: pad.top + plotH / 2,
    'text-anchor': 'middle',
    fill: 'var(--svg-label)',
    'font-size': 11,
    transform: `rotate(-90 13 ${pad.top + plotH / 2})`,
  });
  yAxisTitle.textContent = '隐藏分 (est_hid)';
  svg.appendChild(yAxisTitle);

  const valid = (points || [])
    .map((p) => ({
      x: Number(p.local_proxy ?? p.x),
      y: Number(p.est_hid ?? p.probe_median_score ?? p.y),
      counterexample: Boolean(p.is_counterexample),
      decision: String(p.decision || ''),
      label: p.label || (p.id ? String(p.id).slice(0, 8) : 'run'),
    }))
    .filter((p) => Number.isFinite(p.x) && Number.isFinite(p.y));

  if (valid.length === 0) {
    const emptyText = makeSvg('text', {
      x: pad.left + plotW / 2,
      y: pad.top + plotH / 2,
      'text-anchor': 'middle',
      fill: 'var(--svg-label)',
      'font-size': 12.5,
    });
    emptyText.textContent = '暂无足够的本地代理与线上回传配对样本（至少需 3 个点标定 ρ / τ）';
    svg.appendChild(emptyText);
    container.appendChild(svg);
    return;
  }

  let minX = Math.min(...valid.map((p) => p.x));
  let maxX = Math.max(...valid.map((p) => p.x));
  let minY = Math.min(...valid.map((p) => p.y));
  let maxY = Math.max(...valid.map((p) => p.y));
  if (maxX === minX) {
    minX -= 0.1;
    maxX += 0.1;
  }
  if (maxY === minY) {
    minY -= 1;
    maxY += 1;
  }
  const spanX = (maxX - minX) * 1.12;
  const spanY = (maxY - minY) * 1.15;
  const loX = minX - (spanX - (maxX - minX)) / 2;
  const loY = minY - (spanY - (maxY - minY)) / 2;

  const mapX = (x) => pad.left + ((x - loX) / spanX) * plotW;
  const mapY = (y) => pad.top + plotH - ((y - loY) / spanY) * plotH;

  // Tick labels
  for (let i = 0; i <= 2; i++) {
    const xv = loX + (spanX * i) / 2;
    const tx = makeSvg('text', {
      x: mapX(xv),
      y: H - pad.bottom + 14,
      'text-anchor': i === 0 ? 'start' : i === 2 ? 'end' : 'middle',
      fill: 'var(--svg-label)',
      'font-size': 10,
    });
    tx.textContent = xv.toFixed(2);
    svg.appendChild(tx);

    const yv = loY + (spanY * i) / 2;
    const ty = makeSvg('text', {
      x: pad.left - 6,
      y: mapY(yv) + 3,
      'text-anchor': 'end',
      fill: 'var(--svg-label)',
      'font-size': 10,
    });
    ty.textContent = yv.toFixed(1);
    svg.appendChild(ty);
  }

  // Trend reference line (least squares) when >= 2 points
  if (valid.length >= 2) {
    const mx = valid.reduce((a, p) => a + p.x, 0) / valid.length;
    const my = valid.reduce((a, p) => a + p.y, 0) / valid.length;
    const num = valid.reduce((a, p) => a + (p.x - mx) * (p.y - my), 0);
    const den = valid.reduce((a, p) => a + (p.x - mx) ** 2, 0);
    if (den > 1e-9) {
      const slope = num / den;
      const intercept = my - slope * mx;
      const y1 = Math.max(loY, Math.min(loY + spanY, slope * loX + intercept));
      const y2 = Math.max(loY, Math.min(loY + spanY, slope * (loX + spanX) + intercept));
      svg.appendChild(
        makeSvg('line', {
          x1: mapX(loX),
          y1: mapY(y1),
          x2: mapX(loX + spanX),
          y2: mapY(y2),
          stroke: 'var(--svg-ref)',
          'stroke-width': 1.5,
          'stroke-dasharray': '5 4',
        })
      );
    }
  }

  // Data points
  for (const pt of valid) {
    const cx = mapX(pt.x);
    const cy = mapY(pt.y);
    const fill = pt.counterexample
      ? 'var(--crimson)'
      : ['promoted', 'passed', 'accepted'].includes(pt.decision.toLowerCase())
        ? 'var(--emerald)'
        : 'var(--cobalt)';
    const circle = makeSvg('circle', {
      cx: cx.toFixed(1),
      cy: cy.toFixed(1),
      r: pt.counterexample ? 5.5 : 4.5,
      fill,
      stroke: 'var(--bg-card)',
      'stroke-width': 1.4,
    });
    const tip = makeSvg('title');
    tip.textContent = `${pt.label} · local_proxy=${pt.x.toFixed(3)}, est_hid=${pt.y.toFixed(2)}${pt.counterexample ? ' (反例)' : ''}`;
    circle.appendChild(tip);
    svg.appendChild(circle);
  }

  container.appendChild(svg);
}

function renderOpDrawer(detail) {
  renderDrawerHeader(detail);

  const st = detail.state || detail;
  const cfg = detail.config || detail;
  const benchMode = String(st.bench_mode || 'NORMAL').toUpperCase();

  // Calibration banner
  const calBanner = byId('drawer-calibrate-banner');
  if (calBanner) {
    if (benchMode !== 'NORMAL') {
      const task = st.calibration_task_json || st.halt_report_json || {};
      const reason = task.reason || task.summary || '本地代理与线上分数失配，已自动切入基准校准模式。';
      calBanner.textContent = `${benchMode === 'HALT_FOR_HUMAN' ? '人工介入提醒' : '自动校准中 (CALIBRATE_BENCH)'}：${reason}`;
      calBanner.hidden = false;
    } else {
      calBanner.hidden = true;
    }
  }

  // Bucket ladder table
  const buckets = detail.buckets || [];
  if (byId('drawer-bucket-count')) byId('drawer-bucket-count').textContent = `${buckets.length} 个桶`;
  const tbody = byId('drawer-buckets-tbody');
  clearChildren(tbody);
  if (buckets.length === 0) {
    const tr = document.createElement('tr');
    const td = makeEl('td', 'empty-state', '暂无分桶配置');
    td.colSpan = 6;
    tr.appendChild(td);
    tbody?.appendChild(tr);
  } else {
    for (const b of buckets) {
      const tr = document.createElement('tr');
      tr.appendChild(makeEl('td', 'mono', b.bucket_key || b.label || '--'));
      const bandTd = document.createElement('td');
      const band = String(b.size_band || 'TINY').toUpperCase();
      bandTd.appendChild(makeBadge(band, band === 'TINY' ? 'cobalt' : band === 'MED' ? 'amber' : 'neutral', true));
      tr.appendChild(bandTd);

      tr.appendChild(makeEl('td', 'mono num', fmtNum(b.last_w_bi_ratio, 2)));
      const lvlTd = document.createElement('td');
      lvlTd.appendChild(makeBadge(b.current_level || 'L1', 'neutral', true));
      tr.appendChild(lvlTd);

      const stMeta = bucketStatusMeta(b.status);
      const stTd = document.createElement('td');
      stTd.appendChild(makeBadge(stMeta.label, stMeta.variant, true));
      tr.appendChild(stTd);

      const leaseTd = document.createElement('td');
      const lease = b.lease || b.active_lease || null;
      if (lease && (lease.holder_name || lease.holder_agent_id)) {
        const holder = lease.holder_name || lease.holder_agent_id;
        const hasExpires = Boolean(lease.expires_at);
        const expiring = hasExpires
          ? isLeaseExpiring(lease.expires_at)
          : lease.remaining_minutes != null && Number(lease.remaining_minutes) <= 5;
        const countdown = hasExpires
          ? fmtCountdown(lease.expires_at)
          : lease.remaining_minutes != null
            ? `${Math.round(Number(lease.remaining_minutes))}m`
            : '--';
        const pill = makeEl('span', `lease-pill mono num${expiring ? ' is-expiring' : ''}`);
        pill.dataset.leaseExpires = lease.expires_at || '';
        pill.dataset.leasePrefix = holder;
        pill.textContent = `${holder} [${countdown}]`;
        leaseTd.appendChild(pill);
      } else {
        leaseTd.appendChild(makeEl('span', 'panel-subtitle', '空闲可认领'));
      }
      tr.appendChild(leaseTd);
      tbody?.appendChild(tr);
    }
  }

  // Scatter plot
  const points = detail.correlation_points || detail.runs || detail.recent_runs || [];
  const scatterBox = byId('drawer-scatter-container');
  if (scatterBox) {
    renderCorrelationScatter(scatterBox, points, st.corr_rho, st.corr_tau);
  }

  // Captain controls
  if (state.isCaptain) {
    const locked = Boolean(cfg.rollback_locked);
    const autoPromote = Boolean(cfg.auto_promote_main ?? true);
    const lockBadge = byId('drawer-lock-status');
    if (lockBadge) {
      lockBadge.textContent = locked ? '回滚保护锁已激活' : '保护锁正常';
      lockBadge.className = locked ? 'badge badge-crimson' : 'badge badge-emerald';
    }
    const unlockBtn = byId('btn-drawer-unlock');
    if (unlockBtn) unlockBtn.hidden = !locked;

    const toggleBtn = byId('btn-drawer-toggle-promote');
    if (toggleBtn) {
      toggleBtn.textContent = autoPromote ? '关闭主号自动晋升' : '开启主号自动晋升';
    }
  }
}

/* ================================
   Tab 2: 算力与提测
   ================================ */
function renderNpuNodes() {
  const grid = byId('npu-nodes-grid');
  const empty = byId('npu-nodes-empty');
  const countSub = byId('nodes-count-sub');
  const qWrap = byId('compute-queue-wrap');
  const qCount = byId('compute-queue-count');
  const qTbody = byId('compute-queue-tbody');
  clearChildren(grid);
  clearChildren(qTbody);

  const nodes = state.nodes || [];
  const queued = state.queuedJobs || [];
  const currentUid = String(state.me?.user?.user_id || '');
  if (countSub) {
    countSub.textContent = `${nodes.length} 台节点${queued.length > 0 ? ` · ${queued.length} 排队` : ''}`;
  }

  // V2 Compute Hero: Silicon Cluster Topology & Die-Rack
  const onlineNodes = nodes.filter((n) => ['online', 'busy'].includes(String(n.status || '').toLowerCase()));
  const loadSamples = onlineNodes
    .map((n) => Number(n.health?.aicore_pct))
    .filter((v) => Number.isFinite(v) && v >= 0);
  const avgLoad = loadSamples.length > 0
    ? `${Math.round(loadSamples.reduce((a, b) => a + b, 0) / loadSamples.length)}%`
    : '--%';
  if (byId('compute-hero-online')) byId('compute-hero-online').textContent = `${onlineNodes.length} / ${nodes.length}`;
  if (byId('compute-hero-aicore')) byId('compute-hero-aicore').textContent = `均载 ${avgLoad}`;
  if (byId('compute-hero-queue-stat')) byId('compute-hero-queue-stat').textContent = `队列 ${queued.length}`;
  const dieRack = byId('compute-die-rack');
  if (dieRack) {
    clearChildren(dieRack);
    const rackList = nodes.length > 0 ? nodes.slice(0, 8) : Array.from({ length: 4 }, () => null);
    rackList.forEach((nd, idx) => {
      const blade = makeEl('div', 'die-blade is-offline');
      let label = `D${idx}`;
      let stateCls = 'is-offline';
      let pct = 0;
      let stText = '离线';
      if (nd) {
        const m = String(nd.name || '').match(/(\d+)\s*$/);
        if (m) label = `D${m[1]}`;
        const st = String(nd.status || 'offline').toLowerCase();
        const pz = Boolean(nd.paused || nd.soc_info?.paused);
        const eb = Boolean(nd.external_busy) && st === 'online';
        pct = Math.max(0, Math.min(100, Number(nd.health?.aicore_pct ?? 0)));
        if (pz) {
          stateCls = 'is-paused';
          stText = '暂停';
        } else if (st === 'busy') {
          stateCls = 'is-busy';
          stText = '独占';
        } else if (eb) {
          stateCls = 'is-ext';
          stText = '外占';
        } else if (st === 'online') {
          stateCls = 'is-idle';
          stText = '空闲';
        }
        blade.title = `${nd.name || label} · ${stText} (${Math.round(pct)}%)`;
      } else {
        blade.title = '待接入节点';
      }
      blade.className = `die-blade ${stateCls}`;
      const top = makeEl('div', 'die-blade-top');
      top.append(makeEl('span', 'die-blade-led'), makeEl('span', 'die-blade-name mono', label));
      const bar = makeEl('div', 'die-blade-bar');
      const fill = makeEl('span', 'die-blade-fill');
      fill.style.width = `${Math.max(stateCls === 'is-offline' ? 0 : 8, Math.round(pct))}%`;
      bar.appendChild(fill);
      blade.append(top, bar, makeEl('span', 'die-blade-sub mono num', stateCls === 'is-offline' ? stText : `${stText} ${Math.round(pct)}%`));
      dieRack.appendChild(blade);
    });
  }

  if (nodes.length === 0) {
    if (empty) empty.hidden = false;
  } else {
    if (empty) empty.hidden = true;
    for (const node of nodes) {
      const card = makeEl('div', 'node-card');
      const head = makeEl('div', 'node-card-head');

      const status = String(node.status || 'offline').toLowerCase();
      const paused = Boolean(node.paused || node.soc_info?.paused);
      const externalBusy = Boolean(node.external_busy) && status === 'online';
      const health = node.health || {};
      const hLevel = String(health.level || 'unknown');

      // Activity Monitor Pro circular AICore ring
      const titleGrp = makeEl('div', 'node-title-group');
      const aicorePct = Math.max(0, Math.min(100, Number(health.aicore_pct ?? 0)));
      const ringState = paused ? 'is-paused' : status === 'busy' ? 'is-busy' : externalBusy ? 'is-ext' : status === 'online' ? 'is-idle' : 'is-offline';
      card.classList.add(ringState);
      const ring = makeEl('div', `aicore-ring ${ringState}`);
      const rSvg = document.createElementNS(SVG_NS, 'svg');
      rSvg.setAttribute('viewBox', '0 0 48 48');
      const circ = 2 * Math.PI * 19;
      const track = document.createElementNS(SVG_NS, 'circle');
      track.setAttribute('cx', '24');
      track.setAttribute('cy', '24');
      track.setAttribute('r', '19');
      track.setAttribute('class', 'aicore-ring-track');
      const arc = document.createElementNS(SVG_NS, 'circle');
      arc.setAttribute('cx', '24');
      arc.setAttribute('cy', '24');
      arc.setAttribute('r', '19');
      arc.setAttribute('class', 'aicore-ring-arc');
      arc.setAttribute('stroke-dasharray', String(circ));
      arc.setAttribute('stroke-dashoffset', String(circ * (1 - aicorePct / 100)));
      rSvg.append(track, arc);
      ring.append(rSvg, makeEl('span', 'aicore-ring-val', `${Math.round(aicorePct)}`));
      titleGrp.append(ring, makeEl('span', 'node-name mono', node.name || 'npu-node'));
      head.appendChild(titleGrp);
      const headRight = makeEl('div', 'op-tags-row');
      if (hLevel !== 'unknown' && health.score != null) {
        const hText =
          hLevel === 'critical'
            ? health.auto_blocked
              ? `危险 ${health.score} · 已熔断`
              : `危险 ${health.score}`
            : hLevel === 'warn'
              ? `告警 ${health.score}`
              : `健康 ${health.score}`;
        const hVariant = hLevel === 'critical' ? 'crimson' : hLevel === 'warn' ? 'amber' : 'emerald';
        headRight.appendChild(makeBadge(hText, hVariant, true));
      }
      const stBadge = paused
        ? makeBadge('暂停接单', 'amber')
        : status === 'busy'
          ? makeBadge('独占运行中', 'cobalt')
          : externalBusy
            ? makeBadge('外部占用中', 'amber')
            : status === 'online'
              ? makeBadge('空闲', 'emerald')
              : makeBadge('离线', 'neutral');
      headRight.appendChild(stBadge);
      head.appendChild(headRight);
      card.appendChild(head);

      const badges = makeEl('div', 'op-tags-row');
      const vis = node.visibility === 'personal_only' ? '仅自己用' : '战队共享';
      badges.appendChild(makeBadge(vis, node.visibility === 'personal_only' ? 'amber' : 'emerald'));
      const soc =
        node.soc_info?.soc_name ||
        node.soc_info?.soc ||
        node.soc_info_json?.soc_name ||
        node.soc_info_json?.soc ||
        node.soc_info_json?.chip ||
        node.soc_name ||
        'Ascend 910B';
      badges.appendChild(makeBadge(soc, 'neutral', true));
      if (node.card_key) {
        badges.appendChild(makeBadge(`卡锁 ${node.card_key}`, 'neutral', true));
      }
      card.appendChild(badges);

      const jobRow = makeEl('div', 'node-kv');
      const runInfo = node.current_job_summary
        ? `${node.current_job_summary}${node.running_seconds != null ? ` (${node.running_seconds}s)` : ''}`
        : node.current_job_id
          ? String(node.current_job_id).slice(0, 8)
          : externalBusy
            ? node.external_busy_summary || '外部任务运行中（已自动避让）'
            : paused
              ? '维护锁定中'
              : '空闲待命';
      jobRow.append(
        makeEl('span', '', '当前独占任务'),
        makeEl('span', 'mono num', runInfo)
      );

      const hbRow = makeEl('div', 'node-kv');
      hbRow.append(
        makeEl('span', '', '心跳时间'),
        makeEl('span', 'mono num', fmtRelativeAge(node.last_heartbeat))
      );

      card.append(jobRow, hbRow);

      // NPU Health Telemetry Box (HBM / RAM / Disk / Temp / Garbage)
      const hasTelemetry =
        (health.hbm_total_mb != null && Number(health.hbm_total_mb) > 0) ||
        health.ram_total_mb != null ||
        health.disk_total_gb != null ||
        health.temp_c != null ||
        health.garbage_mb != null ||
        (Array.isArray(health.reasons) && health.reasons.length > 0);
      if (hasTelemetry) {
        const hBox = makeEl('div', 'node-health-box');
        const addMeter = (label, pct, detail, forceCrit = false) => {
          const row = makeEl('div', 'health-meter-row');
          const mHead = makeEl('div', 'health-meter-head');
          mHead.append(makeEl('span', '', label), makeEl('span', 'mono num', detail));
          const prog = document.createElement('progress');
          const safePct = Math.max(0, Math.min(100, Number(pct || 0)));
          const cls = forceCrit || safePct >= 95 ? 'is-crit' : safePct >= 85 ? 'is-warn' : 'is-ok';
          prog.className = `health-progress ${cls}`;
          prog.max = 100;
          prog.value = safePct;
          prog.setAttribute('aria-label', `${label} ${detail}`);
          row.append(mHead, prog);
          hBox.appendChild(row);
        };
        if (health.hbm_total_mb != null && Number(health.hbm_total_mb) > 0) {
          const usedG = (Number(health.hbm_used_mb || 0) / 1024).toFixed(1);
          const totG = (Number(health.hbm_total_mb || 0) / 1024).toFixed(1);
          addMeter('显存 HBM', health.hbm_pct, `${usedG} / ${totG} GB (${fmtNum(health.hbm_pct, 0)}%)`);
        }
        if (health.ram_total_mb != null && Number(health.ram_total_mb) > 0) {
          const usedG = (Number(health.ram_used_mb || 0) / 1024).toFixed(1);
          const totG = (Number(health.ram_total_mb || 0) / 1024).toFixed(1);
          addMeter('运存 RAM', health.ram_pct, `${usedG} / ${totG} GB (${fmtNum(health.ram_pct, 0)}%)`);
        }
        if (health.disk_total_gb != null && Number(health.disk_total_gb) > 0) {
          const availTxt = health.disk_avail_gb != null ? ` · 剩 ${fmtNum(health.disk_avail_gb, 1)}G` : '';
          const diskLow = health.disk_avail_gb != null && Number(health.disk_avail_gb) < 5;
          addMeter(
            '存储 Disk',
            health.disk_pct,
            `${fmtNum(health.disk_used_gb, 1)} / ${fmtNum(health.disk_total_gb, 1)} GB (${fmtNum(health.disk_pct, 0)}%${availTxt})`,
            diskLow
          );
        }
        const metaStrip = makeEl('div', 'health-meta-strip mono num');
        const parts = [];
        if (health.temp_c != null) parts.push(`温度 ${fmtNum(health.temp_c, 0)}°C`);
        if (health.power_w != null) parts.push(`功耗 ${fmtNum(health.power_w, 0)}W`);
        if (health.aicore_pct != null) parts.push(`AICore ${fmtNum(health.aicore_pct, 0)}%`);
        if (Number(health.npu_procs || 0) > 0) parts.push(`NPU进程 ${health.npu_procs}`);
        if (Number(health.ext_procs || 0) > 0) parts.push(`外部任务 ${health.ext_procs}`);
        if (health.garbage_mb != null) {
          parts.push(`临时残留 ${fmtNum(health.garbage_mb, 1)} MB (${health.garbage_items || 0} 项)`);
        }
        if (health.last_cleanup?.cleaned_at) {
          parts.push(`上次清理释放 ${fmtNum(health.last_cleanup.reclaimed_mb, 1)} MB`);
        }
        metaStrip.textContent = parts.join(' · ');
        if (parts.length > 0) hBox.appendChild(metaStrip);
        if (Array.isArray(health.reasons) && health.reasons.length > 0) {
          const warnNote = makeEl(
            'div',
            `health-warn-note${hLevel === 'critical' ? ' is-crit' : ''}`,
            `⚠ ${health.reasons.join('；')}`
          );
          hBox.appendChild(warnNote);
        }
        card.appendChild(hBox);
      }

      const canControl =
        state.isCaptain ||
        (currentUid && node.owner_user_id && String(node.owner_user_id) === currentUid);
      if (canControl && node.id) {
        const ctrlRow = makeEl('div', 'node-controls');
        const pauseBtn = makeEl(
          'button',
          paused ? 'btn btn-emerald btn-xs' : 'btn btn-ghost btn-xs',
          paused ? '恢复接单' : '暂停接单'
        );
        pauseBtn.type = 'button';
        pauseBtn.addEventListener('click', async () => {
          pauseBtn.disabled = true;
          try {
            await apiFetch(`/api/v1/compute/nodes/${encodeURIComponent(node.id)}`, {
              method: 'PATCH',
              body: JSON.stringify({ paused: !paused }),
            });
            showToast(paused ? `节点 ${node.name} 已恢复接单` : `节点 ${node.name} 已暂停接单`, 'success');
            loadComputeTab();
          } catch (err) {
            showToast(`操作失败：${err.message}`, 'error');
            pauseBtn.disabled = false;
          }
        });
        ctrlRow.appendChild(pauseBtn);

        const nextVis = node.visibility === 'personal_only' ? 'team_shared' : 'personal_only';
        const visBtn = makeEl(
          'button',
          'btn btn-ghost btn-xs',
          nextVis === 'team_shared' ? '改为共享' : '改为专属'
        );
        visBtn.type = 'button';
        visBtn.addEventListener('click', async () => {
          visBtn.disabled = true;
          try {
            await apiFetch(`/api/v1/compute/nodes/${encodeURIComponent(node.id)}`, {
              method: 'PATCH',
              body: JSON.stringify({ visibility: nextVis }),
            });
            showToast(`已切换节点 ${node.name} 共享策略`, 'success');
            loadComputeTab();
          } catch (err) {
            showToast(`切换失败：${err.message}`, 'error');
            visBtn.disabled = false;
          }
        });
        ctrlRow.appendChild(visBtn);

        const cleanPending = Boolean(health.cleanup_pending || node.cleanup_requested);
        const isSshMode = String(node.mode || '').toLowerCase() === 'ssh';
        const cleanBtn = makeEl(
          'button',
          'btn btn-ghost btn-xs',
          isSshMode ? 'SSH 节点不支持远程清' : cleanPending ? '清理指令排队中' : '清理垃圾'
        );
        cleanBtn.type = 'button';
        cleanBtn.disabled = isSshMode || cleanPending || status === 'offline';
        if (isSshMode) {
          cleanBtn.title = 'SSH 代理模式节点不支持自动清理远端临时目录';
        }
        cleanBtn.addEventListener('click', async () => {
          cleanBtn.disabled = true;
          try {
            await apiFetch(`/api/v1/compute/nodes/${encodeURIComponent(node.id)}/cleanup`, {
              method: 'POST',
            });
            showToast(`已通知 ${node.name} 立即清理临时垃圾（下个心跳生效）`, 'success');
            loadComputeTab();
          } catch (err) {
            showToast(`触发清理失败：${err.message}`, 'error');
            cleanBtn.disabled = false;
          }
        });
        ctrlRow.appendChild(cleanBtn);

        if (state.isCaptain && status === 'busy') {
          const relBtn = makeEl('button', 'btn btn-danger btn-xs', '强制释放');
          relBtn.type = 'button';
          relBtn.addEventListener('click', () => {
            askConfirm(
              '强制释放占卡任务',
              `确认强制释放「${node.name}」当前占用的评测任务？任务将重回队列等待空闲卡调度。`,
              async () => {
                try {
                  await apiFetch(`/api/v1/compute/nodes/${encodeURIComponent(node.id)}/release`, {
                    method: 'POST',
                    body: JSON.stringify({ requeue: true }),
                  });
                  showToast(`已释放节点 ${node.name}`, 'success');
                  loadComputeTab();
                } catch (err) {
                  showToast(`释放失败：${err.message}`, 'error');
                }
              }
            );
          });
          ctrlRow.appendChild(relBtn);
        } else if (status !== 'busy') {
          const delBtn = makeEl('button', 'btn btn-ghost btn-xs', '移除');
          delBtn.type = 'button';
          delBtn.addEventListener('click', () => {
            askConfirm('移除 NPU 节点', `确认从算力池移除节点「${node.name}」？`, async () => {
              try {
                await apiFetch(`/api/v1/compute/nodes/${encodeURIComponent(node.id)}`, {
                  method: 'DELETE',
                });
                showToast(`已移除节点 ${node.name}`, 'success');
                loadComputeTab();
              } catch (err) {
                showToast(`移除失败：${err.message}`, 'error');
              }
            });
          });
          ctrlRow.appendChild(delBtn);
        }
        card.appendChild(ctrlRow);
      }
      grid?.appendChild(card);
    }
  }

  // Render queued jobs table
  if (qWrap) {
    if (queued.length === 0) {
      qWrap.hidden = true;
    } else {
      qWrap.hidden = false;
      if (qCount) qCount.textContent = `${queued.length} 个排队`;
      for (const j of queued) {
        const tr = document.createElement('tr');
        tr.appendChild(makeEl('td', 'mono num', String(j.job_id || '').slice(0, 8)));
        tr.appendChild(makeEl('td', 'mono', j.op_slug || '--'));
        tr.appendChild(makeEl('td', '', j.author_name || '--'));
        const kTd = document.createElement('td');
        const stepKey = String(j.step || '').toLowerCase();
        if (stepKey === 'queued_infra_retry') {
          kTd.appendChild(makeBadge('环境故障重试', 'amber'));
        } else if (stepKey === 'ab_inconclusive') {
          kTd.appendChild(makeBadge('A/B 待补证', 'amber'));
        } else {
          kTd.appendChild(
            makeBadge(j.job_kind === 'ab_verify' ? 'A/B 复验' : '常规评测', j.job_kind === 'ab_verify' ? 'amber' : 'cobalt')
          );
        }
        tr.appendChild(kTd);
        tr.appendChild(makeEl('td', 'mono num', `${j.wait_seconds ?? 0}s`));
        const actTd = document.createElement('td');
        const cancelBtn = makeEl('button', 'btn btn-ghost btn-xs', '取消');
        cancelBtn.type = 'button';
        cancelBtn.addEventListener('click', async () => {
          cancelBtn.disabled = true;
          try {
            await apiFetch(`/api/v1/compute/jobs/${encodeURIComponent(j.job_id)}/cancel`, {
              method: 'POST',
              body: JSON.stringify({}),
            });
            showToast('已取消排队任务', 'success');
            loadComputeTab();
          } catch (err) {
            showToast(`取消失败：${err.message}`, 'error');
            cancelBtn.disabled = false;
          }
        });
        actTd.appendChild(cancelBtn);
        tr.appendChild(actTd);
        qTbody?.appendChild(tr);
      }
    }
  }
}

function renderJudgeStatus() {
  const judge = state.judge || {};
  const submitters = Array.isArray(judge.submitters) ? judge.submitters : [];
  const main =
    judge.main ||
    judge.main_submitter ||
    submitters.find((s) => String(s.kind || '').toLowerCase() === 'main') ||
    null;
  const probes =
    judge.probes ||
    judge.probe_submitters ||
    submitters.filter((s) => String(s.kind || '').toLowerCase() === 'probe');
  const queue =
    judge.queue ||
    judge.queued_submissions ||
    (Array.isArray(judge.submissions)
      ? judge.submissions.filter((s) =>
          ['queued', 'dispatched'].includes(String(s.queue_status || '').toLowerCase())
        )
      : []);

  const mainStatusEl = byId('judge-main-status');
  if (mainStatusEl) {
    const st = String(main?.status || 'offline').toLowerCase();
    if (st === 'online') {
      mainStatusEl.textContent = '在线';
      mainStatusEl.className = 'badge badge-emerald';
    } else if (st === 'cooldown') {
      mainStatusEl.textContent = '冷却中';
      mainStatusEl.className = 'badge badge-amber';
    } else {
      mainStatusEl.textContent = '离线';
      mainStatusEl.className = 'badge badge-neutral';
    }
  }

  const used = Number(main?.daily_used ?? 0);
  const limit = Number(main?.daily_limit ?? 50);
  const safeLimit = Math.max(1, limit);
  const remain = Math.max(0, limit - used);
  if (byId('judge-main-quota')) byId('judge-main-quota').textContent = `${used} / ${limit}`;
  const prog = byId('judge-main-progress');
  if (prog) {
    prog.max = safeLimit;
    prog.value = Math.min(limit, used);
    prog.className =
      used >= limit
        ? 'meter-progress is-crimson'
        : used / safeLimit >= 0.8
          ? 'meter-progress is-amber'
          : 'meter-progress is-emerald';
  }
  const vaultArc = byId('judge-main-ring-arc');
  if (vaultArc) {
    const qCirc = 138.2;
    const ratio = Math.max(0, Math.min(1, remain / safeLimit));
    vaultArc.setAttribute('stroke-dashoffset', (qCirc * (1 - ratio)).toFixed(1));
    vaultArc.style.stroke =
      remain === 0 ? '#ff453a' : remain <= 5 || used / safeLimit >= 0.8 ? '#ff9f0a' : '#30d158';
  }

  const cookieInfo = fmtCookieDays(main?.cookie_expires_at);
  const cookieWarn = cookieInfo.warn || Boolean(main?.cookie_expiring_soon);
  const cookieEl = byId('judge-main-cookie');
  if (cookieEl) {
    cookieEl.textContent = cookieInfo.text;
    cookieEl.className = cookieInfo.expired
      ? 'badge badge-crimson mono num'
      : cookieWarn
        ? 'badge badge-amber mono num'
        : 'mono num';
  }
  const warnEl = byId('judge-cookie-warn');
  if (warnEl) warnEl.hidden = !cookieWarn;

  if (byId('judge-main-heartbeat')) {
    byId('judge-main-heartbeat').textContent = fmtRelativeAge(main?.last_heartbeat);
  }

  const onlineProbes = probes.filter((p) =>
    ['online', 'cooldown'].includes(String(p.status || '').toLowerCase())
  ).length;
  if (byId('judge-probe-count')) {
    byId('judge-probe-count').textContent = `${onlineProbes} / ${probes.length} 在线探针`;
  }
  if (byId('compute-gate-probes')) byId('compute-gate-probes').textContent = `${onlineProbes} 在线`;
  if (byId('compute-gate-remain')) byId('compute-gate-remain').textContent = `剩 ${remain} 次`;
  if (byId('compute-gate-cookie')) byId('compute-gate-cookie').textContent = `主号 Cookie ${cookieInfo.text}`;

  const tbody = byId('judge-queue-tbody');
  clearChildren(tbody);
  if (queue.length === 0) {
    const tr = document.createElement('tr');
    const td = makeEl('td', 'empty-state', '当前无排队提测任务');
    td.colSpan = 6;
    tr.appendChild(td);
    tbody?.appendChild(tr);
    return;
  }

  for (const item of queue) {
    const tr = document.createElement('tr');
    tr.appendChild(makeEl('td', 'mono', item.op_slug || '--'));

    const actTd = document.createElement('td');
    const action = String(item.action || 'probe');
    const actMap = {
      probe: ['探针', 'cobalt'],
      promote_main: ['主号冲榜', 'emerald'],
      rollback_main: ['主号回滚', 'crimson'],
    };
    const [actLabel, actVar] = actMap[action] || [action, 'neutral'];
    actTd.appendChild(makeBadge(actLabel, actVar));
    tr.appendChild(actTd);

    tr.appendChild(makeEl('td', 'mono', item.target_kind === 'main' ? '主号' : '探针'));
    tr.appendChild(makeEl('td', 'mono num', `${item.attempt_no ?? 1}/${item.total_attempts ?? 1}`));

    const qSt = String(item.queue_status || 'queued').toLowerCase();
    const qTd = document.createElement('td');
    qTd.appendChild(
      makeBadge(
        qSt === 'dispatched' ? '执行中' : qSt === 'queued' ? '排队中' : qSt,
        qSt === 'dispatched' ? 'cobalt' : qSt === 'queued' ? 'amber' : 'neutral'
      )
    );
    tr.appendChild(qTd);

    const cdTd = makeEl('td', 'mono num');
    if (item.next_dispatch_at || item.cooldown_until) {
      const targetIso = item.next_dispatch_at || item.cooldown_until;
      cdTd.dataset.leaseExpires = targetIso;
      cdTd.dataset.leasePrefix = '冷却';
      cdTd.textContent = `冷却 [${fmtCountdown(targetIso)}]`;
    } else {
      cdTd.textContent = fmtRelativeAge(item.created_at);
    }
    tr.appendChild(cdTd);
    tbody?.appendChild(tr);
  }
}

function formatEvalFailReason(raw) {
  const text = String(raw || '').trim();
  if (!text) return '';
  const labels = [];
  if (text.includes('missing_required_gate_fields')) labels.push('硬门禁字段缺失');
  if (text.includes('missing_valid_measurement')) labels.push('缺少有效测量数据');
  if (text.includes('invalid_regression')) labels.push('回归判定数据异常');
  if (text.includes('ab_inconclusive')) labels.push('A/B 复验结论不明确');
  return labels.length > 0 ? `${labels.join('、')}（${text}）` : text;
}

function hasMeasurementGateFailure(run) {
  const reason = String(run?.fail_reason || '');
  return (
    run?.guard_passed === false
    || run?.accuracy_passed === false
    || run?.sanitizer_passed === false
    || reason.includes('missing_required_gate_fields')
    || reason.includes('missing_valid_measurement')
    || reason.includes('invalid_regression')
  );
}

function openDiffModal(run) {
  if (byId('diff-modal-title')) {
    byId('diff-modal-title').textContent = `Run ${String(run.id || '').slice(0, 8)} · ${run.op_slug || '--'}`;
  }
  if (byId('diff-modal-sub')) {
    byId('diff-modal-sub').textContent = `base rev#${run.base_rev ?? 0} · ${run.level || 'L1'} · ${run.author_name || 'Agent'}`;
  }
  if (byId('diff-hypothesis')) {
    byId('diff-hypothesis').textContent = run.hypothesis || run.strategy_tag || '未填写优化假设';
  }
  const failEl = byId('diff-fail-reason');
  if (failEl) {
    if (run.fail_reason) {
      failEl.textContent = `失败/阻断原因：${formatEvalFailReason(run.fail_reason)}`;
      failEl.hidden = false;
    } else {
      failEl.hidden = true;
    }
  }
  if (byId('diff-patch-content')) {
    byId('diff-patch-content').textContent = run.diff_patch || '# 无代码 Diff 记录';
  }
  if (byId('diff-modal')) byId('diff-modal').hidden = false;
}

function renderRunsTable() {
  const tbody = byId('runs-tbody');
  const countSub = byId('runs-count-sub');
  clearChildren(tbody);

  const opFilter = (byId('filter-run-op')?.value || '').trim();
  const decFilter = (byId('filter-run-decision')?.value || '').trim().toLowerCase();
  const authorFilter = (byId('filter-run-author')?.value || '').trim().toLowerCase();

  const filtered = (state.runs || []).filter((r) => {
    if (opFilter && r.op_slug !== opFilter) return false;
    if (decFilter && String(r.decision || '').toLowerCase() !== decFilter) return false;
    if (authorFilter && !String(r.author_name || '').toLowerCase().includes(authorFilter)) return false;
    return true;
  });

  if (countSub) countSub.textContent = `${filtered.length} 条记录`;
  if (filtered.length === 0) {
    const tr = document.createElement('tr');
    const td = makeEl('td', 'empty-state', '暂无匹配的实验与提测流水');
    td.colSpan = 8;
    tr.appendChild(td);
    tbody?.appendChild(tr);
    return;
  }

  for (const run of filtered) {
    const tr = document.createElement('tr');
    const shortId = String(run.id || '').slice(0, 8);
    tr.appendChild(makeEl('td', 'mono num', `${shortId} (r${run.base_rev ?? 0})`));
    tr.appendChild(makeEl('td', 'mono', run.op_slug || '--'));
    tr.appendChild(makeEl('td', 'mono num', `${run.bucket_key || '-'} / ${run.level || 'L1'}`));
    tr.appendChild(makeEl('td', '', run.author_name || run.agent_id || '--'));

    // Local proxy + gate dots
    const proxyTd = makeEl('td', 'mono num');
    const proxyWrap = makeEl('span', 'op-name-wrap');
    proxyWrap.appendChild(makeEl('span', '', fmtNum(run.local_proxy, 3)));
    if (hasMeasurementGateFailure(run)) {
      const gateBadge = makeBadge('门禁阻断', 'crimson');
      if (run.fail_reason) gateBadge.title = formatEvalFailReason(run.fail_reason);
      proxyWrap.appendChild(gateBadge);
    } else if (run.guard_passed && run.accuracy_passed && run.sanitizer_passed !== false) {
      proxyWrap.appendChild(makeEl('span', 'dot dot-emerald'));
    }
    proxyTd.appendChild(proxyWrap);
    tr.appendChild(proxyTd);

    // Judge score h/v
    const hvScore = run.probe_median_score ?? run.est_hid;
    const hvText =
      hvScore !== null && hvScore !== undefined
        ? `${fmtNum(hvScore, 2)}${run.hv !== null && run.hv !== undefined ? ` (${fmtNum(run.hv, 2)})` : ''}`
        : '--';
    tr.appendChild(makeEl('td', 'mono num', hvText));

    // Decision
    const dec = decisionMeta(run.decision);
    const decTd = document.createElement('td');
    decTd.appendChild(makeBadge(dec.label, dec.variant));
    tr.appendChild(decTd);

    // Actions
    const actTd = document.createElement('td');
    const actWrap = makeEl('div', 'cell-actions');
    const diffBtn = makeEl('button', 'btn btn-sm', 'Diff');
    diffBtn.type = 'button';
    diffBtn.addEventListener('click', () => openDiffModal(run));
    actWrap.appendChild(diffBtn);

    if (state.isCaptain && run.id) {
      const rbBtn = makeEl('button', 'btn btn-danger btn-sm', '回滚');
      rbBtn.type = 'button';
      rbBtn.addEventListener('click', () => {
        askConfirm(
          '确认回滚该实验版本',
          `将把 ${run.op_slug} 回滚至 Run ${shortId} 之前的基线并触发保护锁，确认继续？`,
          async () => {
            try {
              await apiFetch(`/api/v1/compute/runs/${encodeURIComponent(run.id)}/rollback`, {
                method: 'POST',
                body: JSON.stringify({}),
              });
              showToast('已触发回滚并激活保护锁', 'warn');
              loadComputeTab();
            } catch (err) {
              showToast(`回滚失败：${err.message}`, 'error');
            }
          }
        );
      });
      actWrap.appendChild(rbBtn);
    }

    actTd.appendChild(actWrap);
    tr.appendChild(actTd);
    tbody?.appendChild(tr);
  }
}

async function loadComputeTab() {
  const opFilter = (byId('filter-run-op')?.value || '').trim();
  const decFilter = (byId('filter-run-decision')?.value || '').trim();
  const params = new URLSearchParams();
  if (opFilter) params.set('op_slug', opFilter);
  if (decFilter) params.set('decision', decFilter);
  const runsUrl = params.toString() ? `/api/v1/compute/runs?${params}` : '/api/v1/compute/runs';

  const [nodesRes, judgeRes, runsRes] = await Promise.all([
    apiGetOptional('/api/v1/compute/nodes'),
    apiGetOptional('/api/v1/judge/status'),
    apiGetOptional(runsUrl),
  ]);

  if (nodesRes) {
    state.nodes = Array.isArray(nodesRes) ? nodesRes : nodesRes.items || nodesRes.nodes || [];
    state.queuedJobs = Array.isArray(nodesRes?.queued_jobs) ? nodesRes.queued_jobs : [];
  }
  if (judgeRes) state.judge = judgeRes;
  if (runsRes) {
    state.runs = Array.isArray(runsRes) ? runsRes : runsRes.items || runsRes.runs || [];
  }

  renderNpuNodes();
  renderJudgeStatus();
  renderRunsTable();
}

/* ================================
   Tab 3: 战队与知识库
   ================================ */
function renderMembersTable() {
  const tbody = byId('members-tbody');
  const countSub = byId('members-count-sub');
  const actionsTh = byId('members-actions-th');
  const toggleAddBtn = byId('btn-toggle-add-member');
  if (actionsTh) actionsTh.hidden = !state.isCaptain;
  if (toggleAddBtn) toggleAddBtn.hidden = !state.isCaptain;
  clearChildren(tbody);

  const members = state.members || [];
  const colCount = state.isCaptain ? 5 : 4;
  if (countSub) countSub.textContent = `${members.length} 名成员`;
  if (members.length === 0) {
    const tr = document.createElement('tr');
    const td = makeEl('td', 'empty-state', '暂无成员数据');
    td.colSpan = colCount;
    tr.appendChild(td);
    tbody?.appendChild(tr);
    return;
  }

  const currentUid = String(state.me?.user?.user_id || '');
  for (const m of members) {
    const tr = document.createElement('tr');
    const nameTd = document.createElement('td');
    const nameDiv = makeEl('div', 'op-name', m.display_name || m.username || '--');
    const userSub = makeEl('div', 'rule-trigger mono', m.username || '');
    nameTd.append(nameDiv, userSub);
    tr.appendChild(nameTd);

    const roleTd = document.createElement('td');
    roleTd.appendChild(
      makeBadge(fmtRole(m.role), m.role === 'maintainer' ? 'amber' : 'cobalt')
    );
    tr.appendChild(roleTd);

    const stTd = document.createElement('td');
    const disabled = Boolean(m.disabled_at);
    const online = Boolean(m.is_online || m.online);
    stTd.appendChild(
      disabled
        ? makeBadge('已停用', 'crimson')
        : online
          ? makeBadge('在线', 'emerald')
          : makeBadge('正常', 'neutral')
    );
    tr.appendChild(stTd);

    const tokCount = m.active_tokens ?? m.active_token_count ?? m.token_count ?? 0;
    tr.appendChild(makeEl('td', 'mono num', String(tokCount)));

    if (state.isCaptain) {
      const actTd = document.createElement('td');
      const uid = String(m.user_id || '');
      const isSelf = Boolean(m.is_current) || (currentUid && uid === currentUid);
      if (isSelf || !uid) {
        actTd.appendChild(makeBadge('当前账号', 'neutral'));
      } else {
        const wrap = makeEl('div', 'member-row-actions');
        const nextRole = m.role === 'maintainer' ? 'contributor' : 'maintainer';
        const roleBtn = makeEl('button', 'btn btn-ghost btn-xs', nextRole === 'maintainer' ? '升为队长' : '设为队员');
        roleBtn.type = 'button';
        roleBtn.addEventListener('click', async () => {
          roleBtn.disabled = true;
          try {
            await apiFetch(`/api/v1/accounts/${encodeURIComponent(uid)}`, {
              method: 'PATCH',
              body: JSON.stringify({ role: nextRole }),
            });
            showToast(`已将 ${m.display_name || m.username} 调整为${fmtRole(nextRole)}`, 'success');
            loadTeamTab();
          } catch (err) {
            showToast(`修改身份失败：${err.message}`, 'error');
            roleBtn.disabled = false;
          }
        });

        const toggleBtn = makeEl('button', 'btn btn-ghost btn-xs', disabled ? '启用' : '停用');
        toggleBtn.type = 'button';
        toggleBtn.addEventListener('click', async () => {
          toggleBtn.disabled = true;
          try {
            await apiFetch(`/api/v1/accounts/${encodeURIComponent(uid)}`, {
              method: 'PATCH',
              body: JSON.stringify({ disabled: !disabled }),
            });
            showToast(disabled ? `已重新启用 ${m.display_name || m.username}` : `已停用 ${m.display_name || m.username}`, 'success');
            loadTeamTab();
          } catch (err) {
            showToast(`更新状态失败：${err.message}`, 'error');
            toggleBtn.disabled = false;
          }
        });

        const delBtn = makeEl('button', 'btn btn-danger btn-xs', '移出');
        delBtn.type = 'button';
        delBtn.addEventListener('click', () => {
          const label = m.display_name || m.username || uid;
          askConfirm(
            '移出战队成员',
            `确认将「${label}」移出当前战队？移出后其在本队的 API Token 将立即失效。`,
            async () => {
              try {
                await apiFetch(`/api/v1/accounts/${encodeURIComponent(uid)}`, {
                  method: 'DELETE',
                });
                showToast(`已将 ${label} 移出战队`, 'success');
                loadTeamTab();
              } catch (err) {
                showToast(`移出成员失败：${err.message}`, 'error');
              }
            }
          );
        });

        wrap.append(roleBtn, toggleBtn, delBtn);
        actTd.appendChild(wrap);
      }
      tr.appendChild(actTd);
    }
    tbody?.appendChild(tr);
  }
}

function renderInvitesTable() {
  const tbody = byId('invites-tbody');
  if (!tbody) return;
  clearChildren(tbody);

  const active = (state.invites || []).filter((inv) => !inv.expired);
  if (active.length === 0) {
    const tr = document.createElement('tr');
    const td = makeEl('td', 'empty-state', '暂无有效邀请链接');
    td.colSpan = 4;
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }

  for (const inv of active) {
    const tr = document.createElement('tr');
    const roleTd = document.createElement('td');
    roleTd.appendChild(makeBadge(fmtRole(inv.role), inv.role === 'maintainer' ? 'amber' : 'cobalt'));
    tr.appendChild(roleTd);

    tr.appendChild(makeEl('td', 'mono num', `${inv.used_count ?? 0} / ${inv.max_uses ?? 10}`));
    tr.appendChild(makeEl('td', 'mono num', fmtDateTime(inv.expires_at)));

    const actTd = document.createElement('td');
    const revokeBtn = makeEl('button', 'btn btn-danger btn-sm', '撤销');
    revokeBtn.type = 'button';
    revokeBtn.addEventListener('click', async () => {
      try {
        await apiFetch(`/api/v1/invites/${encodeURIComponent(inv.id)}`, { method: 'DELETE' });
        showToast('邀请链接已撤销', 'warn');
        loadTeamTab();
      } catch (err) {
        showToast(`撤销失败：${err.message}`, 'error');
      }
    });
    actTd.appendChild(revokeBtn);
    tr.appendChild(actTd);
    tbody.appendChild(tr);
  }
}

function populatePolicyForm(opSlug) {
  const op = state.opConfigMap.get(opSlug);
  if (!op) return;
  const cfg = op.config || op;

  const autoEl = byId('policy-auto-promote');
  const gainEl = byId('policy-min-gain');
  const resEl = byId('policy-daily-reserve');
  const ratioEl = byId('policy-large-ratio');
  const lockBadge = byId('policy-lock-badge');
  const unlockBtn = byId('btn-unlock-policy-lock');

  if (autoEl) autoEl.checked = Boolean(cfg.auto_promote_main ?? true);
  if (gainEl) gainEl.value = String(cfg.min_gain ?? 0.8);
  if (resEl) resEl.value = String(cfg.daily_reserve_count ?? 3);
  if (ratioEl) ratioEl.value = String(cfg.large_shape_threshold_ratio ?? 0.95);

  const locked = Boolean(cfg.rollback_locked);
  if (lockBadge) {
    lockBadge.textContent = locked ? '回滚保护锁已激活' : '保护锁正常';
    lockBadge.className = locked ? 'badge badge-crimson' : 'badge badge-emerald';
  }
  if (unlockBtn) unlockBtn.hidden = !(state.isCaptain && locked);
}

function renderSkillsPanel() {
  const data = state.skills || {};
  const rel = data.current_release || data.latest_release || data.release || null;
  const ver = rel?.release_seq ?? data.release_seq ?? 0;
  const stMeta = skillStatusMeta(rel?.status ?? data.status);

  const kitVer = data.contest_kit?.version || '2.5.0';
  if (byId('skills-contest-kit-badge')) {
    byId('skills-contest-kit-badge').textContent = `主战 Skill v${kitVer}`;
  }
  const teamKitLink = byId('link-team-download-kit');
  if (teamKitLink) {
    teamKitLink.textContent = `下载主战技能包 (v${kitVer})`;
    teamKitLink.setAttribute('download', `ascendc-op-contest-kit-v${kitVer}.zip`);
  }
  const onboardKitLink = byId('link-download-contest-kit');
  if (onboardKitLink) {
    onboardKitLink.textContent = `下载主战竞赛技能包 (v${kitVer} ZIP · 含脚本/模板)`;
    onboardKitLink.setAttribute('download', `ascendc-op-contest-kit-v${kitVer}.zip`);
  }
  if (byId('skills-version-badge')) byId('skills-version-badge').textContent = `动态规则 v${ver}`;
  const stEl = byId('skills-status-badge');
  if (stEl) {
    stEl.textContent = stMeta.label;
    stEl.className = `badge badge-${stMeta.variant}`;
  }

  const allRules = data.rules || [];
  const activeRules =
    data.active_rules || allRules.filter((r) => String(r.state || '').toUpperCase() === 'ACTIVE');
  const canaryRules =
    data.canary_rules || allRules.filter((r) => String(r.state || '').toUpperCase() === 'CANARY');
  const conflicts =
    data.conflicts ||
    allRules.filter((r) => Boolean(r.conflict_verify_job_id));
  const reviewRules = allRules.filter(
    (r) => String(r.state || '').toUpperCase() === 'NEEDS_REVIEW'
  );
  const auditRules =
    data.audit_log ||
    data.demoted_rules ||
    allRules.filter((r) => ['DEMOTED', 'AUTO_REJECTED'].includes(String(r.state || '').toUpperCase()));

  // V2 Knowledge Flywheel Hero counters
  if (byId('kb-hero-kit-ver')) byId('kb-hero-kit-ver').textContent = `v${kitVer}`;
  if (byId('kb-hero-dyn-ver')) byId('kb-hero-dyn-ver').textContent = `动态规则 v${ver}`;
  if (byId('kb-stage-review')) byId('kb-stage-review').textContent = String(reviewRules.length);
  if (byId('kb-stage-canary')) byId('kb-stage-canary').textContent = String(canaryRules.length);
  if (byId('kb-stage-active')) byId('kb-stage-active').textContent = String(activeRules.length);
  if (byId('kb-stage-audit')) byId('kb-stage-audit').textContent = String(conflicts.length + auditRules.length);
  if (byId('kb-stat-active-cap')) byId('kb-stat-active-cap').textContent = `${activeRules.length}/25`;

  // Pending captain review queue for LLM-proposed / NEEDS_REVIEW Skill rules
  const reviewList = byId('skills-review-list');
  if (byId('skills-review-count')) byId('skills-review-count').textContent = `${reviewRules.length} 条`;
  clearChildren(reviewList);
  if (reviewRules.length === 0) {
    reviewList?.appendChild(makeEl('div', 'empty-state', '暂无待审核的 AI 规则提案（可点右上角「AI 总结候选规则」生成）'));
  } else {
    for (const r of reviewRules) {
      const card = makeEl('div', 'audit-item is-review-card');
      const head = makeEl('div', 'audit-head');
      const left = makeEl('div', 'op-tags-row');
      const isAvoid = String(r.action || '').toUpperCase() === 'AVOID';
      left.append(
        makeBadge('待队长审核', 'amber'),
        makeBadge(isAvoid ? 'AVOID' : 'DO', isAvoid ? 'crimson' : 'emerald', true)
      );
      const ops = Array.isArray(r.scope?.op_slugs) ? r.scope.op_slugs : [];
      if (ops.length > 0) left.appendChild(makeBadge(ops.join(', '), 'cobalt', true));
      head.append(left, makeEl('span', 'mono num panel-subtitle', r.rule_id || '--'));
      card.append(
        head,
        makeEl('div', 'rule-text', r.rule_text || '--'),
        makeEl('div', 'rule-trigger', `触发：${r.trigger_text || '--'}`)
      );
      if (r.scope?.rationale) {
        card.appendChild(makeEl('div', 'rule-trigger', `AI 依据：${r.scope.rationale}`));
      }
      if (state.isCaptain) {
        const btns = makeEl('div', 'node-controls');
        const appBtn = makeEl('button', 'btn btn-emerald btn-xs', '批准并发布热更新');
        appBtn.type = 'button';
        appBtn.addEventListener('click', async () => {
          appBtn.disabled = true;
          try {
            const res = await apiFetch(`/api/v1/skills/rules/${encodeURIComponent(r.rule_id)}/review`, {
              method: 'POST',
              body: JSON.stringify({ decision: 'approve' }),
            });
            showToast(`已批准并发布动态规则 v${res.release_seq ?? ''}`, 'success');
            loadTeamTab();
          } catch (err) {
            showToast(`批准失败：${err.message}`, 'error');
            appBtn.disabled = false;
          }
        });
        const rejBtn = makeEl('button', 'btn btn-ghost btn-xs', '驳回');
        rejBtn.type = 'button';
        rejBtn.addEventListener('click', async () => {
          rejBtn.disabled = true;
          try {
            await apiFetch(`/api/v1/skills/rules/${encodeURIComponent(r.rule_id)}/review`, {
              method: 'POST',
              body: JSON.stringify({ decision: 'reject' }),
            });
            showToast('已驳回该规则提案', 'success');
            loadTeamTab();
          } catch (err) {
            showToast(`驳回失败：${err.message}`, 'error');
            rejBtn.disabled = false;
          }
        });
        btns.append(appBtn, rejBtn);
        card.appendChild(btns);
      }
      reviewList?.appendChild(card);
    }
  }

  if (byId('skills-active-quota')) {
    byId('skills-active-quota').textContent = `生效规则 ${activeRules.length} / 25`;
  }

  // Active rules utility table
  const tbody = byId('skills-active-tbody');
  clearChildren(tbody);
  if (activeRules.length === 0) {
    const tr = document.createElement('tr');
    const td = makeEl('td', 'empty-state', '暂无已生效的自动提炼规则');
    td.colSpan = 6;
    tr.appendChild(td);
    tbody?.appendChild(tr);
  } else {
    for (const r of activeRules) {
      const tr = document.createElement('tr');
      tr.appendChild(makeEl('td', 'mono num', r.rule_id || '--'));

      const actTd = document.createElement('td');
      const isAvoid = String(r.action || '').toUpperCase() === 'AVOID';
      actTd.appendChild(makeBadge(isAvoid ? 'AVOID' : 'DO', isAvoid ? 'crimson' : 'emerald', true));
      tr.appendChild(actTd);

      const textTd = document.createElement('td');
      textTd.append(
        makeEl('div', 'rule-text', r.rule_text || '--'),
        makeEl('div', 'rule-trigger', `触发：${r.trigger_text || '--'}`)
      );
      tr.appendChild(textTd);

      tr.appendChild(
        makeEl('td', 'mono num', `${r.distinct_ops_count ?? 0} 题 / ${r.evidence_count ?? 0} 证`)
      );
      tr.appendChild(makeEl('td', 'mono num', `${r.win_count ?? 0} / ${r.applied_count ?? 0}`));
      const utilTd = document.createElement('td');
      const uVal = Number(r.utility_score);
      const uWrap = makeEl('div', 'utility-cell');
      uWrap.appendChild(makeEl('span', 'mono num', fmtNum(r.utility_score, 2)));
      const uTrack = makeEl('span', 'utility-track');
      const uFill = makeEl('span', `utility-fill${Number.isFinite(uVal) && uVal < 0 ? ' is-neg' : ''}`);
      const uPct = Number.isFinite(uVal) ? Math.max(8, Math.min(100, Math.round(Math.abs(uVal) * 20))) : 0;
      uFill.style.width = `${uPct}%`;
      uTrack.appendChild(uFill);
      uWrap.appendChild(uTrack);
      utilTd.appendChild(uWrap);
      tr.appendChild(utilTd);
      tbody?.appendChild(tr);
    }
  }

  // Canary rules with n/3 progress bar
  const canaryList = byId('skills-canary-list');
  if (byId('skills-canary-count')) byId('skills-canary-count').textContent = `${canaryRules.length} 条`;
  clearChildren(canaryList);
  if (canaryRules.length === 0) {
    canaryList?.appendChild(makeEl('div', 'empty-state', '当前无灰度验证中的规则'));
  } else {
    for (const r of canaryRules) {
      const card = makeEl('div', 'canary-item');
      const head = makeEl('div', 'canary-head');
      const done = Number(r.canary_runs ?? 0);
      const target = 3;
      head.append(
        makeEl('span', 'mono num', r.rule_id || '--'),
        makeBadge(`灰度 ${done}/${target}`, done >= target ? 'emerald' : 'amber', true)
      );
      const prog = document.createElement('progress');
      prog.className = `meter-progress ${r.canary_fails > 0 ? 'is-crimson' : 'is-amber'}`;
      prog.max = target;
      prog.value = Math.min(target, done);
      card.append(
        head,
        makeEl('div', 'rule-text', r.rule_text || '--'),
        prog,
        makeEl('div', 'rule-trigger mono num', `触发：${r.trigger_text || '--'} · 失败 ${r.canary_fails ?? 0}`)
      );
      canaryList?.appendChild(card);
    }
  }

  // Conflicts + Audit list
  const conflictList = byId('skills-conflict-list');
  const auditList = byId('skills-audit-list');
  clearChildren(conflictList);
  clearChildren(auditList);

  const totalAudit = conflicts.length + auditRules.length;
  if (byId('skills-audit-count')) byId('skills-audit-count').textContent = `${totalAudit} 条`;

  for (const c of conflicts) {
    const item = makeEl('div', 'audit-item');
    const head = makeEl('div', 'audit-head');
    head.append(
      makeEl('span', 'mono num', c.rule_id || '--'),
      makeBadge('NPU A/B 仲裁中', 'cobalt')
    );
    item.append(
      head,
      makeEl('div', 'rule-text', c.rule_text || c.summary || '冲突规则正在 NPU 池中自动验证'),
      makeEl(
        'div',
        'rule-trigger mono num',
        `任务：${c.conflict_verify_job_id ? String(c.conflict_verify_job_id).slice(0, 8) : '待派发'}`
      )
    );
    conflictList?.appendChild(item);
  }

  if (auditRules.length === 0 && conflicts.length === 0) {
    auditList?.appendChild(makeEl('div', 'empty-state', '暂无冲突仲裁或自动降级记录'));
  } else {
    for (const a of auditRules) {
      const item = makeEl('div', 'audit-item');
      const head = makeEl('div', 'audit-head');
      const st = String(a.state || 'DEMOTED').toUpperCase();
      head.append(
        makeEl('span', 'mono num', a.rule_id || '--'),
        makeBadge(st === 'AUTO_REJECTED' ? '自动淘汰' : '自动降级', 'crimson')
      );
      item.append(
        head,
        makeEl('div', 'rule-text', a.rule_text || a.reason || '--'),
        makeEl(
          'div',
          'rule-trigger mono num',
          `反例 ${a.counterexample_count ?? 0} · 失败 ${a.fail_count ?? 0} · ${fmtDateTime(a.updated_at)}`
        )
      );
      auditList?.appendChild(item);
    }
  }
}

function renderConnectedMcpAgentsTable() {
  const tbody = byId('mcp-agents-tbody');
  const countSub = byId('mcp-agents-count-sub');
  const list = Array.isArray(state.connectedAgents) ? state.connectedAgents : [];
  if (countSub) countSub.textContent = `${list.length} 个在线`;
  if (!tbody) return;
  tbody.replaceChildren();

  if (list.length === 0) {
    const tr = el('tr');
    const td = el('td', { class: 'empty-state', colspan: '5', text: '暂无在线 MCP Agent（配置 MCP JSON 后会自动出现在此处）' });
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }

  for (const ag of list) {
    const tr = el('tr');
    const nameTd = el('td');
    const titleWrap = el('div', { class: 'op-name', text: ag.owner_name || '队员' });
    const labelSub = el('div', { class: 'rule-trigger mono', text: ag.label || String(ag.id || '').slice(0, 8) });
    nameTd.append(titleWrap, labelSub);

    const uaTd = el('td', { class: 'mono', text: ag.user_agent || 'MCP Client' });

    const statusTd = el('td');
    const leases = Array.isArray(ag.leases) ? ag.leases : [];
    const statusLabel = leases.length > 0
      ? `认领中 (${leases.map((l) => l.op_slug).join(', ')})`
      : ag.has_active_stream
        ? 'MCP 长连在线'
        : 'MCP 在线';
    statusTd.appendChild(
      el('span', { class: `badge ${leases.length > 0 ? 'badge-cobalt' : 'badge-emerald'}`, text: statusLabel })
    );

    const seenTd = el('td', { class: 'mono num', text: ag.last_seen_at ? fmtRelativeAge(ag.last_seen_at) : '--' });
    const reqTd = el('td', { class: 'mono num', text: String(ag.request_count ?? 0) });

    tr.append(nameTd, uaTd, statusTd, seenTd, reqTd);
    tbody.appendChild(tr);
  }
}

function renderTeamConstellation() {
  const stack = byId('kb-avatar-stack');
  const members = state.members || [];
  const agents = state.connectedAgents || [];
  if (byId('kb-stat-members')) byId('kb-stat-members').textContent = String(members.length);
  if (byId('kb-stat-mcp')) byId('kb-stat-mcp').textContent = String(agents.length);
  if (!stack) return;
  clearChildren(stack);
  if (members.length === 0) {
    stack.appendChild(makeEl('span', 'panel-subtitle', '暂无成员'));
    return;
  }
  const activeOwners = new Set(
    agents.map((a) => String(a.owner_name || a.username || '').trim().toLowerCase()).filter(Boolean)
  );
  const shown = members.slice(0, 7);
  shown.forEach((m, i) => {
    const raw = String(m.display_name || m.username || '?').trim();
    const initial = raw.slice(0, 1).toUpperCase();
    const isOnline =
      Boolean(m.is_online || m.online) ||
      activeOwners.has(String(m.display_name || '').trim().toLowerCase()) ||
      activeOwners.has(String(m.username || '').trim().toLowerCase());
    const pill = makeEl('span', `kb-avatar${isOnline ? ' is-online' : ''} tone-${i % 4}`, initial);
    pill.title = `${raw} · ${fmtRole(m.role)}${isOnline ? ' · MCP 在线' : ''}`;
    stack.appendChild(pill);
  });
  if (members.length > shown.length) {
    stack.appendChild(makeEl('span', 'kb-avatar is-more mono num', `+${members.length - shown.length}`));
  }
}

async function loadTeamTab() {
  const reqs = [
    apiGetOptional('/api/v1/team/members'),
    apiGetOptional('/api/v1/skills/status'),
    state.isCaptain ? apiGetOptional('/api/v1/invites') : Promise.resolve(null),
  ];
  if (state.ops.length === 0) {
    reqs.push(apiGetOptional('/api/v1/workflow/overview'));
  }
  const [membersRes, skillsRes, invitesRes, overviewRes] = await Promise.all(reqs);

  let members = membersRes?.items || (Array.isArray(membersRes) ? membersRes : null);
  if (!members && state.isCaptain) {
    const accRes = await apiGetOptional('/api/v1/accounts');
    members = accRes?.items || [];
  }
  state.members = members || [];
  if (skillsRes) state.skills = skillsRes;
  if (invitesRes) state.invites = invitesRes.items || (Array.isArray(invitesRes) ? invitesRes : []);
  if (overviewRes) {
    if (Array.isArray(overviewRes.connected_agents)) {
      state.connectedAgents = overviewRes.connected_agents;
    }
    const ops = normalizeOpsList(overviewRes);
    if (ops.length > 0) {
      state.ops = ops;
      for (const op of ops) state.opConfigMap.set(op.op_slug, op);
      syncOpDropdowns();
    }
    renderKpiStrip(overviewRes);
  }

  renderMembersTable();
  renderConnectedMcpAgentsTable();
  renderTeamConstellation();
  if (state.isCaptain) renderInvitesTable();
  renderSkillsPanel();

  const boardInput = byId('board-team-name');
  if (boardInput) {
    boardInput.value = state.boardTeamName || '';
    boardInput.disabled = !state.isCaptain;
  }
  const boardSaveBtn = byId('btn-save-board-team');
  if (boardSaveBtn) boardSaveBtn.hidden = !state.isCaptain;

  const sel = byId('policy-op-select');
  if (sel && sel.value) {
    populatePolicyForm(sel.value);
  }
}

/* ================================
   Global Onboarding Modal
   ================================ */
function refreshOnboardingSnippets() {
  const origin = window.location.origin;
  const tok = state.onboardToken || 'apx_YOUR_TOKEN_HERE';

  // 1. 5-line MCP JSON
  const mcpJson = JSON.stringify(
    {
      mcpServers: {
        'ascend-apex': {
          url: `${origin}/api/mcp`,
          headers: { Authorization: `Bearer ${tok}` },
        },
      },
    },
    null,
    2
  );
  if (byId('onboard-mcp-code')) byId('onboard-mcp-code').textContent = mcpJson;

  const shQuote = (s) => `'${String(s ?? '').replace(/'/g, "'\\''")}'`;
  const edgeDownload = `mkdir -p ~/.apex-edge && curl -fsSL ${shQuote(`${origin}/api/v1/edge/apex_edge.py`)} -o ~/.apex-edge/apex_edge.py`;

  // 1b. Primary contest-kit auto-install / auto-update command
  const skillSyncCmd = `${edgeDownload} && APEX_HUB_TOKEN=${shQuote(tok)} python3 ~/.apex-edge/apex_edge.py sync-skill --bundle contest-kit --if-needed --hub-url ${shQuote(origin)}`;
  if (byId('onboard-skill-sync-code')) byId('onboard-skill-sync-code').textContent = skillSyncCmd;

  // 2. NPU runner 1-line background daemon command (pass token via env var to keep CLI/ps clean)
  const devId = Math.max(0, Number.parseInt(byId('onboard-npu-device')?.value || '0', 10) || 0);
  const nodeName = (byId('onboard-npu-name')?.value || `npu-910b-${devId}`).trim() || `npu-910b-${devId}`;
  const npuCmd = `${edgeDownload} && APEX_HUB_TOKEN=${shQuote(tok)} python3 ~/.apex-edge/apex_edge.py run --daemon --role npu --hub-url ${shQuote(origin)} --visibility ${shQuote(state.onboardNpuVis)} --device-id ${devId} --name ${shQuote(nodeName)}`;
  if (byId('onboard-npu-code')) byId('onboard-npu-code').textContent = npuCmd;

  // 3. Local submitter 1-line background daemon command
  const sessPath = (byId('onboard-session-path')?.value || '~/.cannjudge/session.json').trim() || '~/.cannjudge/session.json';
  const subCmd = `${edgeDownload} && APEX_HUB_TOKEN=${shQuote(tok)} python3 ~/.apex-edge/apex_edge.py run --daemon --role submitter --kind ${shQuote(state.onboardSubKind)} --hub-url ${shQuote(origin)} --session ${shQuote(sessPath)}`;
  if (byId('onboard-sub-code')) byId('onboard-sub-code').textContent = subCmd;
}

function setOnboardTab(tab) {
  state.onboardTab = tab;
  document.querySelectorAll('[data-onboard-tab]').forEach((btn) => {
    btn.classList.toggle('is-active', btn.dataset.onboardTab === tab);
  });
  for (const name of ['mcp', 'npu', 'submitter']) {
    const pane = byId(`onboard-pane-${name}`);
    if (pane) pane.hidden = name !== tab;
  }
}

function openOnboardingModal(initialTab = 'mcp') {
  setOnboardTab(initialTab);
  refreshOnboardingSnippets();
  if (byId('onboard-modal')) byId('onboard-modal').hidden = false;
}

function closeOnboardingModal() {
  if (byId('onboard-modal')) byId('onboard-modal').hidden = true;
  state.onboardToken = '';
  if (byId('onboard-token-value')) byId('onboard-token-value').textContent = '';
  if (byId('onboard-token-row')) byId('onboard-token-row').hidden = true;
  if (byId('onboard-token-hint')) {
    byId('onboard-token-hint').textContent = '点击右侧按钮立即生成，并自动回填到下方全部接入配置中';
  }
  refreshOnboardingSnippets();
}

/* ================================
   Periodic Countdown Ticker
   ================================ */
function refreshCountdowns() {
  document.querySelectorAll('[data-lease-expires]').forEach((el) => {
    const iso = el.dataset.leaseExpires;
    const prefix = el.dataset.leasePrefix || '';
    if (!iso) return;
    el.textContent = `${prefix} [${fmtCountdown(iso)}]`;
    if (el.classList.contains('lease-pill')) {
      el.classList.toggle('is-expiring', isLeaseExpiring(iso));
    }
  });
}

/* ================================
   Event Wiring
   ================================ */
function bindEvents() {
  // Theme toggle
  byId('theme-toggle')?.addEventListener('click', () => {
    const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    applyTheme(next, true);
  });

  // Topbar & mobile bottom tabs
  document.querySelectorAll('.nav-tab[data-tab], .mobile-nav-item[data-tab]').forEach((btn) => {
    btn.addEventListener('click', () => activateTab(btn.dataset.tab, true));
  });
  window.addEventListener('hashchange', () => activateTab(resolveHashTab(), false));

  // Multi-team switcher (only visible when >1 team)
  byId('team-switcher')?.addEventListener('change', async (e) => {
    const val = String(e.target.value || '');
    const [spaceId, teamId] = val.split('::');
    if (!spaceId || !teamId) return;
    try {
      await apiFetch('/api/v1/auth/switch-workspace', {
        method: 'POST',
        body: JSON.stringify({ space_id: spaceId, team_id: teamId }),
      });
      showToast('已切换战队工作台', 'success');
      window.location.reload();
    } catch (err) {
      showToast(`切换战队失败：${err.message}`, 'error');
    }
  });

  // Logout
  byId('btn-logout')?.addEventListener('click', async () => {
    try {
      await apiFetch('/api/v1/auth/logout', { method: 'POST', body: JSON.stringify({}) });
    } catch {}
    window.location.replace('/login');
  });

  // Refresh buttons
  byId('btn-refresh-progress')?.addEventListener('click', () => loadProgressTab());
  byId('btn-refresh-compute')?.addEventListener('click', () => loadComputeTab());
  byId('btn-refresh-runs')?.addEventListener('click', () => loadComputeTab());
  byId('btn-refresh-team')?.addEventListener('click', () => loadTeamTab());

  byId('filter-run-op')?.addEventListener('change', () => loadComputeTab());
  byId('filter-run-decision')?.addEventListener('change', () => loadComputeTab());
  byId('filter-run-author')?.addEventListener('input', () => renderRunsTable());

  // Onboarding modal triggers
  byId('btn-open-onboard')?.addEventListener('click', () => openOnboardingModal('mcp'));
  byId('btn-mount-npu')?.addEventListener('click', () => openOnboardingModal('npu'));
  byId('btn-empty-mount-npu')?.addEventListener('click', () => openOnboardingModal('npu'));
  byId('btn-mount-submitter')?.addEventListener('click', () => openOnboardingModal('submitter'));
  byId('btn-close-onboard')?.addEventListener('click', closeOnboardingModal);
  byId('onboard-modal')?.addEventListener('click', (e) => {
    if (e.target === byId('onboard-modal')) closeOnboardingModal();
  });

  document.querySelectorAll('[data-onboard-tab]').forEach((btn) => {
    btn.addEventListener('click', () => setOnboardTab(btn.dataset.onboardTab));
  });

  async function issueQuickToken({ silent = false } = {}) {
    const btn = byId('btn-issue-quick-token');
    if (btn) {
      btn.disabled = true;
      btn.textContent = '签发中...';
    }
    try {
      const label = `console-${state.me?.user?.username || 'agent'}`;
      const res = await apiFetch('/api/v1/onboarding/quick-token', {
        method: 'POST',
        body: JSON.stringify({ label, days: 30 }),
      });
      state.onboardToken = res.token || '';
      if (byId('onboard-token-value')) byId('onboard-token-value').textContent = state.onboardToken;
      if (byId('onboard-token-row')) byId('onboard-token-row').hidden = false;
      if (byId('onboard-token-hint')) {
        byId('onboard-token-hint').textContent = '凭证已自动填入下方全部接入配置（关闭弹窗后不再明文显示）';
      }
      refreshOnboardingSnippets();
      if (!silent) showToast('已生成接入凭证并自动回填', 'success');
      return true;
    } catch (err) {
      showToast(`生成凭证失败：${err.message}`, 'error');
      return false;
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = state.onboardToken ? '重新生成接入凭证' : '生成我的接入凭证';
      }
    }
  }

  byId('btn-issue-quick-token')?.addEventListener('click', () => {
    issueQuickToken({ silent: false });
  });

  byId('btn-copy-quick-token')?.addEventListener('click', () => {
    if (state.onboardToken) copyText(state.onboardToken, '接入凭证已复制');
  });
  byId('btn-copy-mcp-json')?.addEventListener('click', async () => {
    if (!state.onboardToken) {
      const ok = await issueQuickToken({ silent: true });
      if (!ok) return;
    }
    copyText(byId('onboard-mcp-code')?.textContent || '', 'MCP JSON 已复制（已自动填入凭证）');
  });
  byId('btn-copy-skill-sync-cmd')?.addEventListener('click', async () => {
    if (!state.onboardToken) {
      const ok = await issueQuickToken({ silent: true });
      if (!ok) return;
    }
    copyText(
      byId('onboard-skill-sync-code')?.textContent || '',
      '主战技能自动安装/更新命令已复制（已自动填入凭证）'
    );
  });
  byId('btn-copy-npu-cmd')?.addEventListener('click', async () => {
    if (!state.onboardToken) {
      const ok = await issueQuickToken({ silent: true });
      if (!ok) return;
    }
    copyText(byId('onboard-npu-code')?.textContent || '', 'NPU 后台挂载命令已复制（已自动填入凭证）');
  });
  byId('btn-copy-sub-cmd')?.addEventListener('click', async () => {
    if (!state.onboardToken) {
      const ok = await issueQuickToken({ silent: true });
      if (!ok) return;
    }
    copyText(byId('onboard-sub-code')?.textContent || '', '本地提测端后台命令已复制（已自动填入凭证）');
  });

  byId('npu-vis-shared')?.addEventListener('click', () => {
    state.onboardNpuVis = 'team_shared';
    byId('npu-vis-shared')?.classList.add('is-active');
    byId('npu-vis-personal')?.classList.remove('is-active');
    refreshOnboardingSnippets();
  });
  byId('npu-vis-personal')?.addEventListener('click', () => {
    state.onboardNpuVis = 'personal_only';
    byId('npu-vis-personal')?.classList.add('is-active');
    byId('npu-vis-shared')?.classList.remove('is-active');
    refreshOnboardingSnippets();
  });
  byId('onboard-npu-device')?.addEventListener('input', refreshOnboardingSnippets);
  byId('onboard-npu-name')?.addEventListener('input', refreshOnboardingSnippets);

  byId('sub-kind-probe')?.addEventListener('click', () => {
    state.onboardSubKind = 'probe';
    byId('sub-kind-probe')?.classList.add('is-active');
    byId('sub-kind-main')?.classList.remove('is-active');
    refreshOnboardingSnippets();
  });
  byId('sub-kind-main')?.addEventListener('click', () => {
    state.onboardSubKind = 'main';
    byId('sub-kind-main')?.classList.add('is-active');
    byId('sub-kind-probe')?.classList.remove('is-active');
    refreshOnboardingSnippets();
  });
  byId('onboard-session-path')?.addEventListener('input', refreshOnboardingSnippets);

  // Op detail drawer actions
  byId('btn-close-drawer')?.addEventListener('click', closeOpDrawer);
  byId('op-drawer')?.addEventListener('click', (e) => {
    if (e.target === byId('op-drawer')) closeOpDrawer();
  });

  byId('btn-sync-board')?.addEventListener('click', async () => {
    const slug = state.drawerOpSlug;
    if (!slug) return;
    const btn = byId('btn-sync-board');
    if (btn) btn.disabled = true;
    try {
      try {
        await apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(slug)}/sync-board`, {
          method: 'POST',
          body: JSON.stringify({}),
        });
      } catch (err) {
        if (err.status === 404) {
          await apiFetch('/api/v1/workflow/sync-board', {
            method: 'POST',
            body: JSON.stringify({ op_slug: slug }),
          });
        } else {
          throw err;
        }
      }
      showToast('已同步最新看板数据', 'success');
      await openOpDrawer(slug);
      loadProgressTab();
    } catch (err) {
      showToast(`看板同步失败：${err.message}`, 'error');
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  byId('btn-drawer-unlock')?.addEventListener('click', () => {
    const slug = state.drawerOpSlug;
    if (!slug) return;
    askConfirm(
      '解除回滚保护锁',
      `确认解除 ${slug} 的回滚保护锁并恢复自动晋升流程？`,
      async () => {
        try {
          await apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(slug)}/unlock-rollback`, {
            method: 'POST',
            body: JSON.stringify({ reason: 'captain_override' }),
          });
          showToast('已解除回滚保护锁', 'success');
          await openOpDrawer(slug);
          loadProgressTab();
        } catch (err) {
          showToast(`解除失败：${err.message}`, 'error');
        }
      }
    );
  });

  byId('btn-drawer-toggle-promote')?.addEventListener('click', async () => {
    const slug = state.drawerOpSlug;
    if (!slug || !state.drawerDetail) return;
    const cfg = state.drawerDetail.config || state.drawerDetail;
    const nextVal = !Boolean(cfg.auto_promote_main ?? true);
    try {
      await apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(slug)}/config`, {
        method: 'PATCH',
        body: JSON.stringify({ auto_promote_main: nextVal }),
      });
      showToast(nextVal ? '已开启主号自动晋升' : '已暂停主号自动晋升', 'success');
      await openOpDrawer(slug);
      loadProgressTab();
    } catch (err) {
      showToast(`更新失败：${err.message}`, 'error');
    }
  });

  byId('btn-drawer-download-golden')?.addEventListener('click', () => {
    const slug = state.drawerOpSlug;
    if (!slug) return;
    const detail = state.drawerDetail || {};
    const rev = detail.state?.base_rev ?? detail.base_rev ?? 0;
    const bestSnapshotId =
      detail.state?.best_snapshot_id ||
      detail.best_snapshot_id ||
      detail.golden_snapshot?.id ||
      null;
    const link = document.createElement('a');
    link.href = bestSnapshotId
      ? `/api/v1/platform/snapshots/${encodeURIComponent(bestSnapshotId)}/download`
      : `/api/v1/workflow/ops/${encodeURIComponent(slug)}/snapshots/${encodeURIComponent(rev)}/download`;
    link.download = `${slug}-rev${rev}.tar.gz`;
    document.body.appendChild(link);
    link.click();
    link.remove();
  });

  // Diff & Confirm modals
  byId('btn-close-diff')?.addEventListener('click', () => {
    if (byId('diff-modal')) byId('diff-modal').hidden = true;
  });
  byId('diff-modal')?.addEventListener('click', (e) => {
    if (e.target === byId('diff-modal')) byId('diff-modal').hidden = true;
  });

  byId('btn-confirm-cancel')?.addEventListener('click', closeConfirm);
  byId('confirm-modal')?.addEventListener('click', (e) => {
    if (e.target === byId('confirm-modal')) closeConfirm();
  });
  byId('btn-confirm-ok')?.addEventListener('click', async () => {
    const fn = state.confirmHandler;
    closeConfirm();
    if (fn) await fn();
  });

  // Direct add member form (Captain)
  byId('btn-toggle-add-member')?.addEventListener('click', () => {
    const form = byId('member-add-form');
    if (!form) return;
    form.hidden = !form.hidden;
    if (!form.hidden) byId('add-member-username')?.focus();
  });

  byId('btn-cancel-add-member')?.addEventListener('click', () => {
    const form = byId('member-add-form');
    if (form) {
      form.reset();
      form.hidden = true;
    }
  });

  byId('member-add-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!state.isCaptain) return;
    const username = (byId('add-member-username')?.value || '').trim().toLowerCase();
    const displayName = (byId('add-member-display')?.value || '').trim();
    const password = byId('add-member-password')?.value || '';
    const role = byId('add-member-role')?.value || 'contributor';
    const btn = byId('btn-submit-add-member');
    if (btn) btn.disabled = true;
    try {
      await apiFetch('/api/v1/accounts', {
        method: 'POST',
        body: JSON.stringify({
          username,
          display_name: displayName,
          password,
          role,
        }),
      });
      showToast(`已添加成员 ${displayName}（${username}）`, 'success');
      const form = byId('member-add-form');
      if (form) {
        form.reset();
        form.hidden = true;
      }
      loadTeamTab();
    } catch (err) {
      showToast(`添加成员失败：${err.message}`, 'error');
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  // Team invites
  byId('invite-create-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const role = byId('invite-role-select')?.value || 'contributor';
    const maxUses = Math.max(1, Number(byId('invite-max-uses')?.value || 10));
    const days = Math.max(1, Number(byId('invite-days')?.value || 7));
    const btn = byId('btn-create-invite');
    if (btn) btn.disabled = true;
    try {
      const created = await apiFetch('/api/v1/invites', {
        method: 'POST',
        body: JSON.stringify({
          role,
          max_uses: maxUses,
          expires_hours: days * 24,
        }),
      });
      const url = created.invite_url || `${window.location.origin}/join/${created.code}`;
      if (byId('invite-result-url')) byId('invite-result-url').textContent = url;
      if (byId('invite-result-box')) byId('invite-result-box').hidden = false;
      await copyText(url, '邀请链接已生成并复制到剪贴板');
      loadTeamTab();
    } catch (err) {
      showToast(`生成邀请链接失败：${err.message}`, 'error');
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  byId('btn-copy-invite-url')?.addEventListener('click', () => {
    const url = byId('invite-result-url')?.textContent || '';
    if (url) copyText(url, '邀请链接已复制');
  });

  // KPI quick board bind / sync button
  byId('btn-kpi-board-action')?.addEventListener('click', async () => {
    if (!state.boardTeamName) {
      activateTab('team');
      setTimeout(() => byId('board-team-name')?.focus(), 80);
      return;
    }
    const btn = byId('btn-kpi-board-action');
    if (btn) {
      btn.disabled = true;
      btn.textContent = '同步中...';
    }
    try {
      const res = await apiFetch('/api/v1/workflow/sync-board', {
        method: 'POST',
        body: JSON.stringify({}),
      });
      if (res?.team_rank) {
        showToast(`榜单已同步：当前总榜 #${res.team_rank}`, 'success');
      } else if (Array.isArray(res?.errors) && res.errors.length > 0) {
        showToast(`同步完成（部分提示：${res.errors[0]}）`, 'warn');
      } else {
        showToast('已完成 10 题线上看板同步', 'success');
      }
      await loadProgressTab();
    } catch (err) {
      showToast(`同步榜单失败：${err.message}`, 'error');
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = state.boardTeamName ? '同步榜单' : '绑定队名';
      }
    }
  });

  // Board team name binding (Tab 3)
  byId('board-config-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!state.isCaptain) return;
    const teamName = (byId('board-team-name')?.value || '').trim();
    const btn = byId('btn-save-board-team');
    if (btn) {
      btn.disabled = true;
      btn.textContent = '同步中...';
    }
    try {
      const res = await apiFetch('/api/v1/workflow/board-config', {
        method: 'PUT',
        body: JSON.stringify({ board_team_name: teamName, sync_now: Boolean(teamName) }),
      });
      state.boardTeamName = res?.board_team_name || '';
      const sr = res?.sync_result;
      if (!teamName) {
        showToast('已清除线上榜单队名绑定', 'info');
      } else if (sr?.team_rank) {
        showToast(`已绑定「${teamName}」，同步总榜 #${sr.team_rank}`, 'success');
      } else if (Array.isArray(sr?.errors) && sr.errors.length > 0) {
        showToast(`已保存队名「${teamName}」，同步提示：${sr.errors[0]}`, 'warn');
      } else {
        showToast(`已保存队名「${teamName}」并触发榜单同步`, 'success');
      }
      await loadProgressTab();
      const selSlug = byId('policy-op-select')?.value;
      if (selSlug) populatePolicyForm(selSlug);
      if (state.drawerOpSlug) await openOpDrawer(state.drawerOpSlug);
    } catch (err) {
      showToast(`保存榜单队名失败：${err.message}`, 'error');
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = '保存并同步';
      }
    }
  });

  // Policy config
  byId('policy-op-select')?.addEventListener('change', (e) => {
    populatePolicyForm(e.target.value);
  });

  byId('policy-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!state.isCaptain) return;
    const slug = byId('policy-op-select')?.value;
    if (!slug) return;
    const saveBtn = byId('btn-save-policy');
    if (saveBtn) {
      saveBtn.disabled = true;
      saveBtn.textContent = '保存并刷新中...';
    }
    const payload = {
      auto_promote_main: Boolean(byId('policy-auto-promote')?.checked),
      min_gain: Number(byId('policy-min-gain')?.value || 0.8),
      daily_reserve_count: Number(byId('policy-daily-reserve')?.value || 3),
      large_shape_threshold_ratio: Number(byId('policy-large-ratio')?.value || 0.95),
    };
    try {
      await apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(slug)}/config`, {
        method: 'PATCH',
        body: JSON.stringify(payload),
      });
      await loadProgressTab();
      populatePolicyForm(slug);
      if (state.drawerOpSlug === slug) await openOpDrawer(slug);
      showToast(`已保存 ${slug} 策略并自动刷新该题战局`, 'success');
    } catch (err) {
      showToast(`保存策略失败：${err.message}`, 'error');
    } finally {
      if (saveBtn) {
        saveBtn.disabled = false;
        saveBtn.textContent = '保存策略配置';
      }
    }
  });

  byId('btn-unlock-policy-lock')?.addEventListener('click', () => {
    const slug = byId('policy-op-select')?.value;
    if (!slug) return;
    askConfirm('解除回滚保护锁', `确认解除 ${slug} 的回滚保护锁？`, async () => {
      try {
        await apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(slug)}/unlock-rollback`, {
          method: 'POST',
          body: JSON.stringify({ reason: 'captain_override' }),
        });
        showToast('回滚保护锁已解除', 'success');
        await loadProgressTab();
        populatePolicyForm(slug);
      } catch (err) {
        showToast(`解除失败：${err.message}`, 'error');
      }
    });
  });

  // Skills Captain actions
  byId('btn-llm-propose-skill')?.addEventListener('click', async () => {
    const btn = byId('btn-llm-propose-skill');
    if (btn) {
      btn.disabled = true;
      btn.textContent = 'AI 总结中...';
    }
    try {
      const res = await apiFetch('/api/v1/skills/llm-propose', { method: 'POST', body: JSON.stringify({}) });
      const n = Number(res?.proposed_count || 0);
      showToast(n > 0 ? `已生成 ${n} 条待审核 AI 规则提案（批准后才发布）` : (res?.summary || '暂无新提案'), n > 0 ? 'success' : 'info');
      loadTeamTab();
    } catch (err) {
      showToast(`AI 提炼失败：${err.message}`, 'error');
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = 'AI 总结候选规则';
      }
    }
  });

  byId('btn-trigger-evolve')?.addEventListener('click', async () => {
    const btn = byId('btn-trigger-evolve');
    if (btn) btn.disabled = true;
    try {
      await apiFetch('/api/v1/skills/evolve', { method: 'POST', body: JSON.stringify({}) });
      showToast('已触发自动知识演化周期', 'success');
      loadTeamTab();
    } catch (err) {
      showToast(`触发演化失败：${err.message}`, 'error');
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  byId('btn-rollback-skill')?.addEventListener('click', () => {
    const rel = state.skills?.current_release || state.skills?.latest_release || state.skills?.release;
    const currentSeq = Number(rel?.release_seq ?? state.skills?.release_seq ?? 0);
    if (!currentSeq) {
      showToast('当前无可回滚的知识版本', 'warn');
      return;
    }
    const releases = Array.isArray(state.skills?.releases) ? state.skills.releases : [];
    const priorStable = releases
      .filter(
        (r) =>
          Number(r.release_seq) < currentSeq &&
          String(r.status || '').toUpperCase() === 'STABLE'
      )
      .sort((a, b) => Number(b.release_seq) - Number(a.release_seq))[0];
    const targetSeq = priorStable
      ? Number(priorStable.release_seq)
      : currentSeq > 1
        ? currentSeq - 1
        : null;
    if (!targetSeq) {
      showToast('当前已是初始版本，无更早稳定版本可回滚', 'warn');
      return;
    }
    askConfirm(
      '紧急回滚 Skill 知识版本',
      `确认撤销当前 v${currentSeq} 并回退到稳定版本 v${targetSeq}？所有在线 Agent 将在下次拉取时自动回退。`,
      async () => {
        try {
          await apiFetch(`/api/v1/skills/releases/${encodeURIComponent(targetSeq)}/rollback`, {
            method: 'POST',
            body: JSON.stringify({}),
          });
          showToast(`已紧急回滚至 v${targetSeq}`, 'warn');
          loadTeamTab();
        } catch (err) {
          showToast(`回滚失败：${err.message}`, 'error');
        }
      }
    );
  });

  // Escape closes modals / drawer
  window.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    if (!byId('confirm-modal')?.hidden) closeConfirm();
    else if (!byId('diff-modal')?.hidden) byId('diff-modal').hidden = true;
    else if (!byId('onboard-modal')?.hidden) closeOnboardingModal();
    else if (!byId('op-drawer')?.hidden) closeOpDrawer();
  });
}

/* ================================
   Initialize Application
   ================================ */
async function init() {
  applyTheme(loadSavedTheme(), false);
  bindEvents();
  commanderApi = initCommanderModule({
    state,
    apiFetch,
    showToast,
    askConfirm,
    byId,
    makeEl,
    makeBadge,
    clearChildren,
    fmtRelativeAge,
    fmtNum,
  });

  const ok = await bootSession();
  if (!ok) return;

  activateTab(resolveHashTab(), false);
  connectEventStream();

  state.tickTimer = window.setInterval(refreshCountdowns, 15000);
}

init();
