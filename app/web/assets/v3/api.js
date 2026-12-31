export const state = {
  me: null,
  activeWorkspace: null,
  batch: null,
  defaultBatchId: null,
  batches: [],
  isCaptain: false,
  activeView: 'welcome',
  overview: null,
  ops: [],
  rankDays: 7,
};
export const canWrite = () =>
  !!state.batch &&
  !state.batch.read_only &&
  ['maintainer', 'contributor'].includes(state.activeWorkspace?.role);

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

export function batchHeaders(batch) {
  return {
    'X-Apex-Batch': batch.batch_id,
    'X-Apex-Revision': String(batch.revision),
    'X-Apex-Round': String(batch.evaluation_round_id),
  };
}

export async function apiFetch(path, options = {}) {
  const method = (options.method || 'GET').toUpperCase();
  const headers = { ...(options.headers || {}) };
  const user = state.me?.user?.user_id;
  const workspace = state.activeWorkspace;
  if (user && workspace && path.startsWith('/api/v1/')) {
    if (state.batch && !(method === 'GET' && path === '/api/v1/batches'))
      Object.assign(headers, batchHeaders(state.batch));
    headers['X-Apex-Workspace'] = `${user}/${workspace.space_id}/${workspace.team_id}`;
  }
  if (method !== 'GET' && method !== 'HEAD') {
    if (state.batch?.read_only && !path.startsWith('/api/v1/auth/'))
      throw Error('此批次只读，仅供历史查询和复盘。');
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
    if (res.status === 409 && ['BATCH_CHANGED', 'BATCH_READ_ONLY'].includes(data?.code)) {
      const message =
        data.code === 'BATCH_READ_ONLY'
          ? '此批次已转为只读，操作未执行。请重新加载后核对批次。'
          : '此批次的题目或评测阶段已更新，请重新加载后核对。';
      const banner = byId('page-error');
      banner.querySelector('span').textContent = message;
      banner.hidden = false;
      data.message = message;
    }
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
    const msg = data?.message || detailMsg || data?.error?.message || `请求失败 (${res.status})`;
    const err = new Error(String(msg));
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return options.binary ? res.blob() : data;
}

export function download(label, url) {
  return button(label, () => downloadFile(url, url.split('/').at(-1)), 'btn-primary');
}

export async function downloadFile(path, filename) {
  const blob = await apiFetch(path, { binary: true });
  const link = el('a');
  link.href = URL.createObjectURL(blob);
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 30000);
}

export function fmtRole(role) {
  if (role === 'maintainer') return '队长';
  if (role === 'contributor') return '队员';
  if (role === 'reader') return '只读成员';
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

export function send(path, method, body) {
  return apiFetch(path, { method, body: JSON.stringify(body) });
}

export function button(label, run, css = 'btn-soft') {
  const b = el('button', css, label);
  b.type = 'button';
  b.onclick = async () => {
    b.disabled = true;
    try {
      await run();
    } catch (error) {
      showToast(error.message);
    } finally {
      b.disabled = false;
    }
  };
  return b;
}

export function panel(title, ...children) {
  const p = el('section', 'paper block');
  if (title) p.append(el('h2', '', title));
  p.append(...children);
  return p;
}

export function row(...children) {
  const r = el('div', 'row-actions');
  r.append(...children.filter(Boolean));
  return r;
}

export function table(labels, data, empty = '暂无记录') {
  if (!data.length) return el('div', 'empty', empty);
  const wrap = el('div', 'table-scroll');
  const grid = el('table', 'ledger');
  const head = grid.createTHead().insertRow();
  for (const name of labels) head.append(el('th', '', name));
  const body = grid.createTBody();
  for (const values of data) {
    const tr = body.insertRow();
    for (const value of values) tr.insertCell().append(value ?? '—');
  }
  wrap.append(grid);
  return wrap;
}

export function field(label, name, value = '', config = {}) {
  const { options, type = 'text', ...attrs } = config;
  const box = el('label', 'field');
  const input = el(options ? 'select' : type === 'textarea' ? 'textarea' : 'input', 'inp');
  if (options) {
    for (const [key, title] of Object.entries(options)) input.append(new Option(title, key));
  } else if (type === 'textarea') input.rows = 3;
  else input.type = type;
  Object.assign(input, { name, required: true, value: value ?? '' }, attrs);
  box.append(el('span', '', label), input);
  return box;
}

export function choices(label, options, value = '') {
  const select = el('select', 'inp');
  select.setAttribute('aria-label', label);
  for (const [key, title] of Object.entries(options)) select.append(new Option(title, key));
  select.value = value;
  return select;
}

export function opOptions(all = '全部算子') {
  return Object.fromEntries([['', all], ...state.ops.map((o) => [o.op_slug, o.op_slug])]);
}

// Never share a content container across asynchronous tab loads.
export function tabs(titles, active, render) {
  const group = el('div', 'tab-group');
  const strip = el('div', 'switch');
  const body = el('div');
  const select = (key) => {
    for (const item of strip.children)
      item.setAttribute('aria-pressed', String(item.dataset.key === key));
    const pane = el('div', 'pane');
    body.replaceChildren(pane);
    Promise.resolve()
      .then(() => render(key, pane))
      .catch((error) => pane.replaceChildren(el('p', 'c-red', error.message)));
  };
  for (const [key, label] of Object.entries(titles)) {
    const item = button(label, () => select(key), '');
    item.dataset.key = key;
    strip.append(item);
  }
  group.append(strip, body);
  select(Object.hasOwn(titles, active) ? active : Object.keys(titles)[0]);
  return group;
}

export function edit(title, fields, label, save, onSaved) {
  const modal = byId('modal-edit');
  const body = byId('edit-body');
  const submit = byId('edit-submit');
  const cancel = byId('btn-close-edit');
  const error = byId('edit-error');
  const form = byId('edit-form');
  byId('edit-title').textContent = title;
  error.textContent = '';
  body.replaceChildren(...fields);
  submit.hidden = !save;
  submit.textContent = label;
  cancel.textContent = save ? '取消' : '关闭';
  cancel.onclick = () => {
    modal.hidden = true;
    form.onsubmit = null;
    body.replaceChildren();
  };
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (submit.disabled || !save) return;
    const values = Object.fromEntries(new FormData(form));
    for (const input of form.elements) {
      if (input.type === 'number') values[input.name] = input.valueAsNumber;
      if (input.type === 'checkbox') values[input.name] = input.checked;
    }
    submit.disabled = cancel.disabled = true;
    let result;
    try {
      result = await save(values);
    } catch (err) {
      error.textContent = err.message;
      return;
    } finally {
      submit.disabled = cancel.disabled = false;
    }
    cancel.click();
    try {
      await onSaved?.(result);
    } catch (err) {
      showToast('操作已完成，刷新失败。' + err.message);
    }
  };
  modal.hidden = false;
  body.scrollTop = 0;
}

export function query(params) {
  return new URLSearchParams(Object.entries(params).filter(([, v]) => v !== '' && v != null));
}
