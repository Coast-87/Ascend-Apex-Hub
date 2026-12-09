const stages = [
  ['actors', '用户与 Agent', '研发人员或自动化 Agent 通过凭据进入所属团队，维护者负责算子族审批、撤销与回滚。', null, null, 'client', true],
  ['skill', 'Skill 客户端', '四问蒸馏先落盘到本地 SQLite 队列，重连后复用原幂等键发送。', null, null, 'client', true],
  ['sync', '快照同步', '客户端校验签名、文件摘要与撤销序号，把可信快照固定在本轮工作区。', null, null, 'client', true],
  ['local', '本地基座', 'Layer 0 为随 Skill 分发的基础知识，Layer 2 为本地算子工作区状态。', null, null, 'client', true],
  ['access', 'Hub 接入', 'REST 与本地 MCP 桥接共用凭据与团队授权，实时反映 API 可用性。', null, null, 'hub', false],
  ['intake', '候选收件', '候选、证据引用、治理任务与审计持久化写入 PostgreSQL。', '#candidates', '查看候选', 'hub', false],
  ['governance', '治理队列', 'Worker 按租约领取任务，核查证据等级、适用域与冲突；缺证或冲突转入复验。', '#queue-panel', '查看队列', 'hub', false],
  ['release', '版本发布', '获准发布的知识写入不可变版本快照，支持 Ed25519 签名与前进式回滚。', '#release-panel', '查看快照', 'hub', false],
  ['knowledge', '团队知识库', 'Layer 1 保存当前团队已发布知识与算子族模板，按撤销序号持续更新。', '#release-panel', '查看清单', 'hub', false],
  ['verification', '复验回流', '匹配环境的 Agent 领取复验任务并在工作区实测，新证据回流参与治理裁决。', null, null, 'hub', false],
];

const mainPath = ['actors', 'skill', 'access', 'intake', 'governance', 'release', 'knowledge', 'sync'];
const feedback = [
  ['governance', 'verification'],
  ['verification', 'intake'],
  ['sync', 'skill'],
  ['local', 'skill'],
];
const edges = [...mainPath.slice(1).map((id, index) => [mainPath[index], id]), ...feedback];

const map = document.querySelector('#flow-map');
const zones = document.querySelector('#flow-zones');
const clientGrid = document.querySelector('#flow-nodes-client');
const hubGrid = document.querySelector('#flow-nodes-hub');
const canvas = document.querySelector('#flow-lines');
const motionCanvas = document.querySelector('#flow-motion');
const motionContext = motionCanvas.getContext('2d');
const motionToggle = document.querySelector('#flow-motion-toggle');
const liveBadge = document.querySelector('#flow-live-badge');
const liveText = document.querySelector('#flow-live-text');
const motionPreference = matchMedia('(prefers-reduced-motion: reduce)');
const stackedLayout = matchMedia('(max-width: 1040px)');
const mobileLayout = matchMedia('(max-width: 760px)');
const number = new Intl.NumberFormat('zh-CN');
const stageById = new Map(stages.map(stage => [stage[0], stage]));
const stageTitle = id => stageById.get(id)[1];

const elements = new Map();
const wires = new Map();
const burstPulses = new Map();
const pulseDuration = 1350;

let frame = 0;
let motionAllowed = true;
let selected = 'governance';
let hovered = null;
let state = { status: null, flow: null, manifest: null, api: null, database: null, stale: false };

function isDark() {
  return document.documentElement.dataset.theme !== 'light';
}

function text(element, value) {
  if (element && element.textContent !== value) element.textContent = value;
}

function activeFocusId() {
  return hovered || selected;
}

function isConnectedEdge(from, to, focusId) {
  return from === focusId || to === focusId;
}

