import { redrawFlow, updateFlow } from './flow.js';
import { initMemberManagement } from './members.js?v=15';

const node = id => document.getElementById(id);
const missing = '—';
const formatNumber = new Intl.NumberFormat('zh-CN');
const formatTime = new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit' });
const formatDate = new Intl.DateTimeFormat('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });

const states = {
  pending: '待审批',
  reviewing: '审核中',
  needs_evidence: '待核验证据',
  disputed: '有冲突',
  accepted: '已通过',
  rejected: '已拒绝',
};

const reasons = {
  RECEIVED: '等待治理 Agent 自动审核',
  SHADOW_REVIEW: '规则已通过，等待发布',
  VERIFIED_IN_SCOPE_EVIDENCE_REQUIRED: '自动核验未匹配证据（可手动强制放行）',
  INDEPENDENT_CROSS_PROBLEM_REPLICATION_REQUIRED: 'L2 需要 2 题独立实测（或手动放行）',
  CONFLICTING_EFFECT: '与现有知识库结论冲突，待裁决',
  EVIDENCE_CONTRADICTS_CLAIM: '实测结果与结论方向冲突',
  SCOPE_UNKNOWN: '适用条件不明确',
  PROTECTED_ENTRY_MATCH: '命中受保护铁律，需维护者手动确认',
  FAMILY_REVIEW_REQUIRED: '算子族变更，需维护者手动审批',
  FAMILY_APPROVED: '维护者已手动批准并发布',
  MAINTAINER_APPROVED: '维护者已手动批准并发布',
  MAINTAINER_MANUAL_OVERRIDE: '维护者已手动强制放行发布',
  MAINTAINER_REJECTED: '维护者已手动拒绝',
};

const operations = {
  propose_claim: '知识候选',
  revise_claim: '知识修订',
  request_promotion: '晋升申请',
  report_conflict: '冲突报告',
  propose_family: '算子族登记',
};

const enforcements = {
  advice: '建议',
  conditional_warn: '条件告警',
  hard_ban: '硬性禁止',
  protected_rule: '受保护规则',
};

const auditActions = {
  'proposal.received': '提交了知识候选',
  'evidence.received': '上传了实测证据',
  'evidence.verified': '核验通过了证据',
  'batch.received': '提交了四问蒸馏批次',
  'verification.recorded': '生成了复验任务',
  'verification.claimed': '认领了复验任务',
  'verification.completed': '提交了复验结果',
  'verification.canceled': '取消了复验任务',
  'verification.dead': '复验任务重试耗尽',
  'release.published': '发布了新版本快照',
  'revision.invalidated': '撤销了历史知识修订',
  'family.approved': '批准了算子族登记',
  'proposal.approved': '审批通过并发布了提案',
  'proposal.rejected': '拒绝了提案',
};

const uuidPattern = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const recentLimit = 20;

// Multi-team connection state (kept strictly in memory)
const connections = [];
const agentAliases = new Map();
let globalAdminToken = '';
let globalTeams = [];
let activeKey = null;
let activityTeamFilter = 'all';
let activeView = 'overview';
let currentFilter = '';
let connFilter = '';
let currentItems = [];
let selectedProposalId = null;
let kbHits = [];
let kbFiltered = [];
let kbSelectedId = null;
let kbGradeFilter = '';
let kbEnfFilter = '';
let lastUpdated = null;
let snapshotRequest;
let lookupRequest;
let connectRequest;
let subviewRequest;
let recordFingerprint = '';
let toastTimer;
let memberManager = null;

function put(id, value) {
  const el = node(id);
  if (el) el.textContent = value;
}

function message(id, value = '') {
  const el = node(id);
  if (!el) return;
  el.textContent = value;
  el.hidden = !value;
}

function showToast(text) {
  const toast = node('toast');
  toast.textContent = text;
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.hidden = true; }, 2200);
}

async function copyText(value, label = '已复制到剪贴板') {
  if (!value) return;
  try {
    await navigator.clipboard.writeText(value);
    showToast(label);
  } catch {
    showToast('复制失败，请手动复制');
  }
}

function activeConn() {
  return connections.find(c => c.key === activeKey) || connections[0] || null;
}

function teamDisplayName(conn) {
  return conn.alias || conn.team_slug || conn.space_slug || conn.team_id.slice(0, 8);
}

function actorLabel(actorId, serverLabel = null) {
  if (!actorId) return '系统 / 未认领';
  const id = String(actorId);
  if (serverLabel) agentAliases.set(id, serverLabel);
  return agentAliases.get(id) || `Agent ${id.slice(0, 8)}`;
}

function animateNumber(element, target, prefix = '') {
  if (!element) return;
  const previous = Number(element.dataset.num);
  element.dataset.num = String(target);
  if (Number.isNaN(previous) || previous === target || matchMedia('(prefers-reduced-motion: reduce)').matches) {
    element.textContent = `${prefix}${formatNumber.format(target)}`;
    return;
  }
  const started = performance.now();
  const duration = 380;
  function step(now) {
    const t = Math.min(1, (now - started) / duration);
    const eased = 1 - Math.pow(1 - t, 3);
    const current = Math.round(previous + (target - previous) * eased);
    element.textContent = `${prefix}${formatNumber.format(current)}`;
    if (t < 1) requestAnimationFrame(step);
  }
  requestAnimationFrame(step);
}

async function request(path, { credential = '', signal, method = 'GET', body } = {}) {
  const timeout = AbortSignal.timeout(8000);
  const headers = { 'X-Apex-Requested-With': 'web' };
  if (credential) headers.Authorization = `Bearer ${credential}`;
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  const response = await fetch(path, {
    method,
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    cache: 'no-store',
    credentials: 'same-origin',
    redirect: 'error',
  });
  if (!response.ok) {
    let detail = '';
    let code = '';
    try {
      const payload = await response.json();
      detail = payload?.error?.message || payload?.detail || payload?.message || '';
      code = payload?.code || '';
    } catch {}
    const error = new Error(detail || 'Hub request failed');
    error.status = response.status;
    error.detail = detail;
    if (code) error.code = code;
    throw error;
  }
  return response.json();
}

async function probe(path, id, unavailable) {
  const chip = node(id);
  if (!chip) return;
  const valueEl = chip.querySelector('.probe-value');
  try {
    const health = await request(path);
    const ready = health.status === 'ok';
    chip.dataset.state = ready ? 'ok' : 'bad';
    valueEl.textContent = ready ? '正常' : unavailable;
  } catch (error) {
    chip.dataset.state = 'bad';
    valueEl.textContent = error.status ? unavailable : '离线';
  }
  const key = id === 'api-status' ? 'api' : 'database';
  updateFlow({ [key]: { label: valueEl.textContent, tone: chip.dataset.state } });
}

function renderStatus(conn) {
  const status = conn.status;
  const counts = {
    pending: status.queue?.pending ?? 0,
    running: status.queue?.running ?? 0,
    completed: status.queue?.completed ?? 0,
    dead: status.queue?.dead ?? 0,
  };
  const total = counts.pending + counts.running + counts.completed + counts.dead;
  animateNumber(node('queue-total'), total);
  put(
    'queue-description',
    counts.pending || counts.running
      ? `${teamDisplayName(conn)} · ${formatNumber.format(counts.pending + counts.running)} 个任务活跃中`
      : `${teamDisplayName(conn)} · 队列空闲`,
  );

  for (const row of document.querySelectorAll('[data-job]')) {
    const job = row.dataset.job;
    animateNumber(row.querySelector('output'), counts[job]);
  }
  for (const seg of document.querySelectorAll('#queue-segmented-bar .seg')) {
    const key = seg.dataset.seg;
    const pct = total > 0 ? (counts[key] / total) * 100 : 0;
    seg.style.width = `${pct}%`;
  }
  animateNumber(node('release-epoch'), status.invalidation_epoch ?? 0);
}

function renderRelease(sequence, manifest) {
  const numEl = node('release-number');
  if (sequence) {
    animateNumber(numEl, sequence, '#');
  } else {
    delete numEl.dataset.num;
    numEl.textContent = missing;
  }

  const sig = node('release-signature');
  sig.dataset.signed = String(Boolean(manifest?.signature));
  sig.textContent = manifest
    ? (manifest.signature ? `${manifest.signature.algorithm || 'Ed25519'} 已签名` : '未签名')
    : (sequence ? '读取中' : '尚未发布');

  put('release-caption', sequence ? '' : '尚未发布');
  const parentEl = node('release-parent');
  if (manifest?.parent_seq) {
    parentEl.textContent = `← #${manifest.parent_seq}`;
    parentEl.hidden = false;
  } else {
    parentEl.hidden = true;
  }

  if (manifest) {
    animateNumber(node('release-entries'), manifest.entries.length);
    animateNumber(node('release-families'), manifest.families?.length ?? 0);
    put('release-hash', manifest.manifest_hash.slice(0, 18));
    node('release-hash').title = manifest.manifest_hash;
    const copyBtn = node('copy-hash-button');
    copyBtn.hidden = false;
    copyBtn.dataset.copy = manifest.manifest_hash;
    const rollbackBtn = node('rollback-button');
    rollbackBtn.hidden = !(activeConn()?.status?.can_maintain && sequence > 0);
  } else {
    put('release-entries', missing);
    put('release-families', missing);
    put('release-hash', missing);
    node('copy-hash-button').hidden = true;
    node('rollback-button').hidden = true;
  }
}

function reasonText(reason) {
  return reasons[reason] ?? reason ?? missing;
}

function dateText(value) {
  return value ? formatDate.format(new Date(value)) : missing;
}

function makeKV(label, contentNode) {
  const wrapper = document.createElement('div');
  const dt = document.createElement('dt');
  dt.textContent = label;
  const dd = document.createElement('dd');
  if (typeof contentNode === 'string') dd.textContent = contentNode;
  else dd.append(contentNode);
  wrapper.append(dt, dd);
  return wrapper;
}

function openDrawer({ eyebrow, title, bodyNodes, navigable = false }) {
  put('drawer-eyebrow', eyebrow);
  put('drawer-title', title);
  node('drawer-prev').hidden = !navigable;
  node('drawer-next').hidden = !navigable;
  node('drawer-body').replaceChildren(...bodyNodes);
  node('drawer-backdrop').hidden = false;
  const drawer = node('detail-drawer');
  drawer.setAttribute('aria-hidden', 'false');
  drawer.classList.add('is-open');
}

function closeDrawer() {
  selectedProposalId = null;
  for (const row of node('proposal-rows').querySelectorAll('tr')) row.dataset.selected = 'false';
  node('drawer-backdrop').hidden = true;
  const drawer = node('detail-drawer');
  drawer.setAttribute('aria-hidden', 'true');
  drawer.classList.remove('is-open');
}

