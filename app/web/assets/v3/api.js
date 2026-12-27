/* Shared state, API helpers, safe DOM utilities, and formatters for Ascend Apex v3 */

export const state = {
  me: null,
  activeWorkspace: null,
  workspaceEpoch: 0,
  isCaptain: false,
  activeView: 'welcome',
  overview: null,
  ops: [],
  rankDays: 7,
  opFilter: 'all',
  aiMode: 'team',
  aiOpSlug: '',
  aiDeepCouncil: false,
  aiThreadId: null,
  aiRailTab: 'orders',
  councilData: null,
  councilThreadId: null,
  kbStage: 'active',
  kbQuery: '',
  kbProbeOp: '',
  kbSelectedKey: null,
  kbCache: { curation: [], skills: null, entries: [], probes: null, probesError: null },
  researchCache: {
    scopes: [],
    scopeIdx: 0,
    view: 'operator_overview',
    role: 'planning',
    entryId: null,
    offset: 0,
    limit: 20,
    data: null,
    error: null,
  },
  probeOverview: null,
  governanceCache: { status: null, detail: null },
  computeCache: { nodes: null, judge: null, runs: [], runsError: null },
  settingsTab: 'members',
  llmSubTab: 'providers',
  confirmHandler: null,
};

export function resetWorkspaceState() {
  state.workspaceEpoch += 1;
  state.overview = null;
  state.ops = [];
  state.aiOpSlug = '';
  state.aiThreadId = null;
  state.councilData = null;
  state.councilThreadId = null;
  state.kbProbeOp = '';
  state.kbSelectedKey = null;
  state.kbCache = { curation: [], skills: null, entries: [], probes: null, probesError: null };
  state.researchCache = {
    scopes: [],
    scopeIdx: 0,
    view: 'operator_overview',
    role: 'planning',
    entryId: null,
    offset: 0,
    limit: 20,
    data: null,
    error: null,
  };
  state.probeOverview = null;
  state.governanceCache = { status: null, detail: null };
  state.computeCache = { nodes: null, judge: null, runs: [], runsError: null };
  return state.workspaceEpoch;
}

export const byId = (id) => document.getElementById(id);

export function clear(node) {
  if (!node) return;
  while (node.firstChild) node.removeChild(node.firstChild);
}

export function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

export function svgEl(tag, attrs = {}) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [k, v] of Object.entries(attrs)) {
    node.setAttribute(k, String(v));
  }
  return node;
}

export function updateTaskBadge(result) {
  const count = result?.board_count;
  const badge = byId('nav-order-count');
  badge.textContent = count > 99 ? '99+' : String(count ?? '');
  badge.title = count ? `${count} 份工单` : '';
  badge.hidden = !count;
}

export function tagEl(text, colorClass = 'c-muted') {
  return el('span', `tag ${colorClass}`, text);
}

let toastTimer = null;
export function showToast(message) {
  const box = byId('toast');
  if (!box) return;
  box.textContent = String(message || '');
  box.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => box.classList.remove('show'), 2500);
}

export async function copyText(text, label = '已复制') {
  try {
    await navigator.clipboard.writeText(String(text || ''));
    showToast(label);
  } catch {
    showToast('复制失败，请手动选中复制');
  }
}