function showDetail(summaryParts) {
  const [, title, description, link, linkText] = stageById.get(selected);
  text(document.querySelector('#flow-detail-title'), title);
  text(document.querySelector('#flow-detail-status'), summaryParts.filter(Boolean).join(' · '));
  text(document.querySelector('#flow-detail-description'), description);
  const from = edges.filter(edge => edge[1] === selected).map(edge => stageTitle(edge[0]));
  const to = edges.filter(edge => edge[0] === selected).map(edge => stageTitle(edge[1]));
  const route = [
    from.length ? `上游: ${from.join('、')}` : '',
    to.length ? `下游: ${to.join('、')}` : '',
  ].filter(Boolean);
  text(document.querySelector('#flow-detail-route'), route.join('  →  '));
  const anchor = document.querySelector('#flow-detail-link');
  anchor.hidden = !link;
  if (link) {
    anchor.href = link;
    text(anchor, linkText);
  }
}

function indicators() {
  const { status, flow, manifest, api, database } = state;
  const shown = count => number.format(count);
  const total = counts => Object.values(counts).reduce((sum, count) => sum + count, 0);
  const counts = status?.queue ?? {};
  const waiting = counts.pending ?? 0;
  const running = counts.running ?? 0;
  const dead = counts.dead ?? 0;
  const open = flow?.verification.pending ?? 0;
  const claimed = flow?.verification.running ?? 0;
  const verified = flow?.verification.completed ?? 0;
  const intakeCount = flow ? total(flow.proposals) : 0;
  const head = status?.head_seq;

  // [cardShortLabel, detailExtraInfo, tone]
  return {
    actors: status
      ? [status.team_slug || status.space_slug || '已接入', `空间 ${status.space_slug || status.space_id.slice(0, 8)}`, 'ok']
      : ['未接入', '等待接入团队凭据'],
    skill: ['本地队列', '四问蒸馏 · SQLite 出站队列'],
    access: [api ? api.label : '检测中', 'REST / MCP stdio', api?.tone],
    intake: [
      flow ? `${shown(intakeCount)} 候选` : '—',
      flow ? `${shown(flow.batches)} 批次 · ${shown(flow.evidence)} 证据` : (database ? `数据库${database.label}` : 'PostgreSQL 持久化'),
      database?.tone === 'bad' ? 'bad' : flow && intakeCount ? 'ok' : '',
    ],
    governance: [
      status ? (running ? `${shown(running)} 执行中` : waiting ? `${shown(waiting)} 待处理` : '空闲') : '—',
      status ? `待处理 ${shown(waiting)} · 执行 ${shown(running)} · 完成 ${shown(counts.completed ?? 0)} · 耗尽 ${shown(dead)}` : '租约领取 · 证据判定',
      dead ? 'attention' : running ? 'ok' : waiting ? 'attention' : '',
    ],
    release: [
      head ? `#${head}` : status ? '未发布' : '—',
      manifest ? (manifest.signature ? 'Ed25519 已签名' : '未签名快照') : '审批 · 撤销 · 回滚',
      head ? 'ok' : '',
    ],
    knowledge: [
      manifest ? `${shown(manifest.entries.length)} 条目` : status ? '无快照' : '—',
      status ? `Layer 1 · Epoch ${shown(status.invalidation_epoch)}` : 'Layer 1 · 版本化快照',
      manifest ? 'ok' : '',
    ],
    sync: ['本地验签', '校验签名并固定本轮工作区'],
    local: ['L0 / L2', '本地基座与算子工作区状态'],
    verification: [
      flow ? (claimed ? `${shown(claimed)} 复验中` : open ? `${shown(open)} 待领取` : '空闲') : '—',
      flow ? `待领取 ${shown(open)} · 进行中 ${shown(claimed)} · 已完成 ${shown(verified)}` : '实测证据回流',
      claimed ? 'ok' : open ? 'attention' : '',
    ],
  };
}