function showProposalDrawer(proposal) {
  selectedProposalId = proposal.proposal_id;
  for (const row of node('proposal-rows').querySelectorAll('tr')) {
    row.dataset.selected = String(row.dataset.proposal === selectedProposalId);
  }

  const nodes = [];
  if (proposal.title) {
    const statement = document.createElement('p');
    statement.className = 'drawer-statement';
    statement.textContent = proposal.title;
    nodes.push(statement);
  }

  const idWrap = document.createDocumentFragment();
  const code = document.createElement('code');
  code.textContent = proposal.proposal_id;
  const copyBtn = document.createElement('button');
  copyBtn.type = 'button';
  copyBtn.className = 'copy-chip';
  copyBtn.textContent = '复制';
  copyBtn.addEventListener('click', () => copyText(proposal.proposal_id, '已复制候选 UUID'));
  idWrap.append(code, copyBtn);

  const badge = document.createElement('span');
  badge.className = 'badge';
  badge.dataset.status = proposal.status;
  badge.textContent = states[proposal.status] ?? proposal.status;

  const dl = document.createElement('dl');
  dl.className = 'drawer-kv';
  dl.append(
    makeKV('候选 UUID', idWrap),
    makeKV('治理状态', badge),
    makeKV('提交 Agent', actorLabel(proposal.actor_id)),
    makeKV('操作类型', operations[proposal.operation] ?? proposal.operation ?? missing),
    makeKV('处理原因', reasonText(proposal.reason_code)),
    makeKV('收件时间', dateText(proposal.created_at)),
    makeKV('发布版本', proposal.published_release ? `#${proposal.published_release}` : '尚未发布'),
  );
  if (proposal.subject) dl.append(makeKV('作用对象', proposal.subject));
  nodes.push(dl);

  const active = activeConn();
  if (active?.status?.can_maintain && proposal.status !== 'accepted') {
    const bar = document.createElement('div');
    bar.className = 'drawer-actions-bar';
    if (proposal.status !== 'rejected') {
      const approveBtn = document.createElement('button');
      approveBtn.type = 'button';
      approveBtn.className = 'button button-glow button-sm';
      approveBtn.textContent = proposal.operation === 'propose_family' ? '批准算子族' : '通过并发布';
      approveBtn.addEventListener('click', () => (
        proposal.operation === 'propose_family'
          ? runApproveFamily(proposal.proposal_id)
          : runApproveProposal(proposal.proposal_id)
      ));
      bar.append(approveBtn);

      const rejectBtn = document.createElement('button');
      rejectBtn.type = 'button';
      rejectBtn.className = 'button button-danger-ghost button-sm';
      rejectBtn.textContent = '拒绝';
      rejectBtn.addEventListener('click', () => runRejectProposal(proposal.proposal_id));
      bar.append(rejectBtn);
    }
    if (proposal.status !== 'pending' && proposal.status !== 'reviewing') {
      const requeueBtn = document.createElement('button');
      requeueBtn.type = 'button';
      requeueBtn.className = 'button button-ghost button-sm';
      requeueBtn.textContent = '重新入队';
      requeueBtn.addEventListener('click', () => runRequeue(proposal.proposal_id));
      bar.append(requeueBtn);
    }
    if (bar.childElementCount) nodes.push(bar);
  }

  const idx = currentItems.findIndex(item => item.proposal_id === proposal.proposal_id);
  openDrawer({
    eyebrow: 'PROPOSAL INSPECTOR',
    title: operations[proposal.operation] || '候选详情',
    bodyNodes: nodes,
    navigable: idx >= 0 && currentItems.length > 1,
  });
}

function stepProposal(delta) {
  if (!selectedProposalId || !currentItems.length) return;
  const idx = currentItems.findIndex(item => item.proposal_id === selectedProposalId);
  if (idx < 0) return;
  const next = currentItems[(idx + delta + currentItems.length) % currentItems.length];
  showProposalDrawer(next);
}

function recordRow(proposal) {
  const row = document.createElement('tr');
  row.dataset.proposal = proposal.proposal_id;
  row.dataset.selected = String(proposal.proposal_id === selectedProposalId);
  row.addEventListener('click', () => showProposalDrawer(proposal));

  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'candidate-link';
  button.dataset.proposal = proposal.proposal_id;

  const title = document.createElement('span');
  title.className = 'record-title';
  title.textContent = proposal.title || operations[proposal.operation] || '知识候选';

  const meta = document.createElement('span');
  meta.className = 'record-id';
  meta.textContent = [
    proposal.actor_id ? actorLabel(proposal.actor_id) : '',
    operations[proposal.operation],
    proposal.subject,
    proposal.proposal_id.slice(0, 8),
  ].filter(Boolean).join(' · ');

  button.append(title, meta);
  row.insertCell().append(button);

  const badge = document.createElement('span');
  badge.className = 'badge';
  badge.dataset.status = proposal.status;
  badge.textContent = states[proposal.status] ?? proposal.status;
  row.insertCell().append(badge);

  const reason = row.insertCell();
  reason.className = 'record-reason';
  reason.textContent = reasonText(proposal.reason_code);

  const timestamp = document.createElement('time');
  timestamp.dateTime = proposal.created_at;
  timestamp.textContent = dateText(proposal.created_at);
  row.insertCell().append(timestamp);
  return row;
}

function renderRecords(items, filter) {
  currentItems = items;
  const fingerprint = JSON.stringify(items);
  if (fingerprint !== recordFingerprint) {
    node('proposal-rows').replaceChildren(...items.map(recordRow));
    recordFingerprint = fingerprint;
  }
  const active = activeConn();
  node('records').hidden = items.length === 0;
  node('candidate-empty').hidden = items.length > 0;
  put('candidate-empty-text', filter ? `当前没有处于「${states[filter]}」状态的候选。` : '当前团队尚无候选记录。');
  const teamPrefix = active ? `${teamDisplayName(active)} · ` : '';
  put('candidate-count', filter ? `${teamPrefix}最近 ${items.length} 条 · ${states[filter]}` : `${teamPrefix}最近 ${items.length} 条治理候选`);
}

function formatAgo(iso) {
  if (!iso) return '从未连接';
  const sec = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 1000));
  if (sec < 30) return '刚刚';
  if (sec < 3600) return `${Math.floor(sec / 60)} 分钟前`;
  if (sec < 86400) return `${Math.floor(sec / 3600)} 小时前`;
  return dateText(iso);
}

function approvalGuideFor(proposal) {
  if (proposal.operation === 'propose_family') {
    return '新增 / 更新算子族模板，点「批准算子族」立即生效并生成新版本。';
  }
  if (proposal.status === 'needs_evidence') {
    return '关联的实测证据尚未人工核验。点「通过并发布」会自动核验证据并直接合入知识库。';
  }
  if (proposal.status === 'disputed') {
    return '与现有知识条目存在冲突，建议先去知识库撤销冲突旧条后再通过，或直接拒绝。';
  }
  return '新提交的知识提案，确认内容无误后点「通过并发布」即可生效。';
}

function renderApprovalInbox(records = []) {
  const listEl = node('approval-inbox-list');
  const emptyEl = node('approval-inbox-empty');
  const countEl = node('approval-inbox-count');
  const tabBadge = node('proposals-tab-badge');
  if (!listEl || !emptyEl) return;

  const active = activeConn();
  const canMaintain = Boolean(active?.status?.can_maintain);
  const actionable = (records || []).filter(item => !['accepted', 'rejected'].includes(item.status));

  if (countEl) countEl.textContent = `${actionable.length} 项待办`;
  if (tabBadge) {
    tabBadge.hidden = actionable.length === 0;
    tabBadge.textContent = String(actionable.length);
  }

  if (!actionable.length) {
    listEl.replaceChildren();
    listEl.hidden = true;
    emptyEl.hidden = false;
    return;
  }

  emptyEl.hidden = true;
  listEl.hidden = false;
  listEl.replaceChildren(...actionable.map(item => {
    const card = document.createElement('article');
    card.className = 'approval-card';

    const top = document.createElement('div');
    top.className = 'approval-card-top';
    const titleWrap = document.createElement('div');
    titleWrap.className = 'approval-card-title-wrap';
    const title = document.createElement('h3');
    title.className = 'approval-card-title';
    title.textContent = item.title || operations[item.operation] || '知识提案';
    const pills = document.createElement('div');
    pills.className = 'approval-card-pills';
    const stBadge = document.createElement('span');
    stBadge.className = 'badge';
    stBadge.dataset.status = item.status;
    stBadge.textContent = states[item.status] ?? item.status;
    const opPill = document.createElement('span');
    opPill.className = 'approval-op-pill';
    opPill.textContent = operations[item.operation] ?? item.operation ?? '提案';
    pills.append(stBadge, opPill);
    titleWrap.append(title, pills);
    top.append(titleWrap);

    const guide = document.createElement('p');
    guide.className = 'approval-card-guide';
    guide.textContent = approvalGuideFor(item);

    const footer = document.createElement('div');
    footer.className = 'approval-card-footer';
    const meta = document.createElement('span');
    meta.className = 'approval-card-meta';
    meta.textContent = [
      `提交者：${actorLabel(item.actor_id)}`,
      item.subject ? `对象：${item.subject}` : '',
      dateText(item.created_at),
    ].filter(Boolean).join(' · ');

    const actions = document.createElement('div');
    actions.className = 'approval-card-actions';
    if (canMaintain) {
      const approveBtn = document.createElement('button');
      approveBtn.type = 'button';
      approveBtn.className = 'button button-glow button-sm';
      approveBtn.textContent = item.operation === 'propose_family' ? '批准算子族' : '通过并发布';
      approveBtn.addEventListener('click', () => (
        item.operation === 'propose_family'
          ? runApproveFamily(item.proposal_id)
          : runApproveProposal(item.proposal_id)
      ));

      const rejectBtn = document.createElement('button');
      rejectBtn.type = 'button';
      rejectBtn.className = 'button button-danger-ghost button-sm';
      rejectBtn.textContent = '拒绝';
      rejectBtn.addEventListener('click', () => runRejectProposal(item.proposal_id));

      actions.append(approveBtn, rejectBtn);
    }
    const detailBtn = document.createElement('button');
    detailBtn.type = 'button';
    detailBtn.className = 'button button-ghost button-sm';
    detailBtn.textContent = '详情';
    detailBtn.addEventListener('click', () => showProposalDrawer(item));
    actions.append(detailBtn);

    footer.append(meta, actions);
    card.append(top, guide, footer);
    return card;
  }));
}