export async function apiFetch(path, options = {}) {
  const method = (options.method || 'GET').toUpperCase();
  const headers = { ...(options.headers || {}) };
  const user = state.me?.user?.user_id;
  const workspace = state.activeWorkspace;
  if (user && workspace && path.startsWith('/api/v1/')) {
    headers['X-Apex-Workspace'] = `${user}/${workspace.space_id}/${workspace.team_id}`;
  }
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
    if (res.status === 403 && data?.code === 'SESSION_CHANGED') {
      window.location.reload();
    }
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
      data?.message || detailMsg || data?.error?.message || `请求失败 (${res.status})`;
    const err = new Error(String(msg));
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

export async function apiGetOptional(path) {
  try {
    return await apiFetch(path);
  } catch {
    return null;
  }
}

export function councilFetch(path, method = 'GET', body) {
  const uid = state.me?.user?.user_id || '';
  const sid = state.activeWorkspace?.space_id || '';
  const tid = state.activeWorkspace?.team_id || '';
  return apiFetch(`/api/v1/council${path}`, {
    method,
    body: body !== undefined ? JSON.stringify(body) : undefined,
    headers: { 'X-Apex-Council': `${uid}/${sid}/${tid}` },
  });
}

export function fmtRole(role) {
  if (role === 'maintainer') return '队长';
  if (role === 'contributor') return '队员';
  if (role === 'reader') return '成员';
  return role || '成员';
}

export function fmtNum(val, digits = 1) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return '—';
  return Number(val).toFixed(digits);
}

export function fmtRelativeAge(iso) {
  if (!iso) return '—';
  const ts = Date.parse(iso);
  if (Number.isNaN(ts)) return '—';
  const sec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  if (sec < 60) return '刚刚';
  if (sec < 3600) return `${Math.floor(sec / 60)} 分钟前`;
  if (sec < 86400) return `${Math.floor(sec / 3600)} 小时前`;
  return `${Math.floor(sec / 86400)} 天前`;
}

export function greetingText(name) {
  const h = new Date().getHours();
  const prefix = h < 12 ? '早上好' : h < 18 ? '下午好' : '晚上好';
  return `${prefix}，${name || '成员'}`;
}

export function opOrder(slug) {
  const m = String(slug || '').match(/^(\d+)/);
  return m ? Number(m[1]) : 999;
}

export function decisionMeta(decision) {
  const d = String(decision || '').toLowerCase();
  if (d === 'promoted') return { label: '已晋升', cls: 'c-green' };
  if (d === 'queued_main') return { label: '冲榜中', cls: 'c-blue' };
  if (d === 'queued_probe' || d === 'pending') return { label: '探针中', cls: 'c-blue' };
  if (d === 'gate_failed' || d === 'eval_failed') return { label: '门禁失败', cls: 'c-red' };
  if (d === 'probe_rejected' || d === 'rolled_back') return { label: '已回退', cls: 'c-red' };
  if (d === 'no_gain') return { label: '无增益', cls: 'c-orange' };
  if (d === 'needs_rebase') return { label: '需重基线', cls: 'c-orange' };
  if (d === 'calibrate_bench') return { label: '需校准', cls: 'c-orange' };
  return { label: d || '处理中', cls: 'c-muted' };
}

export function bucketStatusMeta(status) {
  const s = String(status || '').toUpperCase();
  if (s === 'SUFFICIENT' || s === 'SEALED') return { label: '已封口', cls: 'c-green' };
  if (s === 'SATURATED') return { label: '已饱和', cls: 'c-purple' };
  if (s === 'BLOCKED') return { label: '阻塞', cls: 'c-red' };
  return { label: 'OPEN', cls: 'c-blue' };
}

export function taskStatusMeta(status) {
  const s = String(status || '').toLowerCase();
  if (s === 'verified') return { label: '已闭环', cls: 'c-green' };
  if (s === 'waiting_evidence') return { label: '待核验', cls: 'c-blue' };
  if (s === 'running' || s === 'acknowledged') return { label: '执行中', cls: 'c-green' };
  if (s === 'queued') return { label: '已入池', cls: 'c-blue' };
  if (s === 'proposed') return { label: '待审批', cls: 'c-orange' };
  if (s === 'failed' || s === 'blocked') return { label: '阻塞', cls: 'c-red' };
  return { label: s || '—', cls: 'c-muted' };
}

export function askConfirm(title, message, onConfirm) {
  byId('confirm-title').textContent = title || '确认操作';
  byId('confirm-msg').textContent = message || '';
  state.confirmHandler = onConfirm;
  byId('modal-confirm').hidden = false;
}