// Compute real telemetry-driven flow velocity per edge:
// Returns { periodMs, particles } or null when the edge is genuinely idle.
function computeWireRates() {
  const rates = new Map();
  if (!state.status || state.stale || state.database?.tone === 'bad' || state.api?.tone === 'bad') {
    return rates;
  }
  const q = state.status.queue ?? {};
  const v = state.flow?.verification ?? {};
  const pending = q.pending ?? 0;
  const running = q.running ?? 0;
  const leases = state.flow?.active_governance_leases ?? 0;
  const vPending = v.pending ?? 0;
  const vRunning = v.running ?? 0;
  const backlog = pending + running;

  function rateFromLoad(load) {
    if (load <= 0) return null;
    if (load >= 12) return { periodMs: 1150, particles: 3 };
    if (load >= 4) return { periodMs: 1950, particles: 2 };
    return { periodMs: 3200, particles: 1 };
  }

  // Main ingestion pipeline scales with pending + running governance load
  const intakeRate = rateFromLoad(backlog);
  if (intakeRate) {
    rates.set('access:intake', intakeRate);
    rates.set('intake:governance', intakeRate);
    // Subtle client inflow when backlog is active
    rates.set('skill:access', { periodMs: Math.round(intakeRate.periodMs * 1.35), particles: 1 });
  }

  // Governance -> Release flows only when active leases or running jobs exist
  const govLoad = Math.max(leases, running);
  const govRate = rateFromLoad(govLoad);
  if (govRate) {
    rates.set('governance:release', govRate);
  }

  // Verification loops reflect real pending / running verification tasks
  const vOutRate = rateFromLoad(vPending + vRunning);
  if (vOutRate) rates.set('governance:verification', vOutRate);
  const vBackRate = rateFromLoad(vRunning);
  if (vBackRate) rates.set('verification:intake', vBackRate);

  return rates;
}

function updateLiveBadge() {
  if (!liveBadge || !liveText) return;
  if (state.database?.tone === 'bad' || state.api?.tone === 'bad') {
    liveBadge.dataset.state = 'bad';
    text(liveText, '连接异常');
    return;
  }
  if (state.stale) {
    liveBadge.dataset.state = 'stale';
    text(liveText, '数据已过期');
    return;
  }
  if (!state.status) {
    liveBadge.dataset.state = 'idle';
    text(liveText, '待接入');
    return;
  }
  const q = state.status.queue ?? {};
  const v = state.flow?.verification ?? {};
  const leases = state.flow?.active_governance_leases ?? 0;
  const load = (q.pending ?? 0) + (q.running ?? 0) + (v.pending ?? 0) + (v.running ?? 0);

  if (leases > 0 || (q.running ?? 0) > 0 || (v.running ?? 0) > 0) {
    liveBadge.dataset.state = 'ok';
    text(liveText, load >= 8 ? `高速运转 · ${load} 活跃` : `运转中 · ${Math.max(leases, load)} 任务`);
  } else if (load > 0) {
    liveBadge.dataset.state = 'stale';
    text(liveText, `排队中 · ${load} 待处理`);
  } else {
    liveBadge.dataset.state = 'idle';
    text(liveText, '系统空闲');
  }
}

function applyFocusDimming() {
  const focus = hovered;
  const connected = new Set();
  if (focus) {
    connected.add(focus);
    for (const [from, to] of edges) {
      if (from === focus) connected.add(to);
      if (to === focus) connected.add(from);
    }
  }
  for (const [id, { button }] of elements) {
    button.dataset.dimmed = focus && !connected.has(id) ? 'true' : 'false';
  }
}

function render() {
  const values = indicators();
  for (const [id, { button, status }] of elements) {
    const [shortLabel, detailInfo, tone] = values[id];
    const stale = state.stale && ['actors', 'intake', 'governance', 'release', 'knowledge', 'verification'].includes(id);
    button.dataset.tone = stale ? 'stale' : (tone || 'neutral');
    button.setAttribute('aria-pressed', String(selected === id));
    text(status, shortLabel);
    button.dataset.detail = stale ? `${detailInfo} · 缓存` : detailInfo;
  }
  const selectedNode = elements.get(selected);
  if (selectedNode) {
    showDetail([selectedNode.status.textContent, selectedNode.button.dataset.detail]);
  }
  const active = !state.stale && state.database?.tone !== 'bad' && (state.flow?.active_governance_leases ?? 0) > 0;
  elements.get('governance').button.dataset.active = String(active);
  updateLiveBadge();
  applyFocusDimming();
}