function renderConnectionsPanel(conn) {
  const listEl = node('ws-connections-list');
  const emptyEl = node('ws-connections-empty');
  const statOnline = node('ws-stat-online');
  const statOnlineSub = node('ws-stat-online-sub');
  const subtitle = node('conn-panel-subtitle');
  if (!listEl || !emptyEl) return;

  const data = conn?.connections;
  const items = data?.items || [];
  const summary = data?.summary || { total: 0, online: 0, recent: 0, web_online: 0, token_online: 0 };
  const canMaintain = Boolean(conn?.status?.can_maintain);

  if (statOnline) {
    statOnline.textContent = `${summary.online} 个在线`;
  }
  if (statOnlineSub) {
    statOnlineSub.textContent = `网页 ${summary.web_online} · Agent/Skill ${summary.token_online}（近期 ${summary.recent}）`;
  }
  if (subtitle) {
    subtitle.textContent = `共 ${summary.total} 个有效凭据/会话 · 当前在线 ${summary.online} 个，近期活跃 ${summary.recent} 个（5 分钟内有交互记为在线）。`;
  }

  const filtered = items.filter(it => {
    if (connFilter === 'online') return it.online_state === 'online' || it.online_state === 'recent';
    if (connFilter === 'token') return it.kind === 'token';
    if (connFilter === 'web') return it.kind === 'web';
    return true;
  });

  if (!filtered.length) {
    listEl.replaceChildren();
    listEl.hidden = true;
    emptyEl.hidden = false;
    emptyEl.textContent = items.length
      ? '当前筛选条件下没有匹配连接，试试点「全部」。'
      : '暂无活跃连接记录。成员登录网页或用 Token 调用 API 后会立即显示在这里。';
    return;
  }

  emptyEl.hidden = true;
  listEl.hidden = false;
  const stateLabels = { online: '在线', recent: '近期活跃', offline: '离线', never: '从未连接' };

  listEl.replaceChildren(...filtered.map(it => {
    const row = document.createElement('div');
    row.className = `conn-row conn-state-${it.online_state || 'never'}`;

    const left = document.createElement('div');
    left.className = 'conn-row-left';

    const statusBadge = document.createElement('span');
    statusBadge.className = `conn-status-pill state-${it.online_state || 'never'}`;
    const dot = document.createElement('span');
    dot.className = `online-dot state-${it.online_state || 'never'}`;
    statusBadge.append(dot, document.createTextNode(stateLabels[it.online_state] || '离线'));

    const info = document.createElement('div');
    info.className = 'conn-row-info';
    const titleLine = document.createElement('div');
    titleLine.className = 'conn-row-title-line';
    const nameEl = document.createElement('strong');
    nameEl.className = 'conn-row-name';
    nameEl.textContent = it.label || (it.kind === 'web' ? it.owner_username : '未命名 Token');
    const kindTag = document.createElement('span');
    kindTag.className = `conn-kind-tag kind-${it.kind}`;
    kindTag.textContent = it.kind === 'web' ? '网页登录' : 'API Token';
    titleLine.append(nameEl, kindTag);
    if (it.kind === 'token' && it.owner_name) {
      const ownerTag = document.createElement('span');
      ownerTag.className = 'conn-owner-tag';
      ownerTag.textContent = `归属：${it.owner_name}`;
      titleLine.append(ownerTag);
    }
    if (it.is_current) {
      const meTag = document.createElement('span');
      meTag.className = 'member-self-pill';
      meTag.textContent = '当前设备';
      titleLine.append(meTag);
    }

    const metaLine = document.createElement('div');
    metaLine.className = 'conn-row-meta';
    const parts = [
      it.client_name || (it.kind === 'web' ? '网页控制台' : 'Skill / API'),
      it.client_ip ? `IP: ${it.client_ip}` : '',
      it.action_label ? `最近：${it.action_label}` : '',
      it.kind === 'token' ? `累计调用 ${it.request_count ?? 0} 次` : '',
    ].filter(Boolean);
    metaLine.textContent = parts.join(' · ');

    info.append(titleLine, metaLine);
    left.append(statusBadge, info);

    const right = document.createElement('div');
    right.className = 'conn-row-right';
    const timeEl = document.createElement('span');
    timeEl.className = 'conn-row-time';
    timeEl.textContent = formatAgo(it.last_seen_at);
    right.append(timeEl);

    if (canMaintain && it.kind === 'token' && !it.is_current) {
      const revokeBtn = document.createElement('button');
      revokeBtn.type = 'button';
      revokeBtn.className = 'button button-danger-ghost button-xs';
      revokeBtn.textContent = '断开吊销';
      revokeBtn.addEventListener('click', () => {
        if (!confirm(`确定吊销「${it.label}」？吊销后该设备会立即无法连接 Hub。`)) return;
        runMaintainerAction(`/api/v1/maintainer/members/${it.id}/revoke`, undefined, `已吊销「${it.label}」`);
      });
      right.append(revokeBtn);
    }

    row.append(left, right);
    return row;
  }));
}

function renderWorkspaceHome(records = null) {
  const conn = activeConn();
  const sess = memberManager?.getSessionState?.();
  const summary = memberManager?.getSummary?.() || {};
  const user = sess?.user;
  const ws = sess?.active_workspace;

  const greetingEl = node('ws-greeting');
  if (greetingEl) {
    greetingEl.textContent = user ? `你好，${user.display_name || user.username}` : '概览';
  }
  const ctxEl = node('ws-context');
  if (ctxEl) {
    if (conn) {
      const roleMap = { reader: '只读成员', contributor: '算子研发', maintainer: '团队维护者' };
      const roleStr = ws?.role ? ` · ${roleMap[ws.role] || ws.role}` : (conn.status?.can_maintain ? ' · 维护者' : '');
      ctxEl.textContent = `当前团队：${conn.space_slug} / ${conn.team_slug}${roleStr}`;
    } else {
      ctxEl.textContent = '正在加载工作区...';
    }
  }

  const addAccBtn = node('ws-add-account-btn');
  if (addAccBtn) addAccBtn.hidden = !Boolean(conn?.status?.can_maintain);

  const originEl = node('ws-origin-code');
  if (originEl) originEl.textContent = window.location.origin;

  renderConnectionsPanel(conn);

  // Stat: Knowledge Release
  const relEl = node('ws-stat-release');
  const relSubEl = node('ws-stat-release-sub');
  if (relEl && conn?.status) {
    const seq = conn.status.head_seq ?? 0;
    relEl.textContent = seq > 0 ? `Release #${seq}` : '暂无发布';
    if (relSubEl) {
      const count = conn.manifest?.entries?.length;
      relSubEl.textContent = count != null ? `已发布 ${count} 条知识` : '点击浏览知识库';
    }
  }

  // Stat: Pending Proposals
  const pendEl = node('ws-stat-pending');
  const pendSubEl = node('ws-stat-pending-sub');
  if (pendEl && conn?.status) {
    const counts = conn.flow?.proposals || conn.status.proposal_counts || {};
    const pendingTotal = (counts.pending || 0) + (counts.reviewing || 0) + (counts.needs_evidence || 0) + (counts.disputed || 0);
    pendEl.textContent = `${pendingTotal} 项`;
    if (pendSubEl) {
      pendSubEl.textContent = pendingTotal > 0 ? '点击进入审批中心处理' : '全部已处理完毕';
    }
  }

  // Stat: Team accounts & active tokens (combined card)
  const accEl = node('ws-stat-accounts');
  const tokEl = node('ws-stat-tokens');
  if (accEl) {
    if (summary.accountsSummary) {
      accEl.textContent = `${summary.accountsSummary.active} 人`;
    } else {
      accEl.textContent = conn?.status?.can_maintain ? '—' : '团队成员';
    }
  }
  if (tokEl) {
    if (summary.membersSummary) {
      const activeTokens = (summary.membersSummary.active || 0) + (summary.membersSummary.expiring_soon || 0);
      tokEl.textContent = `活跃 API Token ${activeTokens} 把`;
    } else {
      tokEl.textContent = '点击管理账号与凭据';
    }
  }

  // Recent proposals compact list (max 5)
  const listEl = node('ws-recent-list');
  const emptyEl = node('ws-recent-empty');
  if (listEl && emptyEl && Array.isArray(records)) {
    const top = records.slice(0, 5);
    if (!top.length) {
      listEl.hidden = true;
      emptyEl.hidden = false;
    } else {
      emptyEl.hidden = true;
      listEl.hidden = false;
      listEl.replaceChildren(...top.map(item => {
        const li = document.createElement('li');
        li.className = 'ws-recent-item';
        const main = document.createElement('div');
        main.className = 'ws-recent-main';
        const title = document.createElement('span');
        title.className = 'ws-recent-title';
        title.textContent = item.title || operations[item.operation] || String(item.proposal_id).slice(0, 8);
        const sub = document.createElement('span');
        sub.className = 'ws-recent-sub';
        sub.textContent = `${actorLabel(item.actor_id)} · ${dateText(item.created_at)}`;
        main.append(title, sub);
        const badge = document.createElement('span');
        badge.className = 'badge';
        badge.dataset.status = item.status;
        badge.textContent = states[item.status] ?? item.status ?? missing;
        li.append(main, badge);
        li.addEventListener('click', () => showProposalDrawer(item));
        return li;
      }));
    }
  }
}

function updateTopbarAndControls() {
  const connected = connections.length > 0;
  const active = activeConn();
  const banner = node('connect-banner');
  if (banner) banner.hidden = connected;

  for (const id of ['proposal-id', 'lookup-button', 'knowledge-query', 'kb-soc-filter', 'kb-op-filter', 'knowledge-search-btn']) {
    const el = node(id);
    if (el) el.disabled = !connected;
  }
  for (const pill of document.querySelectorAll('#status-pills .filter-pill, #kb-grade-pills .filter-pill, #kb-enforcement-pills .filter-pill')) {
    pill.disabled = !connected;
  }

  const connBtn = node('connection-button');
  connBtn.dataset.connected = String(connected);
  const countBadge = node('space-count-badge');
  const tabBadge = node('teams-tab-badge');
  const teamsTab = node('tab-teams');
  const sess = memberManager?.getSessionState?.();
  if (teamsTab) {
    teamsTab.hidden = !(connections.length > 1 || sess?.user?.is_global_admin || Boolean(globalAdminToken));
  }

  if (connected && active) {
    put('space-label', `${active.space_slug} / ${teamDisplayName(active)}`);
    connBtn.title = `当前工作区: ${active.space_slug} / ${teamDisplayName(active)}`;
    countBadge.hidden = connections.length < 2;
    countBadge.textContent = `+${connections.length - 1}`;
    if (tabBadge) {
      tabBadge.hidden = false;
      tabBadge.textContent = String(connections.length);
    }
  } else {
    put('space-label', '连接团队');
    connBtn.removeAttribute('title');
    countBadge.hidden = true;
    if (tabBadge) tabBadge.hidden = true;
  }

  renderConnectedDialogList();
  renderOverviewTeamSwitcher();
  renderWorkspaceHome();
  memberManager?.onConnectionChanged();
  memberManager?.syncAdminControls();
}