export function updateFlow(update) {
  const previous = state;
  state = { ...state, ...update };
  render();
  drawGraph();
  if (state.stale || state.database?.tone === 'bad') {
    clearMotion();
  } else {
    if (update.status && update.flow && canAnimate()) animateChanges(previous);
    ensureMotionLoop();
  }
}

export function redrawFlow() {
  drawGraph();
  ensureMotionLoop();
}

function canAnimate() {
  return motionAllowed && !motionPreference.matches && !document.hidden;
}

function clearMotion() {
  if (frame) cancelAnimationFrame(frame);
  frame = 0;
  burstPulses.clear();
  motionContext?.clearRect(0, 0, motionCanvas.width, motionCanvas.height);
}

function hasActiveMotion() {
  return burstPulses.size > 0 || computeWireRates().size > 0;
}

function ensureMotionLoop() {
  if (canAnimate() && hasActiveMotion()) {
    if (!frame) frame = requestAnimationFrame(paintMotion);
  } else {
    clearMotion();
  }
}

function syncMotionPreference() {
  const enabled = motionAllowed && !motionPreference.matches;
  motionToggle.disabled = motionPreference.matches;
  motionToggle.title = motionPreference.matches ? '已遵循系统的减少动态效果设置' : '';
  motionToggle.setAttribute('aria-pressed', String(enabled));
  map.dataset.motion = canAnimate() ? 'on' : 'off';
  ensureMotionLoop();
}

function animateChanges(previous) {
  const { status, flow } = state;
  if (previous.stale || !previous.flow || previous.status?.space_id !== status.space_id || previous.status.team_id !== status.team_id) return;
  const total = counts => Object.values(counts).reduce((sum, count) => sum + count, 0);
  const newProposals = total(flow.proposals) > total(previous.flow.proposals);
  const newRelease = status.head_seq > previous.status.head_seq;
  const changes = [
    ['actors:skill', newProposals || flow.batches > previous.flow.batches],
    ['skill:access', newProposals || flow.batches > previous.flow.batches || flow.evidence > previous.flow.evidence],
    ['access:intake', newProposals || flow.batches > previous.flow.batches || flow.evidence > previous.flow.evidence],
    ['intake:governance', newProposals],
    ['governance:verification', total(flow.verification) > total(previous.flow.verification)],
    ['verification:intake', (flow.verification.completed ?? 0) > (previous.flow.verification.completed ?? 0)],
    ['governance:release', newRelease],
    ['release:knowledge', newRelease],
    ['knowledge:sync', newRelease],
  ];
  const now = performance.now();
  for (const [wire, changed] of changes) {
    if (changed) burstPulses.set(wire, now);
  }
}

function positionAlong({ segments, length }, fraction) {
  let distance = Math.max(0, Math.min(1, fraction)) * length;
  for (const { from, to, size } of segments) {
    if (distance <= size) {
      const ratio = size ? distance / size : 0;
      return [from[0] + (to[0] - from[0]) * ratio, from[1] + (to[1] - from[1]) * ratio];
    }
    distance -= size;
  }
  return segments.at(-1).to;
}

function paintMotion(now) {
  frame = 0;
  if (!motionContext || !canAnimate()) return clearMotion();
  motionContext.clearRect(0, 0, motionCanvas.width, motionCanvas.height);

  const dark = isDark();
  const focus = activeFocusId();
  const rates = computeWireRates();

  // Telemetry-driven particles: only active wires move, and speed scales with real load
  for (const [key, rate] of rates) {
    const wire = wires.get(key);
    if (!wire?.length) continue;
    const [from, to] = key.split(':');
    const highlighted = hovered ? isConnectedEdge(from, to, focus) : true;
    const color = wire.returnPath ? (dark ? '#fbbf24' : '#d97706') : (dark ? '#2dd4bf' : '#0d9488');

    for (let p = 0; p < rate.particles; p += 1) {
      const offset = (p / rate.particles) * rate.periodMs;
      const progress = ((now + offset) % rate.periodMs) / rate.periodMs;
      const [x, y] = positionAlong(wire, progress);
      const fade = Math.min(1, progress * 7, (1 - progress) * 7);

      motionContext.save();
      motionContext.globalAlpha = fade * (highlighted ? (dark ? 0.92 : 0.78) : 0.2);
      motionContext.shadowColor = color;
      motionContext.shadowBlur = dark ? 11 : 4;
      motionContext.fillStyle = color;
      motionContext.beginPath();
      motionContext.arc(x, y, highlighted ? (rate.particles >= 3 ? 3.1 : 2.6) : 1.8, 0, Math.PI * 2);
      motionContext.fill();
      motionContext.restore();
    }
  }

  // Event-driven comet bursts when real state transitions happen between refreshes
  for (const [key, started] of burstPulses) {
    const progress = (now - started) / pulseDuration;
    if (progress >= 1) {
      burstPulses.delete(key);
      continue;
    }
    const wire = wires.get(key);
    if (!wire?.length) continue;
    const color = wire.returnPath ? '#f59e0b' : '#2dd4bf';
    for (const [delay, radius, alpha] of [[0.18, 2.2, 0.3], [0.09, 3.1, 0.65], [0, 4.3, 1]]) {
      const point = progress - delay;
      if (point < 0) continue;
      const [x, y] = positionAlong(wire, point);
      motionContext.save();
      motionContext.globalAlpha = Math.min(1, point * 10, (1 - progress) * 6) * alpha;
      motionContext.shadowColor = color;
      motionContext.shadowBlur = 14;
      motionContext.fillStyle = color;
      motionContext.beginPath();
      motionContext.arc(x, y, radius, 0, Math.PI * 2);
      motionContext.fill();
      motionContext.restore();
    }
  }

  if (rates.size > 0 || burstPulses.size > 0) {
    frame = requestAnimationFrame(paintMotion);
  }
}

for (const [id, name, , , , zone, isLocal] of stages) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'flow-node';
  button.dataset.node = id;
  button.dataset.local = String(isLocal);
  button.setAttribute('aria-controls', 'flow-detail');

  const title = document.createElement('span');
  title.className = 'flow-node-name';
  title.textContent = name;
  const status = document.createElement('span');
  status.className = 'flow-node-state';

  button.append(title, status);
  button.addEventListener('click', () => {
    selected = id;
    render();
    drawGraph();
    if (mobileLayout.matches) document.querySelector('#flow-detail').focus();
  });
  button.addEventListener('pointerenter', () => {
    hovered = id;
    applyFocusDimming();
    drawGraph();
  });
  button.addEventListener('pointerleave', () => {
    hovered = null;
    applyFocusDimming();
    drawGraph();
  });

  (zone === 'client' ? clientGrid : hubGrid).append(button);
  elements.set(id, { button, status });
}

document.querySelector('#flow-detail-back').addEventListener('click', () => elements.get(selected)?.button.focus());
motionToggle.addEventListener('click', () => {
  motionAllowed = !motionAllowed;
  syncMotionPreference();
});
motionPreference.addEventListener('change', syncMotionPreference);
document.addEventListener('visibilitychange', syncMotionPreference);

function drawRoundedPolyline(context, points, radius = 10) {
  if (points.length < 2) return;
  context.beginPath();
  context.moveTo(points[0][0], points[0][1]);
  for (let i = 1; i < points.length - 1; i += 1) {
    const prev = points[i - 1];
    const curr = points[i];
    const next = points[i + 1];
    const d1 = Math.hypot(curr[0] - prev[0], curr[1] - prev[1]);
    const d2 = Math.hypot(next[0] - curr[0], next[1] - curr[1]);
    const r = Math.min(radius, d1 / 2, d2 / 2);
    if (r < 1) {
      context.lineTo(curr[0], curr[1]);
      continue;
    }
    const p1x = curr[0] - ((curr[0] - prev[0]) / d1) * r;
    const p1y = curr[1] - ((curr[1] - prev[1]) / d1) * r;
    const p2x = curr[0] + ((next[0] - curr[0]) / d2) * r;
    const p2y = curr[1] + ((next[1] - curr[1]) / d2) * r;
    context.lineTo(p1x, p1y);
    context.quadraticCurveTo(curr[0], curr[1], p2x, p2y);
  }
  const last = points.at(-1);
  context.lineTo(last[0], last[1]);
  context.stroke();
}