function renderConnectedDialogList() {
  const box = node('connected-list-box');
  const list = node('connected-teams-list');
  box.hidden = connections.length === 0;
  list.replaceChildren(...connections.map(conn => {
    const li = document.createElement('li');
    li.className = 'connected-item';
    li.dataset.accent = String(conn.colorIndex);
    li.dataset.active = String(conn.key === activeKey);

    const info = document.createElement('div');
    info.className = 'connected-item-info';
    const dot = document.createElement('span');
    dot.className = 'team-dot';
    const name = document.createElement('span');
    name.className = 'connected-item-name';
    name.textContent = teamDisplayName(conn);
    const sub = document.createElement('span');
    sub.className = 'connected-item-sub';
    sub.textContent = conn.space_slug || '';
    info.append(dot, name, sub);

    const actions = document.createElement('div');
    actions.className = 'connected-item-actions';
    if (conn.key !== activeKey) {
      const focusBtn = document.createElement('button');
      focusBtn.type = 'button';
      focusBtn.className = 'copy-chip';
      focusBtn.textContent = '切换';
      focusBtn.addEventListener('click', () => selectTeam(conn.key));
      actions.append(focusBtn);
    }
    const removeBtn = document.createElement('button');
    removeBtn.type = 'button';
    removeBtn.className = 'copy-chip';
    removeBtn.textContent = '断开';
    removeBtn.addEventListener('click', () => removeConnection(conn.key));
    actions.append(removeBtn);

    li.append(info, actions);
    return li;
  }));
}

function renderOverviewTeamSwitcher() {
  const strip = node('overview-team-switcher');
  if (connections.length < 2) {
    strip.hidden = true;
    strip.replaceChildren();
    return;
  }
  strip.hidden = false;
  strip.replaceChildren(...connections.map(conn => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'team-chip';
    btn.dataset.accent = String(conn.colorIndex);
    btn.setAttribute('aria-pressed', String(conn.key === activeKey));
    const dot = document.createElement('span');
    dot.className = 'team-dot';
    const name = document.createElement('span');
    name.textContent = teamDisplayName(conn);
    const meta = document.createElement('span');
    meta.className = 'team-chip-meta';
    const running = (conn.status?.queue?.running ?? 0) + (conn.flow?.verification?.running ?? 0);
    meta.textContent = conn.status?.head_seq ? `#${conn.status.head_seq}${running ? ` · ${running}活跃` : ''}` : (running ? `${running}活跃` : '就绪');
    btn.append(dot, name, meta);
    btn.addEventListener('click', () => selectTeam(conn.key));
    return btn;
  }));
}

function renderMultiTeamWall() {
  const grid = node('team-cards-grid');
  const cards = connections.map(conn => {
    const card = document.createElement('article');
    card.className = 'team-card';
    card.dataset.accent = String(conn.colorIndex);
    card.dataset.active = String(conn.key === activeKey);

    const head = document.createElement('div');
    head.className = 'team-card-head';
    const left = document.createElement('div');
    const title = document.createElement('div');
    title.className = 'team-card-title';
    const dot = document.createElement('span');
    dot.className = 'team-dot';
    title.append(dot, document.createTextNode(teamDisplayName(conn)));
    left.append(title);

    const seq = document.createElement('span');
    seq.className = 'team-card-seq';
    seq.textContent = conn.status?.head_seq ? `#${conn.status.head_seq}` : '未发布';
    head.append(left, seq);

    const q = conn.status?.queue ?? {};
    const v = conn.flow?.verification ?? {};
    const totalProposals = Object.values(conn.flow?.proposals ?? {}).reduce((a, b) => a + b, 0);
    const activeCount = (q.pending ?? 0) + (q.running ?? 0);
    const openVerif = (v.pending ?? 0) + (v.running ?? 0);
    const agentCount = conn.activity?.agents?.length ?? 0;

    const metrics = document.createElement('div');
    metrics.className = 'team-card-metrics';
    for (const [label, val] of [
      ['治理', activeCount],
      ['复验', openVerif],
      ['候选', totalProposals],
      ['成员', agentCount],
    ]) {
      const cell = document.createElement('div');
      const s = document.createElement('span');
      s.textContent = label;
      const b = document.createElement('strong');
      b.textContent = formatNumber.format(val);
      cell.append(s, b);
      metrics.append(cell);
    }

    const latest = document.createElement('div');
    latest.className = 'team-card-latest';
    const firstWork = conn.activity?.active_work?.[0];
    const firstEvent = conn.activity?.recent_events?.[0];
    if (firstWork) {
      latest.textContent = `${actorLabel(firstWork.actor_id)} · ${firstWork.title || firstWork.subject || '处理中'}`;
    } else if (firstEvent) {
      latest.textContent = `${actorLabel(firstEvent.actor_id)} ${auditActions[firstEvent.action] || firstEvent.action}`;
    } else {
      latest.textContent = '空闲';
    }

    const actions = document.createElement('div');
    actions.className = 'team-card-actions';
    const enterBtn = document.createElement('button');
    enterBtn.type = 'button';
    enterBtn.className = 'button button-ghost button-sm';
    enterBtn.textContent = conn.key === activeKey ? '当前聚焦 · 看拓扑' : '切入拓扑';
    enterBtn.addEventListener('click', () => {
      selectTeam(conn.key);
      switchView('overview');
    });
    const dropBtn = document.createElement('button');
    dropBtn.type = 'button';
    dropBtn.className = 'copy-chip';
    dropBtn.textContent = '断开';
    dropBtn.addEventListener('click', () => removeConnection(conn.key));
    actions.append(enterBtn, dropBtn);

    card.append(head, metrics, latest, actions);
    return card;
  });

  const connectedKeys = new Set(connections.map(c => c.key));
  for (const [idx, gt] of globalTeams.entries()) {
    const gKey = `${gt.space_id}:${gt.team_id}`;
    if (connectedKeys.has(gKey)) continue;
    const card = document.createElement('article');
    card.className = 'team-card';
    card.dataset.accent = String((connections.length + idx) % 5);
    const head = document.createElement('div');
    head.className = 'team-card-head';
    const left = document.createElement('div');
    const title = document.createElement('div');
    title.className = 'team-card-title';
    const dot = document.createElement('span');
    dot.className = 'team-dot';
    title.append(dot, document.createTextNode(gt.team_slug || gt.space_slug));
    left.append(title);
    const seq = document.createElement('span');
    seq.className = 'team-card-seq';
    seq.textContent = gt.head_seq ? `#${gt.head_seq}` : '未发布';
    head.append(left, seq);

    const metrics = document.createElement('div');
    metrics.className = 'team-card-metrics';
    for (const [label, val] of [
      ['治理', (gt.queue?.pending ?? 0) + (gt.queue?.running ?? 0)],
      ['复验', (gt.verification?.pending ?? 0) + (gt.verification?.running ?? 0)],
      ['候选', gt.proposals_total ?? 0],
      ['成员', gt.active_agents ?? 0],
    ]) {
      const cell = document.createElement('div');
      const s = document.createElement('span');
      s.textContent = label;
      const b = document.createElement('strong');
      b.textContent = formatNumber.format(val);
      cell.append(s, b);
      metrics.append(cell);
    }
    const latest = document.createElement('div');
    latest.className = 'team-card-latest';
    latest.textContent = gt.latest_activity_at ? `最近活跃 ${dateText(gt.latest_activity_at)} · 全局汇总` : '全局只读汇总';
    card.append(head, metrics, latest);
    cards.push(card);
  }

  const addCard = document.createElement('button');
  addCard.type = 'button';
  addCard.className = 'team-card team-card-add';
  addCard.textContent = '+ 接入新团队空间';
  addCard.addEventListener('click', () => node('connect-dialog').showModal());
  cards.push(addCard);

  grid.replaceChildren(...cards);
  const totalVisible = connections.length + globalTeams.filter(gt => !connectedKeys.has(`${gt.space_id}:${gt.team_id}`)).length;
  put('teams-wall-subtitle', totalVisible
    ? `展示 ${totalVisible} 个团队${globalAdminToken ? '（已开启全局管理员汇总）' : ''}`
    : '尚未接入团队');
  node('global-admin-button').textContent = globalAdminToken ? '断开全局汇总' : '全局管理员汇总';
}

function renderWhoIsDoingWhat() {
  const filterBar = node('activity-team-filter');
  const filterButtons = [['all', '全部团队', null], ...connections.map(c => [c.key, teamDisplayName(c), c.colorIndex])];
  if (activityTeamFilter !== 'all' && !connections.some(c => c.key === activityTeamFilter)) {
    activityTeamFilter = 'all';
  }
  filterBar.replaceChildren(...filterButtons.map(([key, label, colorIndex]) => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'filter-pill';
    btn.setAttribute('aria-pressed', String(activityTeamFilter === key));
    if (colorIndex !== null) btn.dataset.accent = String(colorIndex);
    btn.textContent = label;
    btn.addEventListener('click', () => {
      activityTeamFilter = key;
      renderWhoIsDoingWhat();
    });
    return btn;
  }));

  const scoped = activityTeamFilter === 'all'
    ? connections
    : connections.filter(c => c.key === activityTeamFilter);

  // 1. In-flight active work (governance jobs + verification tasks)
  const allWork = [];
  for (const conn of scoped) {
    for (const item of conn.activity?.active_work ?? []) {
      allWork.push({ ...item, _conn: conn });
    }
  }
  allWork.sort((a, b) => {
    if (a.status !== b.status) return a.status === 'running' ? -1 : 1;
    return new Date(b.created_at) - new Date(a.created_at);
  });

  const workList = node('active-work-list');
  workList.replaceChildren(...allWork.map(work => {
    const card = document.createElement('div');
    card.className = 'work-card';
    card.dataset.accent = String(work._conn.colorIndex);
    card.dataset.running = String(work.status === 'running');

    const head = document.createElement('div');
    head.className = 'work-card-head';
    const tags = document.createElement('div');
    tags.className = 'work-card-tags';

    const teamTag = document.createElement('span');
    teamTag.className = 'team-tag';
    const dot = document.createElement('span');
    dot.className = 'team-dot';
    teamTag.append(dot, document.createTextNode(teamDisplayName(work._conn)));

    const statusBadge = document.createElement('span');
    statusBadge.className = 'badge';
    if (work.kind === 'verification_task') {
      statusBadge.dataset.status = work.status === 'running' ? 'reviewing' : 'needs_evidence';
      statusBadge.textContent = work.status === 'running' ? '复验执行中' : '待领取复验';
    } else {
      statusBadge.dataset.status = work.status === 'running' ? 'reviewing' : 'pending';
      statusBadge.textContent = work.status === 'running' ? '治理执行中' : '等待治理';
    }
    tags.append(teamTag, statusBadge);

    const who = document.createElement('span');
    who.className = 'record-id';
    who.textContent = work.kind === 'verification_task'
      ? (work.actor_id ? `认领人: ${actorLabel(work.actor_id)}` : '等待匹配环境认领')
      : `提交人: ${actorLabel(work.actor_id)}`;
    head.append(tags, who);

    const title = document.createElement('div');
    title.className = 'work-card-title';
    title.textContent = work.title || work.subject || `候选 ${String(work.proposal_id).slice(0, 8)}`;

    card.append(head, title);
    return card;
  }));
  node('active-work-empty').hidden = allWork.length > 0;

  // 2. Active Agents across scoped teams
  const allAgents = [];
  for (const conn of scoped) {
    for (const ag of conn.activity?.agents ?? []) {
      allAgents.push({ ...ag, _conn: conn });
    }
  }
  allAgents.sort((a, b) => (b.active_verifications - a.active_verifications) || (new Date(b.last_seen_at || 0) - new Date(a.last_seen_at || 0)));

  const agentsGrid = node('active-agents-list');
  agentsGrid.replaceChildren(...allAgents.map(ag => {
    const card = document.createElement('div');
    card.className = 'agent-card';
    card.dataset.accent = String(ag._conn.colorIndex);

    const head = document.createElement('div');
    head.className = 'agent-card-head';
    const nameBtn = document.createElement('button');
    nameBtn.type = 'button';
    nameBtn.className = 'agent-name-btn';
    nameBtn.textContent = actorLabel(ag.actor_id, ag.label);
    nameBtn.title = `Agent ID: ${ag.actor_id}（点击设置名称）`;
    nameBtn.addEventListener('click', async () => {
      const current = agentAliases.get(ag.actor_id) || ag.label || '';
      const next = prompt(`为 Agent ${ag.actor_id.slice(0, 8)} 设置名称（如 chen-910b）：`, current);
      if (next === null) return;
      const trimmed = next.trim();
      if (ag._conn?.status?.can_maintain) {
        try {
          await request(`/api/v1/maintainer/agents/${ag.actor_id}/label`, {
            credential: ag._conn.token,
            method: 'PATCH',
            body: { label: trimmed },
          });
          if (trimmed) agentAliases.set(ag.actor_id, trimmed);
          else agentAliases.delete(ag.actor_id);
          ag.label = trimmed || null;
          showToast('已持久化保存 Agent 名称');
        } catch {
          showToast('保存名称失败');
        }
      } else {
        if (trimmed) agentAliases.set(ag.actor_id, trimmed);
        else agentAliases.delete(ag.actor_id);
        showToast('已更新本地显示名');
      }
      renderWhoIsDoingWhat();
      if (activeConn()) renderRecords(currentItems, currentFilter);
    });

    const teamTag = document.createElement('span');
    teamTag.className = 'team-tag';
    const dot = document.createElement('span');
    dot.className = 'team-dot';
    teamTag.append(dot, document.createTextNode(teamDisplayName(ag._conn)));
    head.append(nameBtn, teamTag);

    const summary = document.createElement('div');
    summary.className = 'agent-summary';
    summary.textContent = ag.last_summary || auditActions[ag.last_action] || '活跃中';

    const stats = document.createElement('div');
    stats.className = 'agent-stats';
    stats.textContent = [
      `候选 ${ag.proposals}`,
      `证据 ${ag.evidence}`,
      ag.active_verifications ? `复验中 ${ag.active_verifications}` : '',
    ].filter(Boolean).join(' · ');

    card.append(head, summary, stats);
    return card;
  }));
  node('active-agents-empty').hidden = allAgents.length > 0;

  // 3. Cross-Team Live Activity Feed
  const feedEvents = [];
  for (const conn of scoped) {
    for (const ev of conn.activity?.recent_events ?? []) {
      feedEvents.push({ ...ev, _conn: conn });
    }
  }
  feedEvents.sort((a, b) => new Date(b.created_at) - new Date(a.created_at));
  const sliced = feedEvents.slice(0, 30);

  put('activity-feed-count', `${sliced.length} 条`);
  node('activity-feed').replaceChildren(...sliced.map(ev => {
    const li = document.createElement('li');
    li.className = 'feed-item';
    li.dataset.accent = String(ev._conn.colorIndex);

    const head = document.createElement('div');
    head.className = 'feed-head';
    const teamTag = document.createElement('span');
    teamTag.className = 'team-tag';
    const dot = document.createElement('span');
    dot.className = 'team-dot';
    teamTag.append(dot, document.createTextNode(teamDisplayName(ev._conn)));
    const time = document.createElement('time');
    time.className = 'feed-time';
    time.textContent = dateText(ev.created_at);
    head.append(teamTag, time);

    const body = document.createElement('div');
    body.className = 'feed-body';
    const actionText = auditActions[ev.action] || ev.action;
    const detailReason = ev.details?.reason ? `（${reasonText(ev.details.reason)}）` : '';
    body.textContent = `${actorLabel(ev.actor_id)} ${actionText}${detailReason}`;

    li.append(head, body);
    return li;
  }));
  node('activity-feed-empty').hidden = sliced.length > 0;
}

function resetOverviewEmpty(note = '') {
  closeDrawer();
  updateFlow({ status: null, flow: null, manifest: null, stale: false });
  node('lookup-form').reset();
  node('records').hidden = true;
  node('proposal-rows').replaceChildren();
  recordFingerprint = '';
  node('candidate-empty').hidden = false;
  put('candidate-empty-text', '连接空间后可查看候选状态与处理原因。');
  put('candidate-count', '连接后查看当前团队的提交与治理结果。');
  put('refreshed-at', '等待连接');
  put('queue-total', missing);
  delete node('queue-total').dataset.num;
  put('queue-description', '连接后显示当前团队任务。');
  for (const row of document.querySelectorAll('[data-job]')) {
    const out = row.querySelector('output');
    delete out.dataset.num;
    out.textContent = missing;
  }
  for (const seg of document.querySelectorAll('#queue-segmented-bar .seg')) seg.style.width = '0%';
  put('release-epoch', missing);
  delete node('release-epoch').dataset.num;
  renderRelease(0, null);
  put('release-signature', '未连接');
  kbHits = [];
  kbFiltered = [];
  kbSelectedId = null;
  node('knowledge-list').replaceChildren();
  node('knowledge-empty').hidden = false;
  put('knowledge-subtitle', '未接入快照');
  node('kb-article').hidden = true;
  node('kb-reader-empty').hidden = false;
  node('family-cards').replaceChildren();
  node('families-empty').hidden = false;
  node('invalidation-timeline').replaceChildren();
  node('invalidations-empty').hidden = false;
  put('families-count', '0 族');
  put('invalidations-count', 'Epoch 0');
  message('lookup-message');
  message('page-message', note);
}

function removeConnection(key) {
  const index = connections.findIndex(c => c.key === key);
  if (index >= 0) connections.splice(index, 1);
  if (activeKey === key) activeKey = connections[0]?.key ?? null;
  updateTopbarAndControls();
  renderMultiTeamWall();
  renderWhoIsDoingWhat();
  if (!connections.length) {
    lastUpdated = null;
    resetOverviewEmpty();
  } else {
    refreshPrivate();
  }
}

function disconnectAll(note = '') {
  connections.length = 0;
  activeKey = null;
  lastUpdated = null;
  snapshotRequest?.abort();
  lookupRequest?.abort();
  subviewRequest?.abort();
  updateTopbarAndControls();
  renderMultiTeamWall();
  renderWhoIsDoingWhat();
  resetOverviewEmpty(note);
}

function selectTeam(key) {
  if (!connections.some(c => c.key === key)) return;
  activeKey = key;
  recordFingerprint = '';
  closeDrawer();
  updateTopbarAndControls();
  renderMultiTeamWall();
  const active = activeConn();
  if (active?.status) {
    renderStatus(active);
    renderRelease(active.status.head_seq, active.manifest);
    updateFlow({ status: active.status, flow: active.flow, manifest: active.manifest, stale: Boolean(active.stale) });
  }
  refreshPrivate();
}

const scopeLabels = {
  soc: 'SoC', arch: '架构', cann: 'CANN', operator: '算子',
  family: '算子族', dtype: '精度', format: '格式', layout: '排布',
  total_bytes: '总字节', shape: '形状',
};

function formatScopeVal(val) {
  if (val === null || val === undefined) return '—';
  if (typeof val !== 'object') return String(val);
  if (Array.isArray(val)) return val.join(' × ');
  if (val.all === true) return '全部';
  if ('exact' in val) return String(val.exact);
  if (Array.isArray(val.in)) return val.in.join(' / ');
  if ('min' in val || 'max' in val) return `${val.min ?? '−∞'} ~ ${val.max ?? '+∞'}`;
  return JSON.stringify(val);
}

function renderKnowledgeArticle(hit) {
  const article = node('kb-article');
  const empty = node('kb-reader-empty');
  if (!hit) {
    article.hidden = true;
    empty.hidden = false;
    return;
  }
  empty.hidden = true;
  article.hidden = false;
  const { entry } = hit;
  const payload = entry.payload || {};
  const claim = payload.claim || {};

  const head = document.createElement('div');
  head.className = 'kb-article-head';
  const tags = document.createElement('div');
  tags.className = 'kb-article-tags';
  if (payload.category) {
    const cat = document.createElement('span');
    cat.className = 'kb-rev-pill';
    cat.textContent = payload.category;
    tags.append(cat);
  }
  const enf = document.createElement('span');
  enf.className = 'badge';
  enf.dataset.enf = entry.enforcement;
  enf.textContent = enforcements[entry.enforcement] ?? entry.enforcement;
  const grade = document.createElement('span');
  grade.className = 'badge';
  grade.dataset.grade = entry.grade;
  grade.textContent = entry.grade;
  const rev = document.createElement('span');
  rev.className = 'kb-rev-pill';
  rev.textContent = `rev.${entry.revision}`;
  tags.append(enf, grade, rev);

  const actions = document.createElement('div');
  actions.className = 'kb-article-actions';
  const copyIdBtn = document.createElement('button');
  copyIdBtn.type = 'button';
  copyIdBtn.className = 'copy-chip';
  copyIdBtn.textContent = '复制 ID';
  copyIdBtn.addEventListener('click', () => copyText(entry.entry_id, '已复制知识条目 ID'));
  const jsonBtn = document.createElement('button');
  jsonBtn.type = 'button';
  jsonBtn.className = 'copy-chip';
  jsonBtn.textContent = '原文 JSON';
  actions.append(copyIdBtn, jsonBtn);
  if (activeConn()?.status?.can_maintain) {
    const invBtn = document.createElement('button');
    invBtn.type = 'button';
    invBtn.className = 'copy-chip copy-chip-danger';
    invBtn.textContent = '撤销此修订';
    invBtn.addEventListener('click', () => runInvalidate(entry.entry_id, entry.revision));
    actions.append(invBtn);
  }
  head.append(tags, actions);

  const statement = document.createElement('div');
  statement.className = 'kb-statement';
  statement.textContent = claim.statement || payload.title || payload.summary || `知识条目 ${entry.entry_id}`;

  const children = [head, statement];

  const claimPairs = [
    claim.subject ? ['作用对象', claim.subject] : null,
    claim.effect ? ['效应', claim.effect] : null,
    claim.metric ? ['核心指标', claim.metric] : null,
    claim.direction ? ['优化方向', claim.direction === 'lower_is_better' ? '越低越优' : claim.direction === 'higher_is_better' ? '越高越优' : claim.direction] : null,
  ].filter(Boolean);
  if (claimPairs.length) {
    const strip = document.createElement('div');
    strip.className = 'kb-claim-strip';
    for (const [label, val] of claimPairs) {
      const cell = document.createElement('div');
      cell.className = 'kb-claim-cell';
      const s = document.createElement('span');
      s.textContent = label;
      const b = document.createElement('strong');
      b.textContent = val;
      cell.append(s, b);
      strip.append(cell);
    }
    children.push(strip);
  }

  const scopeEntries = payload.scope && typeof payload.scope === 'object' ? Object.entries(payload.scope) : [];
  if (scopeEntries.length) {
    const sec = document.createElement('section');
    sec.className = 'kb-section';
    const h = document.createElement('h3');
    h.className = 'kb-section-title';
    h.textContent = '适用条件';
    const grid = document.createElement('div');
    grid.className = 'kb-scope-grid';
    for (const [k, v] of scopeEntries) {
      const chip = document.createElement('span');
      chip.className = 'kb-scope-chip';
      const sk = document.createElement('span');
      sk.className = 'kb-scope-key';
      sk.textContent = scopeLabels[k] || k;
      const sv = document.createElement('span');
      sv.className = 'kb-scope-val';
      sv.textContent = formatScopeVal(v);
      chip.append(sk, sv);
      grid.append(chip);
    }
    sec.append(h, grid);
    children.push(sec);
  }

  if (payload.boundary) {
    const sec = document.createElement('section');
    sec.className = 'kb-section';
    const h = document.createElement('h3');
    h.className = 'kb-section-title';
    h.textContent = '适用边界';
    const box = document.createElement('div');
    box.className = 'kb-boundary';
    box.textContent = payload.boundary;
    sec.append(h, box);
    children.push(sec);
  }

  if (entry.evidence_ids?.length) {
    const sec = document.createElement('section');
    sec.className = 'kb-section';
    const h = document.createElement('h3');
    h.className = 'kb-section-title';
    h.textContent = `实测证据链 (${entry.evidence_ids.length})`;
    const row = document.createElement('div');
    row.className = 'kb-evidence-row';
    for (const eid of entry.evidence_ids) {
      const chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'kb-evidence-chip';
      chip.textContent = eid.slice(0, 12);
      chip.title = eid;
      chip.addEventListener('click', () => copyText(eid, '已复制证据 UUID'));
      row.append(chip);
    }
    sec.append(h, row);
    children.push(sec);
  }

  const rawPre = document.createElement('pre');
  rawPre.className = 'drawer-json';
  rawPre.hidden = true;
  rawPre.textContent = JSON.stringify(entry, null, 2);
  jsonBtn.addEventListener('click', () => {
    rawPre.hidden = !rawPre.hidden;
    jsonBtn.textContent = rawPre.hidden ? '原文 JSON' : '收起 JSON';
  });
  children.push(rawPre);

  article.replaceChildren(...children);
}