function drawGraph() {
  const area = map.getBoundingClientRect();
  const width = map.clientWidth;
  const height = map.clientHeight;
  if (!width || !height) return;

  const scale = Math.min(2, devicePixelRatio || 1);
  canvas.width = Math.round(width * scale);
  canvas.height = Math.round(height * scale);
  canvas.style.width = `${width}px`;
  canvas.style.height = `${height}px`;
  motionCanvas.width = canvas.width;
  motionCanvas.height = canvas.height;
  motionCanvas.style.width = `${width}px`;
  motionCanvas.style.height = `${height}px`;
  motionContext?.setTransform(scale, 0, 0, scale, 0, 0);

  wires.clear();
  const context = canvas.getContext('2d');
  if (!context) return;
  context.scale(scale, scale);
  context.lineJoin = 'round';
  context.lineCap = 'round';

  const dark = isDark();
  const focus = activeFocusId();
  const activeRates = computeWireRates();
  const boxes = new Map([...elements].map(([id, { button }]) => [id, button.getBoundingClientRect()]));

  function point(id, side, fraction = 0.5) {
    const box = boxes.get(id);
    const positions = {
      left: [box.left - 3, box.top + box.height * fraction],
      right: [box.right + 3, box.top + box.height * fraction],
      top: [box.left + box.width * fraction, box.top - 3],
      bottom: [box.left + box.width * fraction, box.bottom + 3],
    };
    const [x, y] = positions[side];
    return [x - area.left - map.clientLeft, y - area.top - map.clientTop];
  }

  function arrow(key, points, returnPath = false) {
    const segments = points.slice(1).map((to, index) => {
      const from = points[index];
      return { from, to, size: Math.hypot(to[0] - from[0], to[1] - from[1]) };
    }).filter(segment => segment.size > 0);
    wires.set(key, { segments, length: segments.reduce((sum, segment) => sum + segment.size, 0), returnPath });

    const [fromId, toId] = key.split(':');
    const isHit = isConnectedEdge(fromId, toId, focus);
    const isFlowing = activeRates.has(key);
    const dimMode = Boolean(hovered);

    const baseMain = dark ? '#2dd4bf' : '#0d9488';
    const baseLoop = dark ? '#f59e0b' : '#d97706';
    const color = returnPath ? baseLoop : baseMain;

    context.save();
    context.globalAlpha = dimMode
      ? (isHit ? 0.95 : 0.14)
      : (isFlowing ? 0.88 : isHit ? 0.62 : 0.28);
    context.lineWidth = isFlowing || isHit ? 2 : 1.4;
    context.strokeStyle = color;
    context.fillStyle = color;
    if ((isFlowing || isHit) && dark) {
      context.shadowColor = color;
      context.shadowBlur = isFlowing ? 12 : 7;
    }
    context.setLineDash(returnPath ? [5, 5] : []);
    drawRoundedPolyline(context, points, 10);

    context.setLineDash([]);
    const [start, end] = points.slice(-2);
    const angle = Math.atan2(end[1] - start[1], end[0] - start[0]);
    context.beginPath();
    context.moveTo(end[0], end[1]);
    for (const offset of [-0.48, 0.48]) {
      context.lineTo(end[0] - 7 * Math.cos(angle + offset), end[1] - 7 * Math.sin(angle + offset));
    }
    context.closePath();
    context.fill();
    context.restore();
  }

  function elbow(key, from, to, guide, vertical, returnPath = true) {
    const bends = vertical ? [[guide, from[1]], [guide, to[1]]] : [[from[0], guide], [to[0], guide]];
    arrow(key, [from, ...bends, to], returnPath);
  }

  if (mobileLayout.matches) {
    for (let index = 1; index < mainPath.length; index += 1) {
      const [from, to] = mainPath.slice(index - 1, index + 1);
      arrow(`${from}:${to}`, [point(from, 'bottom'), point(to, 'top')]);
    }
    elbow('local:skill', point('local', 'left', 0.45), point('skill', 'left', 0.62), 10, true);
    elbow('sync:skill', point('sync', 'left', 0.35), point('skill', 'left', 0.35), 18, true);
    elbow('governance:verification', point('governance', 'right', 0.65), point('verification', 'right', 0.65), width - 10, true);
    elbow('verification:intake', point('verification', 'right', 0.32), point('intake', 'right', 0.4), width - 18, true);
  } else if (stackedLayout.matches) {
    arrow('actors:skill', [point('actors', 'right'), point('skill', 'left')]);
    const midY = (point('skill', 'bottom')[1] + point('access', 'top')[1]) / 2;
    elbow('skill:access', point('skill', 'bottom', 0.72), point('access', 'top', 0.5), midY, false, false);
    arrow('access:intake', [point('access', 'right'), point('intake', 'left')]);
    arrow('intake:governance', [point('intake', 'right'), point('governance', 'left')]);
    const hubMidY = (point('governance', 'bottom')[1] + point('release', 'top')[1]) / 2;
    elbow('governance:release', point('governance', 'bottom', 0.3), point('release', 'top', 0.5), hubMidY, false, false);
    arrow('release:knowledge', [point('release', 'left'), point('knowledge', 'right')]);
    elbow('knowledge:sync', point('knowledge', 'top', 0.25), point('sync', 'bottom', 0.5), midY - 12, false, false);
    arrow('governance:verification', [point('governance', 'bottom', 0.78), point('verification', 'top', 0.78)], true);
    elbow('verification:intake', point('verification', 'top', 0.2), point('intake', 'bottom', 0.72), hubMidY - 10, false, true);
    arrow('sync:skill', [point('sync', 'top', 0.66), point('skill', 'bottom', 0.3)], true);
    elbow('local:skill', point('local', 'top', 0.78), point('skill', 'bottom', 0.14), (point('local', 'top')[1] + point('skill', 'bottom')[1]) / 2, false, true);
  } else {
    arrow('actors:skill', [point('actors', 'right'), point('skill', 'left')]);
    arrow('skill:access', [point('skill', 'right'), point('access', 'left')]);
    arrow('access:intake', [point('access', 'right'), point('intake', 'left')]);
    arrow('intake:governance', [point('intake', 'right'), point('governance', 'left')]);

    const lowerY = point('release', 'top')[1];
    const upperY = point('governance', 'bottom')[1];
    const gap = lowerY - upperY;

    elbow('governance:release', point('governance', 'bottom', 0.28), point('release', 'top', 0.5), upperY + gap * 0.62, false, false);
    arrow('release:knowledge', [point('release', 'left'), point('knowledge', 'right')]);
    arrow('knowledge:sync', [point('knowledge', 'left'), point('sync', 'right')]);

    arrow('governance:verification', [point('governance', 'bottom', 0.8), point('verification', 'top', 0.8)], true);
    elbow('verification:intake', point('verification', 'top', 0.2), point('intake', 'bottom', 0.74), upperY + gap * 0.24, false, true);
    arrow('sync:skill', [point('sync', 'top', 0.66), point('skill', 'bottom', 0.66)], true);
    elbow('local:skill', point('local', 'top', 0.78), point('skill', 'bottom', 0.3), upperY + gap * 0.48, false, true);
  }
}

new ResizeObserver(drawGraph).observe(zones);
stackedLayout.addEventListener('change', drawGraph);
mobileLayout.addEventListener('change', drawGraph);
syncMotionPreference();
render();
drawGraph();