function renderKnowledgeList() {
  kbFiltered = kbHits.filter(({ entry }) => {
    if (kbGradeFilter && entry.grade !== kbGradeFilter) return false;
    if (kbEnfFilter && entry.enforcement !== kbEnfFilter) return false;
    return true;
  });

  if (!kbFiltered.some(h => h.entry.entry_id === kbSelectedId)) {
    kbSelectedId = kbFiltered[0]?.entry.entry_id ?? null;
  }

  const active = activeConn();
  const headSeq = active?.status?.head_seq || 0;
  put('knowledge-subtitle', headSeq ? `快照 #${headSeq} · ${kbFiltered.length} / ${kbHits.length} 条` : '尚未发布');

  node('knowledge-list').replaceChildren(...kbFiltered.map(hit => {
    const { entry } = hit;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'kb-card';
    btn.setAttribute('aria-current', String(entry.entry_id === kbSelectedId));

    const top = document.createElement('div');
    top.className = 'kb-card-top';
    const badges = document.createElement('div');
    badges.className = 'kb-card-badges';
    const enf = document.createElement('span');
    enf.className = 'badge';
    enf.dataset.enf = entry.enforcement;
    enf.textContent = enforcements[entry.enforcement] ?? entry.enforcement;
    const grade = document.createElement('span');
    grade.className = 'badge';
    grade.dataset.grade = entry.grade;
    grade.textContent = entry.grade;
    badges.append(enf, grade);
    top.append(badges);

    const title = document.createElement('div');
    title.className = 'kb-card-title';
    const claim = entry.payload?.claim;
    title.textContent = claim?.statement || entry.payload?.title || entry.payload?.summary || `知识条目 ${entry.entry_id.slice(0, 8)}`;

    btn.append(top, title);
    btn.addEventListener('click', () => {
      kbSelectedId = entry.entry_id;
      renderKnowledgeList();
    });
    return btn;
  }));

  node('knowledge-empty').hidden = kbFiltered.length > 0;
  if (!kbFiltered.length) {
    put('knowledge-empty-text', kbHits.length ? '当前筛选条件下无匹配条目。' : '当前快照下未找到匹配的知识条目。');
  }
  const selectedHit = kbFiltered.find(h => h.entry.entry_id === kbSelectedId) || null;
  renderKnowledgeArticle(selectedHit);
}

async function loadKnowledgeSearch() {
  const active = activeConn();
  const headSeq = active?.status?.head_seq || 0;
  if (!active || !headSeq) {
    kbHits = [];
    kbFiltered = [];
    kbSelectedId = null;
    node('knowledge-list').replaceChildren();
    node('knowledge-empty').hidden = false;
    put('knowledge-subtitle', active ? '尚未发布快照' : '未接入快照');
    put('knowledge-empty-text', active ? '当前团队空间尚无正式发布快照。' : '接入团队空间后可浏览已发布知识库。');
    renderKnowledgeArticle(null);
    return;
  }
  subviewRequest?.abort();
  const controller = new AbortController();
  subviewRequest = controller;
  const query = node('knowledge-query').value.trim();
  const context = {};
  const soc = node('kb-soc-filter').value.trim();
  const operator = node('kb-op-filter').value.trim();
  if (soc) context.soc = soc;
  if (operator) context.operator = operator;
  try {
    const data = await request('/api/v1/search', {
      credential: active.token,
      signal: controller.signal,
      method: 'POST',
      body: { release: headSeq, query, context, limit: 50, cursor: 0 },
    });
    if (controller.signal.aborted) return;
    kbHits = data.items || [];
    renderKnowledgeList();
  } catch (error) {
    if (!controller.signal.aborted && [401, 403].includes(error.status)) {
      removeConnection(active.key);
      showToast('凭据已失效，已断开该团队');
    }
  }
}

async function runMaintainerAction(path, body, successText) {
  const active = activeConn();
  if (!active) return;
  try {
    const res = await request(path, { credential: active.token, method: 'POST', body });
    const msg = typeof successText === 'function' ? successText(res) : successText;
    showToast(msg);
    closeDrawer();
    await refresh();
  } catch (error) {
    if (error.status === 403) {
      showToast('当前账号缺少维护者权限');
    } else {
      showToast(error.detail || '操作失败，请检查状态后重试');
    }
  }
}

function runRequeue(proposalId) {
  return runMaintainerAction(`/api/v1/maintainer/proposals/${proposalId}/requeue`, undefined, '已重新加入治理队列');
}

async function runApproveProposal(proposalId) {
  const reason = prompt('输入审批备注（确认后立即通过并发布；如遇规则拦截可选择手动强制放行）：', '维护者手动审核通过');
  if (!reason || !reason.trim()) return;
  const active = activeConn();
  if (!active) return;
  try {
    const res = await request(`/api/v1/maintainer/proposals/${proposalId}/approve`, {
      credential: active.token,
      method: 'POST',
      body: { reason: reason.trim(), force: false },
    });
    showToast(res?.published_release ? `已批准并发布至 Release #${res.published_release}` : '已审批通过并发布');
    closeDrawer();
    await refresh();
  } catch (error) {
    if (error.status === 409 && confirm(`${error.detail || '自动规则未放行该提案'}\n\n是否行使维护者手动权限，强制通过并发布到知识库？`)) {
      return runMaintainerAction(
        `/api/v1/maintainer/proposals/${proposalId}/approve`,
        { reason: reason.trim(), force: true },
        res => (res?.published_release ? `已手动强制发布至 Release #${res.published_release}` : '已手动强制发布'),
      );
    }
    showToast(error.status === 403 ? '当前账号缺少维护者权限' : (error.detail || '审批失败'));
  }
}

function runRejectProposal(proposalId) {
  const reason = prompt('确认拒绝该提案？请输入拒绝原因：');
  if (!reason || !reason.trim()) return;
  return runMaintainerAction(
    `/api/v1/maintainer/proposals/${proposalId}/reject`,
    { reason: reason.trim() },
    '已拒绝该提案',
  );
}

function runApproveFamily(proposalId) {
  const reason = prompt('输入批准该算子族的审批理由：', '已核对模板，准予登记');
  if (!reason || !reason.trim()) return;
  return runMaintainerAction(`/api/v1/maintainer/proposals/${proposalId}/approve-family`, { reason: reason.trim() }, '算子族已批准并发布新快照');
}

function runVerifyEvidence(evidenceId) {
  const reason = prompt('输入核验通过理由（如实测日志与硬件环境已复核）：', '实测日志与环境核验无误');
  if (!reason || !reason.trim()) return;
  return runMaintainerAction(`/api/v1/maintainer/evidence/${evidenceId}/verify`, { reason: reason.trim() }, '证据已核验通过');
}

function runInvalidate(entryId, revision) {
  const reason = prompt(`确认撤销条目 ${entryId.slice(0, 8)} (rev.${revision})？请输入撤销原因：`);
  if (!reason || !reason.trim()) return;
  return runMaintainerAction('/api/v1/maintainer/invalidations', { entry_id: entryId, revision, reason: reason.trim() }, '已记录撤销事件');
}

function runRollback() {
  const active = activeConn();
  const current = active?.status?.head_seq || 0;
  if (!current) return;
  const input = prompt(`输入要回滚到的目标发布序号（1 ~ ${current}）：`, String(current));
  const seq = Number(input);
  if (!Number.isInteger(seq) || seq < 1 || seq > current) return;
  return runMaintainerAction('/api/v1/maintainer/rollback', { target_seq: seq }, `已前进回滚至 #${seq} 快照`);
}

function renderEvidencePanel(evData) {
  const panel = node('maintainer-evidence-panel');
  const active = activeConn();
  const canMaintain = Boolean(active?.status?.can_maintain);
  if (!panel) return;
  panel.hidden = !canMaintain;
  if (!canMaintain || !evData) return;

  const evItems = evData.items || [];
  const pendingCount = evItems.filter(e => !e.verified).length;
  put('evidence-count', pendingCount > 0 ? `${pendingCount} 条待核验 / 共 ${evItems.length} 条` : `共 ${evItems.length} 条（全部已核验）`);
  node('evidence-list').replaceChildren(...evItems.map(ev => {
    const card = document.createElement('div');
    card.className = 'evidence-card';
    const head = document.createElement('div');
    head.className = 'evidence-card-head';
    const title = document.createElement('span');
    title.className = 'evidence-card-title';
    title.textContent = ev.operator || ev.evidence_id.slice(0, 12);
    const badge = document.createElement('span');
    badge.className = 'badge';
    badge.dataset.status = ev.verified ? 'accepted' : 'needs_evidence';
    badge.textContent = ev.verified ? '已核验' : '待核验';
    head.append(title, badge);

    const meta = document.createElement('div');
    meta.className = 'evidence-card-meta';
    meta.textContent = [ev.soc, ev.cann, ev.correctness_result, dateText(ev.created_at)].filter(Boolean).join(' · ');

    card.append(head, meta);
    if (!ev.verified) {
      const verifyBtn = document.createElement('button');
      verifyBtn.type = 'button';
      verifyBtn.className = 'button button-glow button-sm';
      verifyBtn.textContent = '核验通过';
      verifyBtn.addEventListener('click', () => runVerifyEvidence(ev.evidence_id));
      card.append(verifyBtn);
    }
    return card;
  }));
  node('evidence-empty').hidden = evItems.length > 0;
}

async function loadApprovalEvidence() {
  const active = activeConn();
  if (!active || !active.status?.can_maintain) {
    const panel = node('maintainer-evidence-panel');
    if (panel) panel.hidden = true;
    return;
  }
  try {
    const evData = await request('/api/v1/maintainer/evidence?limit=24', { credential: active.token });
    renderEvidencePanel(evData);
  } catch {}
}

async function loadFamiliesAndInvalidations() {
  const active = activeConn();
  if (!active) return;
  const headSeq = active.status?.head_seq || 0;
  subviewRequest?.abort();
  const controller = new AbortController();
  subviewRequest = controller;
  const opts = { credential: active.token, signal: controller.signal };
  try {
    const [familiesData, invData] = await Promise.all([
      headSeq ? request(`/api/v1/families?release=${headSeq}`, opts) : Promise.resolve({ items: [] }),
      request('/api/v1/invalidations?after_epoch=0&limit=50', opts),
    ]);
    if (controller.signal.aborted) return;

    const families = familiesData.items || [];
    put('families-count', `${families.length} 族`);
    node('family-cards').replaceChildren(...families.map(fam => {
      const card = document.createElement('article');
      card.className = 'family-card';
      const head = document.createElement('div');
      head.className = 'family-card-head';
      const h3 = document.createElement('h3');
      h3.textContent = fam.display_name;
      const slug = document.createElement('span');
      slug.className = 'family-slug';
      slug.textContent = `${fam.slug} · r${fam.revision}`;
      head.append(h3, slug);

      const tags = document.createElement('div');
      tags.className = 'keyword-tags';
      for (const kw of fam.keywords.slice(0, 8)) {
        const tag = document.createElement('span');
        tag.className = 'keyword-tag';
        tag.textContent = kw;
        tags.append(tag);
      }

      const hash = document.createElement('span');
      hash.className = 'record-id';
      hash.textContent = `sha256: ${fam.content_hash.slice(0, 14)}`;
      card.append(head, tags, hash);
      return card;
    }));
    node('families-empty').hidden = families.length > 0;
    if (!families.length) put('families-empty-text', headSeq ? '当前发布快照尚未登记算子族。' : '当前空间尚无正式发布快照。');

    const invItems = invData.items || [];
    put('invalidations-count', `Epoch ${invData.invalidation_epoch ?? 0}`);
    node('invalidation-timeline').replaceChildren(...invItems.map(item => {
      const li = document.createElement('li');
      li.className = 'timeline-item';
      const head = document.createElement('div');
      head.className = 'timeline-head';
      head.textContent = `EPOCH #${item.epoch} · ${dateText(item.created_at)}`;
      const reason = document.createElement('p');
      reason.className = 'timeline-reason';
      reason.textContent = item.reason;
      const entry = document.createElement('p');
      entry.className = 'timeline-entry';
      entry.textContent = `${item.entry_id} (rev.${item.revision})`;
      li.append(head, reason, entry);
      return li;
    }));
    node('invalidations-empty').hidden = invItems.length > 0;
  } catch (error) {
    if (!controller.signal.aborted && [401, 403].includes(error.status)) {
      removeConnection(active.key);
      showToast('凭据已失效，已断开该团队');
    }
  }
}

async function fetchOneTeam(conn, signal, includeRecords) {
  const options = { credential: conn.token, signal };
  const query = new URLSearchParams({ limit: recentLimit });
  if (currentFilter) query.set('status', currentFilter);
  const requests = [
    request('/api/v1/status', options),
    request('/api/v1/flow', options),
    request('/api/v1/activity', options),
    request('/api/v1/connections', options).catch(() => null),
  ];
  if (includeRecords) requests.push(request(`/api/v1/proposals?${query}`, options));
  const [status, flow, activity, liveConns, records] = await Promise.all(requests);
  const manifest = includeRecords && status.head_seq
    ? await request(`/api/v1/releases/${status.head_seq}/manifest`, options)
    : conn.manifest;
  conn.status = status;
  conn.flow = flow;
  conn.activity = activity;
  conn.connections = liveConns;
  conn.manifest = manifest;
  conn.space_id = status.space_id;
  conn.space_slug = status.space_slug;
  conn.team_id = status.team_id;
  conn.team_slug = status.team_slug;
  conn.stale = false;
  return records;
}

async function refreshPrivate() {
  if (!connections.length) return;
  snapshotRequest?.abort();
  const controller = new AbortController();
  snapshotRequest = controller;
  const refreshBtn = node('refresh-button');
  refreshBtn.disabled = true;
  refreshBtn.classList.add('is-spinning');

  const active = activeConn();
  let activeRecords = null;
  let hadFailure = false;
  const revokedKeys = [];

  await Promise.all(connections.map(async conn => {
    try {
      const isFocused = active && conn.key === active.key;
      const records = await fetchOneTeam(conn, controller.signal, isFocused);
      if (isFocused && records) activeRecords = records;
    } catch (error) {
      if (controller.signal.aborted) return;
      if ([401, 403].includes(error.status)) {
        revokedKeys.push(conn.key);
      } else {
        conn.stale = true;
        hadFailure = true;
      }
    }
  }));

  if (controller.signal.aborted) return;

  for (const key of revokedKeys) removeConnection(key);
  if (revokedKeys.length) {
    message('page-message', '部分团队凭据已失效或权限变更，已自动断开。');
  } else if (hadFailure) {
    message('page-message', lastUpdated ? '部分团队刷新失败，当前显示上次成功更新的数据。' : '暂时无法载入空间数据，请检查服务状态后刷新。');
  } else {
    message('page-message');
  }

  const current = activeConn();
  if (current?.status) {
    renderStatus(current);
    renderRelease(current.status.head_seq, current.manifest);
    if (activeRecords) {
      renderRecords(activeRecords.items, currentFilter);
      if (!currentFilter) renderApprovalInbox(activeRecords.items);
    }
    renderWorkspaceHome(activeRecords?.items || []);
    updateFlow({ status: current.status, flow: current.flow, manifest: current.manifest, stale: Boolean(current.stale) });
    lastUpdated = new Date();
    put('refreshed-at', formatTime.format(lastUpdated));
    node('refreshed-at').dateTime = lastUpdated.toISOString();
  }

  updateTopbarAndControls();
  renderMultiTeamWall();
  renderWhoIsDoingWhat();

  if (activeView === 'proposals' && current) loadApprovalEvidence();
  if (activeView === 'knowledge' && current) loadKnowledgeSearch();
  if (activeView === 'families' && current) loadFamiliesAndInvalidations();
  if (activeView === 'members' && current) memberManager?.loadMembers();

  if (snapshotRequest === controller) {
    refreshBtn.disabled = false;
    refreshBtn.classList.remove('is-spinning');
  }
}

function refresh() {
  return Promise.all([
    probe('/health/live', 'api-status', '异常'),
    probe('/health/ready', 'database-status', '未就绪'),
    refreshPrivate(),
  ]);
}

function switchView(viewName, { syncHash = true } = {}) {
  const validViews = new Set(['overview', 'knowledge', 'proposals', 'families', 'members', 'teams']);
  const next = validViews.has(viewName) ? viewName : 'overview';
  activeView = next;
  for (const tab of document.querySelectorAll('.view-tab')) {
    tab.setAttribute('aria-selected', String(tab.dataset.view === next));
  }
  for (const panel of document.querySelectorAll('.view-panel')) {
    panel.hidden = panel.id !== `view-${next}`;
  }
  if (syncHash) {
    const targetHash = next === 'overview' ? '' : `#${next}`;
    if (window.location.hash !== targetHash) {
      window.history.replaceState(null, '', `/manage${targetHash}`);
    }
  }
  if (next === 'proposals') {
    if (activeConn()) loadApprovalEvidence();
    if (node('advanced-telemetry-fold')?.open) requestAnimationFrame(redrawFlow);
  }
  if (next === 'teams') {
    renderMultiTeamWall();
    renderWhoIsDoingWhat();
  }
  if (next === 'knowledge' && activeConn()) loadKnowledgeSearch();
  if (next === 'families' && activeConn()) loadFamiliesAndInvalidations();
  if (next === 'members') memberManager?.loadMembers();
}

function applyTheme(theme, persist = false) {
  document.documentElement.dataset.theme = theme;
  node('theme-toggle')?.setAttribute('aria-pressed', String(theme === 'light'));
  if (persist) {
    try { localStorage.setItem('apex-hub-theme-v2', theme); } catch {}
  }
  redrawFlow();
}

// Mouse spotlight tracking on glass panels
for (const panel of document.querySelectorAll('.panel')) {
  panel.addEventListener('pointermove', event => {
    const rect = panel.getBoundingClientRect();
    panel.style.setProperty('--mx', `${event.clientX - rect.left}px`);
    panel.style.setProperty('--my', `${event.clientY - rect.top}px`);
  });
}

// Event Wiring
for (const tab of document.querySelectorAll('.view-tab')) {
  tab.addEventListener('click', () => switchView(tab.dataset.view));
}

node('theme-toggle').addEventListener('click', () => {
  applyTheme(document.documentElement.dataset.theme === 'light' ? 'dark' : 'light', true);
});

node('connection-button')?.addEventListener('click', () => {
  renderConnectedDialogList();
  node('connect-dialog').showModal();
});
node('teams-add-button')?.addEventListener('click', () => node('connect-dialog').showModal());

for (const jumpBtn of document.querySelectorAll('[data-jump-view]')) {
  jumpBtn.addEventListener('click', () => switchView(jumpBtn.dataset.jumpView));
}
node('ws-jump-connections')?.addEventListener('click', () => {
  node('ws-connections-panel')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
});
for (const pill of document.querySelectorAll('#conn-filter-pills .filter-pill')) {
  pill.addEventListener('click', () => {
    connFilter = pill.dataset.connFilter || '';
    for (const other of document.querySelectorAll('#conn-filter-pills .filter-pill')) {
      other.setAttribute('aria-pressed', String(other === pill));
    }
    renderConnectionsPanel(activeConn());
  });
}
node('advanced-telemetry-fold')?.addEventListener('toggle', event => {
  if (event.currentTarget.open) requestAnimationFrame(redrawFlow);
});
node('ws-add-account-btn')?.addEventListener('click', () => {
  switchView('members');
  memberManager?.openCreateAccountDialog?.();
});
node('ws-my-token-btn')?.addEventListener('click', () => memberManager?.openSelfTokenDialog?.());
node('ws-card-token-btn')?.addEventListener('click', () => memberManager?.openSelfTokenDialog?.());
node('ws-copy-env-btn')?.addEventListener('click', () => {
  const snippet = [
    `export APEX_HUB_URL="${window.location.origin}"`,
    'export APEX_HUB_TOKEN="<填入你在成员与凭据页签发的 apx_...>"',
    'python3 ~/.gemini/config/skills/ascend-apex/scripts/kb/kb_manager.py query-dir --op-dir <op-dir> --use-hub',
  ].join('\n');
  copyText(snippet, '已复制 Skill / NPU 接入环境变量模板');
});
node('global-admin-button').addEventListener('click', async () => {
  if (globalAdminToken) {
    globalAdminToken = '';
    globalTeams = [];
    renderMultiTeamWall();
    memberManager?.syncAdminControls();
    showToast('已关闭全局管理员汇总');
    return;
  }
  const supplied = prompt('输入 APEX_GLOBAL_ADMIN_TOKEN 以加载全库团队汇总：');
  if (!supplied || !supplied.trim()) return;
  try {
    const data = await request('/api/v1/admin/overview', { credential: supplied.trim() });
    globalAdminToken = supplied.trim();
    globalTeams = data.teams || [];
    renderMultiTeamWall();
    memberManager?.syncAdminControls();
    showToast(`已加载全库 ${globalTeams.length} 个团队态势`);
  } catch (error) {
    showToast(error.status === 503 ? '服务端未配置 APEX_GLOBAL_ADMIN_TOKEN' : '全局管理员凭据无效');
  }
});
node('disconnect-all-btn').addEventListener('click', () => {
  disconnectAll();
  node('connect-dialog').close();
  showToast('已断开全部团队连接');
});

node('copy-hash-button')?.addEventListener('click', event => {
  copyText(event.currentTarget.dataset.copy, '已复制完整 Manifest Hash');
});
node('rollback-button').addEventListener('click', runRollback);

async function connectWithToken(suppliedToken, alias = '', signal) {
  const status = await request('/api/v1/status', { credential: suppliedToken, signal });
  if (signal?.aborted) return null;
  const key = `${status.space_id}:${status.team_id}`;
  const existing = connections.find(c => c.key === key);
  if (existing) {
    existing.token = suppliedToken;
    if (alias) existing.alias = alias;
    activeKey = existing.key;
    showToast(`已刷新 ${teamDisplayName(existing)} 的连接`);
  } else {
    const conn = {
      key,
      token: suppliedToken,
      alias,
      colorIndex: connections.length % 5,
      space_id: status.space_id,
      space_slug: status.space_slug,
      team_id: status.team_id,
      team_slug: status.team_slug,
      status,
      flow: null,
      manifest: null,
      activity: null,
      stale: false,
    };
    connections.push(conn);
    activeKey = conn.key;
    showToast(`已接入 ${teamDisplayName(conn)}（共 ${connections.length} 个团队）`);
  }
  updateTopbarAndControls();
  await refresh();
  return activeConn();
}

memberManager = initMemberManagement({
  request,
  activeConn,
  showToast,
  copyText,
  onSessionAuthenticated: async me => {
    const ws = me?.active_workspace;
    // Remove stale session connection before attaching current active workspace
    for (let i = connections.length - 1; i >= 0; i--) {
      if (connections[i].authMode === 'session') connections.splice(i, 1);
    }
    if (ws) {
      const status = await request('/api/v1/status');
      const key = `session:${status.space_id}:${status.team_id}`;
      const conn = {
        key,
        token: '',
        authMode: 'session',
        alias: '',
        colorIndex: 0,
        space_id: status.space_id,
        space_slug: status.space_slug,
        team_id: status.team_id,
        team_slug: status.team_slug,
        status,
        flow: null,
        manifest: null,
        activity: null,
        stale: false,
      };
      connections.unshift(conn);
      activeKey = key;
    }
    updateTopbarAndControls();
    await refresh();
  },
  onSessionLoggedOut: () => {
    try { sessionStorage.removeItem('apex_hub_temp_token'); } catch {}
    window.location.replace('/login');
  },
  onMembersUpdated: () => {
    renderWorkspaceHome();
  },
  getGlobalAdminToken: () => globalAdminToken,
  setGlobalAdminToken: tok => {
    globalAdminToken = tok;
    memberManager?.syncAdminControls();
  },
  refreshGlobalOverview: async () => {
    try {
      const data = await request('/api/v1/admin/overview', { credential: globalAdminToken || '' });
      globalTeams = data.teams || [];
      renderMultiTeamWall();
    } catch {}
  },
});

node('connect-form').addEventListener('submit', async event => {
  event.preventDefault();
  const suppliedToken = node('agent-token').value.trim();
  const alias = node('team-alias').value.trim();
  const controller = new AbortController();
  connectRequest = controller;
  node('connect-submit').disabled = true;
  message('connect-error');
  try {
    await connectWithToken(suppliedToken, alias, controller.signal);
    if (!controller.signal.aborted) node('connect-dialog').close();
  } catch (error) {
    if (controller.signal.aborted) return;
    const explanation = { 401: '凭据无效或已过期。', 403: '此凭据缺少 knowledge:read 权限。' };
    message('connect-error', explanation[error.status] ?? '连接失败，请检查 Hub 和数据库状态。');
  } finally {
    if (connectRequest === controller) node('connect-submit').disabled = false;
  }
});

node('connect-dialog').addEventListener('close', () => {
  connectRequest?.abort();
  node('connect-form').reset();
  message('connect-error');
});

for (const pill of document.querySelectorAll('#status-pills .filter-pill')) {
  pill.addEventListener('click', () => {
    currentFilter = pill.dataset.status;
    for (const other of document.querySelectorAll('#status-pills .filter-pill')) {
      other.setAttribute('aria-pressed', String(other === pill));
    }
    refreshPrivate();
  });
}

node('lookup-form').addEventListener('submit', async event => {
  event.preventDefault();
  const active = activeConn();
  if (!active) return;
  const id = node('proposal-id').value.trim();
  if (!uuidPattern.test(id)) {
    message('lookup-message', '请输入完整的候选 UUID。');
    return;
  }
  lookupRequest?.abort();
  const controller = new AbortController();
  lookupRequest = controller;
  message('lookup-message');
  node('lookup-button').disabled = true;
  try {
    const proposal = await request(`/api/v1/proposals/${id}`, { credential: active.token, signal: controller.signal });
    if (!controller.signal.aborted) showProposalDrawer(proposal);
  } catch (error) {
    if (controller.signal.aborted) return;
    if ([401, 403].includes(error.status)) removeConnection(active.key);
    else message('lookup-message', error.status === 404 ? '当前团队找不到这条候选。' : '查询暂时失败，请重试。');
  } finally {
    if (lookupRequest === controller) node('lookup-button').disabled = !activeConn();
  }
});

node('knowledge-search-form').addEventListener('submit', event => {
  event.preventDefault();
  loadKnowledgeSearch();
});

for (const pill of document.querySelectorAll('#kb-grade-pills .filter-pill')) {
  pill.addEventListener('click', () => {
    kbGradeFilter = pill.dataset.kbGrade;
    for (const other of document.querySelectorAll('#kb-grade-pills .filter-pill')) {
      other.setAttribute('aria-pressed', String(other === pill));
    }
    renderKnowledgeList();
  });
}

for (const pill of document.querySelectorAll('#kb-enforcement-pills .filter-pill')) {
  pill.addEventListener('click', () => {
    kbEnfFilter = pill.dataset.kbEnf;
    for (const other of document.querySelectorAll('#kb-enforcement-pills .filter-pill')) {
      other.setAttribute('aria-pressed', String(other === pill));
    }
    renderKnowledgeList();
  });
}

node('drawer-close').addEventListener('click', closeDrawer);
node('drawer-backdrop').addEventListener('click', closeDrawer);
node('drawer-prev').addEventListener('click', () => stepProposal(-1));
node('drawer-next').addEventListener('click', () => stepProposal(1));

document.addEventListener('keydown', event => {
  const drawerOpen = node('detail-drawer').classList.contains('is-open');
  if (drawerOpen) {
    if (event.key === 'Escape') closeDrawer();
    else if (event.key === 'ArrowUp') { event.preventDefault(); stepProposal(-1); }
    else if (event.key === 'ArrowDown') { event.preventDefault(); stepProposal(1); }
    return;
  }
  if (activeView === 'knowledge' && !['INPUT', 'TEXTAREA'].includes(document.activeElement?.tagName)) {
    if (event.key === '/') {
      event.preventDefault();
      node('knowledge-query')?.focus();
    } else if ((event.key === 'ArrowUp' || event.key === 'ArrowDown') && kbFiltered.length > 1) {
      event.preventDefault();
      const idx = kbFiltered.findIndex(h => h.entry.entry_id === kbSelectedId);
      const delta = event.key === 'ArrowDown' ? 1 : -1;
      const next = kbFiltered[(Math.max(0, idx) + delta + kbFiltered.length) % kbFiltered.length];
      kbSelectedId = next.entry.entry_id;
      renderKnowledgeList();
    }
  }
});

for (const button of document.querySelectorAll('[data-close]')) {
  button.addEventListener('click', () => node(button.dataset.close).close());
}

node('refresh-button').addEventListener('click', refresh);

// Initialize persisted theme & auth-guarded startup
try {
  const savedTheme = localStorage.getItem('apex-hub-theme-v2');
  if (savedTheme === 'light' || savedTheme === 'dark') applyTheme(savedTheme);
  else applyTheme('dark');
} catch {
  applyTheme('dark');
}

const initialHashView = window.location.hash.replace(/^#/, '');
if (initialHashView) switchView(initialHashView, { syncHash: false });
window.addEventListener('hashchange', () => {
  const hashView = window.location.hash.replace(/^#/, '') || 'overview';
  if (hashView !== activeView) switchView(hashView, { syncHash: false });
});

renderMultiTeamWall();
renderWhoIsDoingWhat();
setInterval(() => { if (!document.hidden && connections.length) refresh(); }, 30_000);

(async () => {
  const restored = await memberManager.restoreSession();
  if (restored) {
    memberManager.loadMembers();
    return;
  }
  let tempToken = '';
  try { tempToken = sessionStorage.getItem('apex_hub_temp_token') || ''; } catch {}
  if (tempToken) {
    try {
      await connectWithToken(tempToken);
      memberManager.loadMembers();
      return;
    } catch {
      try { sessionStorage.removeItem('apex_hub_temp_token'); } catch {}
    }
  }
  const next = encodeURIComponent(window.location.pathname + window.location.hash);
  window.location.replace(`/login?next=${next}`);
})();
