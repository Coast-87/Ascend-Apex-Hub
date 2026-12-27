/* Team overview, leaderboard, operators and detail drawer */

import {
  apiFetch,
  apiGetOptional,
  bucketStatusMeta,
  byId,
  clear,
  decisionMeta,
  el,
  fmtNum,
  fmtRelativeAge,
  opOrder,
  showToast,
  state,
  svgEl,
  tagEl,
  updateTaskBadge,
} from './api.js?v=13';
import { openDiffModal } from './modals.js?v=14';
import { renderOpResearchSummary } from './probe-review.js?v=13';
import { queryResearchView } from './research.js?v=13';

let drawerOpSlug = '';
let drawerRequest = 0;
let drawerTab = 'buckets';
let drawerDetail = null;
let drawerDossier = null;
let drawerProbes = [];
let drawerResearch = { scopesResp: null, researchResp: null, errorMessage: null };
let savedHomeNav = () => {};
let savedHomeJumpAi = () => {};

const dayMs = 86_400_000;
const symbols = '/manage/assets/apex-symbols.svg?v=2#';
let overviewRequest = 0;
let sortColumn = '';
let direction = 1;
let eventsExpanded = false;

function icon(name) {
  const svg = svgEl('svg', { class: 'ic', 'aria-hidden': 'true' });
  svg.append(svgEl('use', { href: symbols + name }));
  return svg;
}

function topFive(op) {
  return op.online_rank > 0 && op.online_rank <= 5;
}

function isSealedOp(op) {
  return topFive(op) || op.route_track === 'SEALED' || op.route_track === 'SATURATED';
}

function gapOf(op) {
  const leader = op.leader_score_clean ?? op.leader_score;
  if (!Number.isFinite(leader) || !Number.isFinite(op.main_best_score)) return null;
  return Math.max(0, leader - op.main_best_score);
}

function weightedGap(op) {
  const gap = gapOf(op);
  return gap === null ? -1 : gap * Math.max(1, Number(op.difficulty_weight || 1));
}

function dateLabel(time) {
  const d = new Date(time);
  const clock = d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false });
  return d.toDateString() === new Date().toDateString() ? clock : `${d.getMonth() + 1}/${d.getDate()} ${clock}`;
}

// Both graphs use observed timestamps. Never fill missing days or synthesize a baseline.
export function samples(history, key, days) {
  const now = Date.now();
  const cutoff = now - days * dayMs;
  return (Array.isArray(history) ? history : [])
    .map((p) => ({ time: Date.parse(p?.at), value: p?.[key] }))
    .filter((p) => p.time >= cutoff && p.time <= now && Number.isFinite(p.value) && (key !== 'rank' || p.value > 0))
    .sort((a, b) => a.time - b.time);
}

export function trend(points, id, ranking = false, compact = false) {
  const first = points[0];
  const last = points.at(-1);
  if (points.length < 2 || first.time === last.time) return null;

  const detailed = ranking && !compact;
  const w = detailed ? 390 : 90;
  const h = detailed ? 124 : compact ? 46 : 32;
  const pad = detailed ? 11 : 4;
  const values = points.map((p) => p.value);
  const min = Math.min(...values);
  const max = Math.max(...values);
  const label = (p) => `${dateLabel(p.time)} ${ranking ? '第 ' + p.value + ' 名' : fmtNum(p.value, 2) + ' 分'}`;
  const svg = svgEl('svg', {
    viewBox: `0 0 ${w} ${h}`,
    role: 'img',
    'aria-label': label(first) + ' 至 ' + label(last),
  });
  const defs = svgEl('defs');
  const grad = svgEl('linearGradient', { id, x2: 0, y2: 1 });
  grad.append(
    svgEl('stop', { 'stop-color': 'var(--blue)', 'stop-opacity': '.21' }),
    svgEl('stop', { offset: 1, 'stop-color': 'var(--blue)', 'stop-opacity': 0 }),
  );
  defs.append(grad);
  svg.append(defs);
  if (detailed) {
    for (const y of [pad, h / 2, h - pad]) {
      svg.append(svgEl('line', { x1: pad, x2: w - pad, y1: y, y2: y, stroke: 'var(--edge)', 'stroke-dasharray': '4 4' }));
    }
  }
  const plot = points.map((p) => {
    const offset = ranking ? p.value - min : max - p.value;
    const x = pad + ((p.time - first.time) / (last.time - first.time)) * (w - pad * 2);
    const y = min === max ? h / 2 : pad + (offset / (max - min)) * (h - pad * 2);
    return { x: x.toFixed(2), y: y.toFixed(2) };
  });
  const d = 'M' + plot.map(({ x, y }) => `${x} ${y}`).join('L');
  svg.append(
    svgEl('path', { d: `${d}L${w - pad} ${h}H${pad}Z`, fill: `url(#${id})` }),
    svgEl('path', {
      d, fill: 'none', stroke: 'var(--blue)', 'stroke-width': ranking ? 2.5 : 1.7,
      'stroke-linecap': 'round', 'stroke-linejoin': 'round',
    }),
  );
  if (detailed) {
    // At up to one observation per hour, 30 days would otherwise be a solid band of dots.
    plot.forEach(({ x, y }, i) => {
      const end = i === plot.length - 1;
      if (plot.length > 30 && i && !end) return;
      const dot = svgEl('circle', {
        cx: x, cy: y, r: end ? 5 : 3, fill: end ? 'var(--blue)' : 'var(--paper)',
        stroke: 'var(--blue)', 'stroke-width': 2,
      });
      const title = svgEl('title');
      title.textContent = label(points[i]);
      dot.append(title);
      svg.append(dot);
    });
  }
  if (compact) {
    const { x, y } = plot.at(-1);
    svg.append(svgEl('circle', { cx: x, cy: y, r: 4, fill: 'var(--blue)' }));
    svg.setAttribute('class', 'aw-line');
  }
  return svg;
}

function renderRankChart() {
  const wrap = byId('rank-chart');
  const points = samples(state.overview?.kpi?.rank_history, 'rank', state.rankDays);
  const chart = trend(points, 'rank-fill', true);
  if (!chart) {
    wrap.replaceChildren(el('div', 'empty', '该时段的排名记录不足两次，请同步榜单'));
    return;
  }
  const labels = el('div', 'rank-labels');
  for (const { time, value } of [points[0], points.at(-1)]) {
    labels.append(el('span', '', `${dateLabel(time)}　#${value}`));
  }
  wrap.replaceChildren(chart, labels);
}

function renderLeaderboard(kpi) {
  const list = byId('home-leaderboard');
  const summary = byId('home-rank-summary');
  const top = Array.isArray(kpi.leaderboard_top) ? kpi.leaderboard_top : [];
  const teamName = kpi.board_team_name?.trim() || '';
  const rank = kpi.team_rank ? `#${kpi.team_rank}${kpi.estimated_rank ? '（估算）' : ''}` : '暂无排名';
  summary.replaceChildren(
    el('span', '', teamName || '未绑定队名'),
    el('strong', '', rank),
    el('strong', '', kpi.team_total_score == null ? '—' : fmtNum(kpi.team_total_score, 2) + ' 分'),
  );
  clear(list);
  if (!top.length) {
    list.append(el('div', 'empty', teamName ? '暂无总榜数据，请同步榜单' : '绑定队名并同步后查看赛事榜单'));
    return;
  }
  for (const row of top) {
    const isMe = teamName && String(row.team || '').trim().toLowerCase() === teamName.toLowerCase();
    const div = el('div', `lb-row${isMe ? ' me' : ''}`);
    div.append(
      el('span', 'lb-rank', row.rank ? '#' + row.rank : '—'),
      el('span', 'lb-name', row.team || '—'),
      el('span', 'lb-score', fmtNum(row.score, 2)),
    );
    list.append(div);
  }
}

function renderRanking(kpi, ops) {
  const rank = byId('kpi-rank');
  const hint = byId('home-brief');
  const delta = byId('kpi-rank-delta');
  const points = samples(kpi.rank_history, 'rank', 7);
  rank.textContent = '—';
  hint.textContent = kpi.board_team_name ? '待同步榜单' : '未绑定队名';
  delta.hidden = true;
  if (kpi.team_rank) {
    rank.replaceChildren(el('span', '', '#'), String(kpi.team_rank));
    hint.textContent = kpi.estimated_rank ? '估算排名' : '';
    if (!kpi.estimated_rank && points.length > 1 && points.at(-1).value === kpi.team_rank) {
      const diff = points[0].value - kpi.team_rank;
      const chip = el('span', diff < 0 ? 'down' : '');
      if (diff) chip.append(icon('arrow-up'), String(Math.abs(diff)));
      else chip.textContent = '持平';
      const start = dateLabel(points[0].time);
      delta.replaceChildren(chip, '较 ' + start.split(' ')[0]);
      delta.setAttribute('aria-label', `较 ${start} ${diff ? (diff > 0 ? '上升' : '下降') + Math.abs(diff) + ' 名' : '持平'}`);
      delta.hidden = false;
    }
  }
  hint.hidden = !hint.textContent;
  rank.setAttribute('aria-label', `战队总排名 ${rank.textContent} ${hint.textContent}，查看排名走势`);
  byId('kpi-total').textContent = fmtNum(kpi.team_total_score, 2);
  const gap = byId('kpi-gap');
  gap.previousElementSibling.textContent = kpi.estimated_gap_to_top10 ? '距前十（估算）' : '距前十';
  gap.textContent = fmtNum(kpi.gap_to_top10, 2);
  if (kpi.gap_to_top10 != null) gap.append(el('small', '', '分'));
  const count = byId('kpi-top-five');
  count.textContent = '—';
  if (ops.length) count.replaceChildren(String(ops.filter(topFive).length), el('em', '', ' / ' + ops.length));

  renderLeaderboard(kpi);
  renderRankChart();
}

function renderSyncTime({ ops, recent_events }) {
  const latest = Math.max(...ops.map((op) => Date.parse(op.last_board_sync_at)).filter(Number.isFinite));
  const sync = Array.isArray(recent_events) && recent_events.find((event) => event.kind === 'board.synced');
  const warning = sync && ['warn', 'error'].includes(sync.severity) && Date.parse(sync.created_at) >= latest;
  const stamp = byId('home-sync-time');
  stamp.hidden = !warning && !Number.isFinite(latest);
  stamp.classList.toggle('warning', Boolean(warning));
  if (stamp.hidden) return;
  const dt = new Date(latest);
  const label = dt.toDateString() === new Date().toDateString()
    ? dateLabel(latest) : `${dt.getMonth() + 1}/${dt.getDate()}`;
  stamp.textContent = warning ? '同步有告警' : label + ' 同步';
  stamp.title = warning ? sync.summary : '最近一次算子榜单同步 ' + dt.toLocaleString('zh-CN');
}

function renderResourceRings(kpi) {
  const remain = kpi.main_submitters > 0 && Number.isFinite(kpi.main_daily_limit) && Number.isFinite(kpi.main_daily_used)
    ? Math.max(0, kpi.main_daily_limit - kpi.main_daily_used) : null;
  function meter(ringId, labelId, value, limit) {
    const ratio = limit > 0 && value > 0 ? Math.min(1, value / limit) : 0;
    const arc = byId(ringId);
    arc.setAttribute('stroke-dasharray', `${100 * ratio} ${100 * (1 - ratio)}`);
    arc.setAttribute('stroke-linecap', ratio > 0 ? 'round' : 'butt');
    byId(labelId).replaceChildren(String(value ?? '—'), el('small', '', ' / ' + (limit ?? '—')));
  }
  meter('npu-ring', 'kpi-npu', kpi.active_npus, kpi.total_npus);
  meter('quota-ring', 'kpi-quota', remain, kpi.main_submitters > 0 ? kpi.main_daily_limit : null);
  if (kpi.main_submitters === 0) byId('kpi-quota').textContent = '未接入';
  byId('kpi-agents').textContent = kpi.online_agents ?? '—';
}

function opStatusBadge(op) {
  if (op.bench_mode === 'CALIBRATE_BENCH') return ['待校准', 'amber'];
  if (op.bench_mode === 'HALT_FOR_HUMAN') return ['待介入', 'amber'];
  if (op.active_leases?.length || op.bucket_counts?.leased) return ['优化中', 'blue'];
  if (topFive(op)) return ['前五', 'green'];
  if (op.route_track === 'SATURATED') return ['已饱和', 'violet'];
  if (op.route_track === 'SEALED') return ['已封口', 'green'];
  if (gapOf(op) >= 8) return ['优先', 'amber'];
  return ['待优化', 'gray'];
}

function compareOps(a, b) {
  const values = {
    rank: (op) => op.online_rank || null,
    gap: gapOf,
    score: (op) => op.main_best_score,
  };
  if (sortColumn === 'name') {
    return direction * (opOrder(a.op_slug) - opOrder(b.op_slug) ||
      (a.display_name || a.op_slug).localeCompare(b.display_name || b.op_slug, 'zh-CN'));
  }
  if (sortColumn) {
    const left = values[sortColumn](a);
    const right = values[sortColumn](b);
    if (left == null || right == null) return Number(left == null) - Number(right == null);
    return direction * (left - right);
  }
  return weightedGap(b) - weightedGap(a) || opOrder(a.op_slug) - opOrder(b.op_slug);
}

function renderOpsTable() {
  const query = byId('op-query').value.trim().toLowerCase();
  const rows = state.ops.filter((op) => {
    if (state.opFilter === 'focus' && isSealedOp(op)) return false;
    if (state.opFilter === 'sealed' && !isSealedOp(op)) return false;
    return [op.op_slug, op.display_name, op.problem_id].join(' ').toLowerCase().includes(query);
  }).sort(compareOps);
  const box = byId('home-op-table');
  clear(box);
  byId('home-op-count').textContent = state.overview ? rows.length : '—';
  byId('home-ops-empty').hidden = Boolean(rows.length);
  byId('btn-reset-ops').hidden = !state.ops.length;
  if (state.overview) byId('home-ops-message').textContent = state.ops.length ? '没有匹配的算子' : '战队暂无算子';
  for (const b of document.querySelectorAll('#op-filter-seg button')) {
    b.setAttribute('aria-pressed', b.dataset.filter === state.opFilter);
    b.classList.toggle('active', b.dataset.filter === state.opFilter);
  }
  for (const btn of document.querySelectorAll('#view-home [data-sort]')) {
    const active = btn.dataset.sort === sortColumn;
    if (active) btn.parentElement.setAttribute('aria-sort', direction === 1 ? 'ascending' : 'descending');
    else btn.parentElement.removeAttribute('aria-sort');
    btn.querySelector('use').setAttribute('href', symbols + (active ? 'arrow-up' : 'chevrons-up-down'));
  }

  for (const [i, op] of rows.entries()) {
    const row = el('tr');
    const name = el('td');
    const btn = el('button', 'opname');
    btn.type = 'button';
    btn.setAttribute('aria-haspopup', 'dialog');
    btn.title = op.op_slug;
    const index = op.op_slug.match(/^\d+(?=-)/)?.[0];
    if (index) btn.append(el('span', 'opid', index));
    const label = el('span');
    const nameParts = (op.display_name || op.op_slug.replace(/^\d+-/, '')).split(/(?<=[a-z])(?=[A-Z][a-z])/);
    for (const part of nameParts) {
      if (label.firstChild) label.append(el('wbr'));
      label.append(part);
    }
    btn.append(label);
    name.append(btn);

    const rank = el('td', '', '—');
    if (op.online_rank > 0) rank.replaceChildren(el('span', 'hash', '#'), String(op.online_rank));
    const gap = el('td', '', fmtNum(gapOf(op), 2));
    gap.title = gapOf(op) == null ? '缺少榜单得分' : `难度权重 ${op.difficulty_weight ?? 1}，加权分差 ${fmtNum(weightedGap(op), 2)}`;
    const graph = el('td');
    const points = samples(op.score_history, 'score', 7);
    const mini = trend(points, 'op-fill-' + i);
    graph.title = mini?.getAttribute('aria-label') || '最近 7 天的榜单得分记录不足两次';
    graph.append(mini || el('span', 'trend-empty', '—'));

    const status = el('td');
    const [text, color] = opStatusBadge(op);
    status.append(el('span', 'op-tag ' + color, text));
    status.title = [op.route_track, op.bench_mode].filter(Boolean).join(' / ');
    const arrow = el('td');
    arrow.append(icon('chevron-right'));
    row.append(name, rank, el('td', '', fmtNum(op.main_best_score, 2)), gap, graph, status, arrow);
    row.addEventListener('click', () => openOpDrawer(op.op_slug));
    box.append(row);
  }
}

function eventMeta(ev) {
  if (ev.severity === 'error' || ev.severity === 'warn') return ['target', 'amber'];
  if (ev.kind?.startsWith('node.')) return ['cpu', 'green'];
  if (ev.severity === 'success') return ['circle-check', 'green'];
  if (/^(skill|kb)\./.test(ev.kind)) return ['book-open', 'violet'];
  if (ev.kind?.startsWith('board.')) return ['trophy', 'blue'];
  return ['bot', 'blue'];
}

export function openTeamEvent(ev) {
  if (ev.op_slug) {
    if (ev.severity === 'warn' || ev.severity === 'error') savedHomeJumpAi(ev.op_slug);
    else openOpDrawer(ev.op_slug);
  } else if (/^(kb|skill)\./.test(ev.kind)) savedHomeNav('kb');
  else if (ev.kind?.startsWith('board.')) byId('kpi-rank').click();
  else if (ev.kind?.startsWith('command_center.')) savedHomeNav('ai', { board: true, opSlug: '' });
  else savedHomeNav('compute', { computeTab: 'resources' });
}

function renderActivityFeed() {
  const list = state.overview?.recent_events;
  const box = byId('home-activity-feed');
  const toggle = byId('btn-home-events');
  clear(box);
  toggle.hidden = !Array.isArray(list) || list.length <= 6;
  toggle.setAttribute('aria-expanded', eventsExpanded);
  toggle.textContent = eventsExpanded ? '收起动态' : '全部动态';
  if (!Array.isArray(list) || !list.length) {
    box.append(el('div', 'empty', Array.isArray(list) ? '暂无近期动态' : '未能加载团队动态'));
    return;
  }
  for (const ev of eventsExpanded ? list : list.slice(0, 6)) {
    const [symbol, color] = eventMeta(ev);
    const op = state.ops.find((o) => o.op_slug === ev.op_slug);
    const entry = el('button', 'entry');
    entry.type = 'button';
    const badge = el('span', 'event-icon ' + color);
    badge.append(icon(symbol));
    const body = el('span', 'story');
    const title = el('strong', '', ev.summary || ev.kind || '系统事件');
    entry.title = title.textContent;
    body.append(title, el('small', '', op?.display_name || ev.op_slug || ev.actor_name || ev.kind));
    const time = el('time', '', fmtRelativeAge(ev.created_at));
    if (ev.created_at) time.dateTime = ev.created_at;
    entry.append(badge, body, time);
    entry.addEventListener('click', () => openTeamEvent(ev));
    box.append(entry);
  }
}

export function openHomeEvents() {
  eventsExpanded = true;
  renderActivityFeed();
  byId('home-activity-feed').closest('section').scrollIntoView({ block: 'start' });
}

export async function loadHomeView() {
  const epoch = state.workspaceEpoch;
  const request = ++overviewRequest;
  const stale = () => epoch !== state.workspaceEpoch || request !== overviewRequest;
  let data;
  try {
    data = await apiFetch('/api/v1/workflow/overview');
    if (!data?.kpi || !Array.isArray(data.ops)) throw new Error('战队总览数据不完整');
  } catch (error) {
    if (stale()) return;
    byId('home-notice').hidden = false;
    byId('home-notice-text').textContent = state.overview
      ? '刷新失败，当前仍显示上次加载的数据。' : '无法加载战队总览。';
    if (!state.overview) {
      byId('home-brief').textContent = '加载失败';
      byId('home-ops-message').textContent = '未能加载算子';
      renderActivityFeed();
    }
    throw error;
  }
  if (stale()) return;
  byId('home-notice').hidden = true;
  state.overview = data;
  state.ops = data.ops;
  renderRanking(data.kpi, data.ops);
  renderSyncTime(data);
  renderResourceRings(data.kpi);
  renderOpsTable();
  renderActivityFeed();

  const kitVer = data.contest_kit?.version || '版本未上报';
  const seq = data.kpi.skill_release_seq;
  byId('btn-home-skill-ver').querySelector('span').textContent =
    `Skill ${kitVer}${seq ? ' · v' + seq : ''}`;

  // Lightweight badge refresh for KB curation, pending skill rules & active orders
  const [curData, skillsData, ccData] = await Promise.all([
    apiGetOptional('/api/v1/kb/curation-queue?limit=80'),
    apiGetOptional('/api/v1/skills/status'),
    apiGetOptional('/api/v1/command-center/tasks?board_only=true&limit=1'),
  ]);
  if (stale()) return;
  const pendingCur = (Array.isArray(curData?.items) ? curData.items : []).filter((c) =>
    ['pending_curate', 'ready_review', 'auto_submitted'].includes(c.status),
  ).length;
  const pendingSkill = (Array.isArray(skillsData?.rules) ? skillsData.rules : []).filter((r) =>
    ['NEEDS_REVIEW', 'CANDIDATE'].includes(String(r.state || '').toUpperCase()),
  ).length;
  const pendingKb = pendingCur + pendingSkill;
  const kbBadge = byId('nav-kb-count');
  kbBadge.textContent = String(pendingKb);
  kbBadge.hidden = pendingKb <= 0;
  const pending = byId('btn-home-kb-pending');
  pending.textContent = pendingKb > 0 ? `知识库 · ${pendingKb} 条待审` : '知识库';
  pending.title = curData && skillsData ? '查看知识库' : '待审统计未全部加载，点击查看知识库';

  updateTaskBadge(ccData);
}

/* Operator details, including the score history hidden on small screens. */
function renderScoreSummary(op) {
  const summary = el('div', 'soft-box op-score-summary');
  const values = el('div');
  for (const [label, value] of [
    ['单题排名', op.online_rank > 0 ? '#' + op.online_rank : '—'],
    ['最高分', fmtNum(op.main_best_score, 2)],
    ['距榜首', fmtNum(gapOf(op), 2)],
  ]) {
    const cell = el('div');
    cell.append(el('span', 'lbl', label), el('b', '', value));
    values.append(cell);
  }
  const line = el('div', 'op-score-chart');
  const chart = trend(samples(op.score_history, 'score', 7), 'drawer-score-fill');
  line.append(el('span', 'lbl', '7 天得分趋势'), chart || el('span', 'lbl', '得分记录不足两次'));
  summary.append(values, line);
  return summary;
}

function renderCorrelationScatter(points, rho, tau) {
  const box = el('div', 'soft-box');
  const top = el('div', 'row-between');
  top.appendChild(el('span', 'lbl', '本地与线上相关性'));
  top.appendChild(tagEl(`ρ = ${fmtNum(rho, 2)} · τ = ${fmtNum(tau, 2)}`, rho >= 0.5 ? 'c-green' : 'c-orange'));
  box.appendChild(top);

  const pts = (Array.isArray(points) ? points : [])
    .map((p) => ({
      local_proxy: p.local_proxy,
      yVal: p.probe_median_score ?? p.est_hid,
      is_counterexample: Boolean(p.is_counterexample),
    }))
    .filter((p) => typeof p.local_proxy === 'number' && typeof p.yVal === 'number');
  if (pts.length < 2) {
    box.appendChild(el('span', 'lbl', '样本不足 2 条，暂不绘制散点'));
    return box;
  }
  const W = 420;
  const H = 104;
  const xs = pts.map((p) => p.local_proxy);
  const ys = pts.map((p) => p.yVal);
  const minX = Math.min(...xs);
  const maxX = Math.max(...xs) || minX + 1;
  const minY = Math.min(...ys);
  const maxY = Math.max(...ys) || minY + 1;

  const svg = svgEl('svg', { viewBox: `0 0 ${W} ${H}` });
  svg.appendChild(svgEl('line', { x1: 20, y1: H - 16, x2: W - 16, y2: H - 16, stroke: 'var(--line)' }));
  for (const p of pts) {
    const cx = 26 + ((p.local_proxy - minX) / Math.max(0.001, maxX - minX)) * (W - 52);
    const cy = H - 22 - ((p.yVal - minY) / Math.max(0.001, maxY - minY)) * (H - 36);
    svg.appendChild(
      svgEl('circle', {
        cx: cx.toFixed(1),
        cy: cy.toFixed(1),
        r: '4.5',
        fill: p.is_counterexample ? 'var(--red)' : 'var(--blue)',
      }),
    );
  }
  box.appendChild(svg);
  return box;
}

function renderDrawerBody() {
  document.querySelectorAll('#dr-seg button').forEach((b) => {
    b.classList.toggle('active', b.dataset.dr === drawerTab);
  });
  const body = byId('dr-body');
  clear(body);
  if (!drawerDetail) {
    body.appendChild(el('div', 'empty', '加载中...'));
    return;
  }

  if (drawerTab === 'buckets') {
    const st = drawerDetail.state || {};
    const op = state.ops.find((item) => item.op_slug === drawerOpSlug);
    if (op) body.append(renderScoreSummary(op));
    const lf = drawerDossier?.dossier?.local_frontier || null;
    if (lf && (lf.opt_tag || lf.working_rev != null || lf.active_direction)) {
      const fBox = el('div', 'soft-box');
      const head = el('div', 'row-between');
      head.appendChild(
        el(
          'b',
          'mono',
          `本地前沿 ${lf.opt_tag || 'wip'} · working_rev=${lf.working_rev ?? '—'} (base_rev=${lf.hub_base_rev ?? st.base_rev ?? 0})`,
        ),
      );
      const momMap = {
        advancing: ['正收益推进', 'c-green'],
        exploring: ['探索中', 'c-blue'],
        stuck: ['本地受阻', 'c-orange'],
        need_help: ['请求协助', 'c-red'],
      };
      const [mLbl, mCls] = momMap[lf.momentum] || [lf.momentum || '探索中', 'c-blue'];
      head.appendChild(tagEl(mLbl, mCls));
      fBox.appendChild(head);
      if (lf.active_direction) {
        fBox.appendChild(el('span', 'lbl', `主攻方向：${lf.active_direction}`));
      }
      if (lf.msprof_bottleneck) {
        fBox.appendChild(el('span', 'lbl', `msprof 瓶颈：${lf.msprof_bottleneck}`));
      }
      const mEntries = Object.entries(lf.local_metrics || {});
      if (mEntries.length) {
        fBox.appendChild(
          el(
            'span',
            'lbl mono',
            mEntries.slice(0, 5).map(([k, v]) => `${k}=${v}`).join(' · '),
          ),
        );
      }
      if (Array.isArray(lf.recent_wins) && lf.recent_wins.length) {
        const w = lf.recent_wins[0];
        const wTxt =
          typeof w === 'string'
            ? w
            : w && typeof w === 'object'
              ? `${w.opt_tag || ''} ${w.summary || ''}`.trim()
              : '';
        if (wTxt) fBox.appendChild(el('span', 'lbl', `最近实测正收益：${wTxt}`));
      }
      if (lf.need_help) {
        fBox.appendChild(el('span', 'lbl', `求助：${lf.need_help}`));
      }
      fBox.appendChild(
        el(
          'span',
          'lbl mono',
          `seq #${lf.frontier_seq ?? 0} · 更新 ${fmtRelativeAge(lf.updated_at)}`,
        ),
      );
      body.appendChild(fBox);
    }
    const anchors = el('div', 'two-col');
    const a1 = el('div', 'soft-box');
    a1.appendChild(el('span', 'lbl', '主线 h/v 锚点'));
    a1.appendChild(el('b', 'mono', Number(st.main_best_hv || 0) > 0 ? fmtNum(st.main_best_hv, 4) : '未锚定'));
    anchors.appendChild(a1);
    const a2 = el('div', 'soft-box');
    a2.appendChild(el('span', 'lbl', '可见 / 隐藏估算'));
    const visTxt = st.vis_mean !== null && st.vis_mean !== undefined ? fmtNum(st.vis_mean, 2) : '—';
    const hidTxt = st.est_hid !== null && st.est_hid !== undefined ? fmtNum(st.est_hid, 2) : '—';
    a2.appendChild(el('b', 'mono', `${visTxt} / ${hidTxt}`));
    anchors.appendChild(a2);
    body.appendChild(anchors);

    const grid = el('div', 'two-col');
    for (const b of drawerDetail.buckets || []) {
      const box = el('div', 'soft-box');
      box.appendChild(el('span', 'lbl mono', `${b.bucket_key} (${b.size_band})`));
      box.appendChild(el('b', 'mono', b.last_w_bi_ratio ? `w_bi ${fmtNum(b.last_w_bi_ratio, 2)}` : b.current_level || 'L0'));
      const bm = bucketStatusMeta(b.status);
      box.appendChild(tagEl(bm.label, bm.cls));
      grid.appendChild(box);
    }
    body.appendChild(grid);
    body.appendChild(
      renderCorrelationScatter(
        drawerDetail.correlation_points,
        drawerDetail.state?.corr_rho,
        drawerDetail.state?.corr_tau,
      ),
    );
    return;
  }

  if (drawerTab === 'runs') {
    const runs = drawerDetail.recent_runs || [];
    if (!runs.length) {
      body.appendChild(el('div', 'empty', '暂无实验记录'));
      return;
    }
    const table = el('table', 'clean-table');
    const thead = el('thead');
    const hr = el('tr');
    for (const h of ['Run', '策略', '得分', '裁决', '']) hr.appendChild(el('th', '', h));
    thead.appendChild(hr);
    table.appendChild(thead);
    const tbody = el('tbody');
    for (const r of runs) {
      const tr = el('tr');
      tr.appendChild(el('td', 'mono', `#${String(r.id || '').slice(0, 6)}`));
      tr.appendChild(el('td', 'mono', r.strategy_tag || '—'));
      tr.appendChild(el('td', 'mono', fmtNum(r.probe_median_score ?? r.main_score, 1)));
      const dm = decisionMeta(r.decision);
      const tdDec = el('td');
      tdDec.appendChild(tagEl(dm.label, dm.cls));
      tr.appendChild(tdDec);
      const tdAct = el('td');
      const bDiff = el('button', 'btn-link', 'Diff');
      bDiff.type = 'button';
      bDiff.addEventListener('click', () => openDiffModal(r));
      tdAct.appendChild(bDiff);
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    body.appendChild(table);
    return;
  }

  if (drawerTab === 'probes') {
    const resWrap = el('div', 'stack-list');
    renderOpResearchSummary(resWrap, {
      opSlug: drawerOpSlug,
      scopesResp: drawerResearch.scopesResp,
      researchResp: drawerResearch.researchResp,
      errorMessage: drawerResearch.errorMessage,
      onOpenEvidence: (slug) => {
        byId('op-drawer').hidden = true;
        savedHomeNav('kb', { stage: 'probes', opSlug: slug });
      },
      onCreateDraft: (slug, prompt) => {
        byId('op-drawer').hidden = true;
        savedHomeJumpAi(slug, prompt);
      },
    });
    body.appendChild(resWrap);

    if (drawerProbes === null) {
      body.appendChild(el('div', 'empty', '未能加载探针记录，请重新打开算子重试'));
      return;
    }
    if (!drawerProbes.length) {
      body.appendChild(el('div', 'empty', '本题暂无探针记录'));
      return;
    }
    for (const p of drawerProbes.slice(0, 12)) {
      const box = el('div', 'soft-box');
      const head = el('div', 'row-between');
      head.appendChild(el('b', 'mono', p.target_signature || p.probe_kind || 'probe'));
      const tags = el('div', 'toolbar-group');
      if (p.is_noise_only) tags.appendChild(tagEl('纯噪声', 'c-muted'));
      tags.appendChild(tagEl(p.status || 'done', p.status === 'completed' ? 'c-green' : 'c-blue'));
      head.appendChild(tags);
      box.appendChild(head);
      const rm = p.raw_metrics || {};
      const mParts = [];
      if (p.score !== null && p.score !== undefined) mParts.push(`分 ${fmtNum(p.score, 2)}`);
      if (p.est_hid !== null && p.est_hid !== undefined) mParts.push(`隐 ${fmtNum(p.est_hid, 2)}`);
      if (p.hv !== null && p.hv !== undefined) mParts.push(`h/v ${fmtNum(p.hv, 3)}`);
      if (rm.paired_delta_score !== null && rm.paired_delta_score !== undefined) {
        const s = Number(rm.paired_delta_score);
        mParts.push(`配对Δ分 ${s >= 0 ? '+' : ''}${fmtNum(s, 2)}`);
      }
      if (rm.paired_delta_hv !== null && rm.paired_delta_hv !== undefined) {
        const h = Number(rm.paired_delta_hv);
        mParts.push(`配对Δhv ${h >= 0 ? '+' : ''}${fmtNum(h, 4)}`);
      }
      if (rm.paired_node_id) mParts.push(`节点 ${rm.paired_node_id}`);
      if (mParts.length) box.appendChild(el('span', 'lbl mono', mParts.join(' · ')));
      if (p.conclusion) box.appendChild(el('span', 'lbl', p.conclusion));
      body.appendChild(box);
    }
    return;
  }

  // Dossier tab
  const dos = drawerDossier?.dossier || drawerDetail.state?.dossier || {};
  const form = el('form', 'stack-list');
  const fArch = el('label', 'field');
  fArch.appendChild(el('span', '', '瓶颈家族'));
  const archInp = el('input', 'inp mono');
  archInp.value = drawerDossier?.archetype || drawerDetail.state?.archetype || 'MEMORY_BOUND';
  archInp.disabled = !state.isCaptain;
  fArch.appendChild(archInp);

  const fCon = el('label', 'field');
  fCon.appendChild(el('span', '', '硬约束'));
  const conTa = el('textarea', 'inp');
  conTa.rows = 3;
  conTa.value = Array.isArray(dos.hard_constraints)
    ? dos.hard_constraints.join('\n')
    : String(dos.hard_constraints || '');
  conTa.disabled = !state.isCaptain;
  fCon.appendChild(conTa);

  const fDead = el('label', 'field');
  fDead.appendChild(el('span', '', '踩坑墓地（每行一条）'));
  const deadTa = el('textarea', 'inp mono');
  deadTa.rows = 4;
  deadTa.value = Array.isArray(dos.dead_ends)
    ? dos.dead_ends.map((d) => (typeof d === 'string' ? d : d?.summary || JSON.stringify(d))).join('\n')
    : '';
  deadTa.disabled = !state.isCaptain;
  fDead.appendChild(deadTa);

  form.appendChild(fArch);
  form.appendChild(fCon);
  form.appendChild(fDead);

  if (state.isCaptain) {
    const saveBtn = el('button', 'btn-primary', '保存单题档案');
    saveBtn.type = 'submit';
    const end = el('div', 'form-end');
    end.appendChild(saveBtn);
    form.appendChild(end);
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      try {
        await apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(drawerOpSlug)}/dossier`, {
          method: 'PATCH',
          body: JSON.stringify({
            archetype: archInp.value.trim(),
            hard_constraints: conTa.value.trim(),
            dead_ends: deadTa.value.split('\n').map((s) => s.trim()).filter(Boolean),
          }),
        });
        showToast('单题战术档案已保存');
      } catch (err) {
        showToast(err.message);
      }
    });
  }
  body.appendChild(form);
}

export async function openOpDrawer(opSlug) {
  const epoch = state.workspaceEpoch;
  const request = ++drawerRequest;
  drawerOpSlug = opSlug;
  drawerTab = 'buckets';
  drawerDetail = null;
  byId('dr-captain-bar').hidden = true;
  byId('btn-dr-download').hidden = true;
  drawerResearch = { scopesResp: null, researchResp: null, errorMessage: null };
  byId('dr-title').textContent = opSlug;
  byId('op-drawer').hidden = false;
  renderDrawerBody();

  const stale = () => epoch !== state.workspaceEpoch || drawerRequest !== request || byId('op-drawer').hidden;
  const [detail, dossier, probes, scopesResp] = await Promise.all([
    apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(opSlug)}`),
    apiGetOptional(`/api/v1/workflow/ops/${encodeURIComponent(opSlug)}/dossier`),
    apiGetOptional(`/api/v1/probes?op_slug=${encodeURIComponent(opSlug)}`),
    apiGetOptional(`/api/v1/probes/research/scopes?op_slug=${encodeURIComponent(opSlug)}`),
  ]).catch((err) => {
    if (!stale()) {
      byId('op-drawer').hidden = true;
      showToast(err.message);
    }
    return [];
  });
  if (stale() || !detail) return;
  drawerDetail = detail;
  drawerDossier = dossier;
  drawerProbes = Array.isArray(probes?.records) ? probes.records : Array.isArray(probes?.items) ? probes.items : null;
  drawerResearch.scopesResp = scopesResp;
  if (scopesResp === null) {
    drawerResearch.errorMessage = '未能加载研究范围，请重新打开算子重试';
  } else {
    const firstScope = Array.isArray(scopesResp?.scopes) ? scopesResp.scopes[0]?.scope : null;
    if (firstScope) {
      try {
        const rResp = await queryResearchView({
          scope: firstScope,
          view: 'operator_overview',
          role: 'planning',
          level: 2,
          limit: 50,
        });
        if (stale()) return;
        drawerResearch.researchResp = rResp;
      } catch (err) {
        if (stale()) return;
        drawerResearch.errorMessage = err.message;
      }
    }
  }

  const snaps = Array.isArray(detail.snapshots) ? detail.snapshots : [];
  const golden = snaps.find((s) => s.is_golden) || snaps[0] || null;
  const dlPath =
    typeof golden?.download_path === 'string' &&
    golden.download_path.startsWith('/') &&
    !golden.download_path.startsWith('//')
      ? golden.download_path
      : '';
  const dlBtn = byId('btn-dr-download');
  dlBtn.hidden = !dlPath;
  dlBtn.onclick = () => {
    if (dlPath) window.open(dlPath, '_blank', 'noopener');
  };

  byId('dr-captain-bar').hidden = !state.isCaptain;
  const cfg = detail.config || {};
  byId('btn-dr-toggle-promote').textContent = cfg.auto_promote_main ? '自动晋升：开' : '自动晋升：关';
  byId('btn-dr-unlock').hidden = !cfg.rollback_locked;

  renderDrawerBody();
}

function syncResult(data) {
  const count = data?.synced_ops?.length ?? 0;
  const warnings = data?.errors?.length ?? 0;
  if (warnings) return `已同步 ${count} 道题，${warnings} 项告警：${data.errors[0]}`;
  return count ? `已同步 ${count} 道题的榜单` : '本次未同步任何算子，请检查榜单配置';
}

function initRankModal(onNavigate) {
  const modal = byId('modal-ranks');
  const close = byId('btn-close-ranks');
  function dismiss() {
    modal.hidden = true;
  }
  for (const button of document.querySelectorAll('[data-ranks]')) {
    button.addEventListener('click', () => {
      if (!state.overview) return;
      modal.hidden = false;
      modal.querySelector('.modal-body').scrollTop = 0;
    });
  }
  close.addEventListener('click', dismiss);
  modal.addEventListener('click', (event) => {
    if (event.target === modal) dismiss();
  });
  byId('btn-bind-team').addEventListener('click', () => {
    dismiss();
    onNavigate('settings', { settingsTab: 'policy' });
  });
  const ranges = document.querySelectorAll('#rank-range button');
  for (const btn of ranges) {
    btn.addEventListener('click', () => {
      state.rankDays = Number(btn.dataset.days);
      for (const option of ranges) {
        option.setAttribute('aria-pressed', option === btn);
        option.classList.toggle('active', option === btn);
      }
      renderRankChart();
    });
  }
}

function initOpsControls() {
  const search = byId('btn-op-search');
  const input = byId('op-query');
  const box = byId('home-search');
  function toggleSearch(show) {
    box.hidden = !show;
    search.setAttribute('aria-expanded', show);
    if (show) input.focus();
    else {
      input.value = '';
      renderOpsTable();
      search.focus();
    }
  }
  search.addEventListener('click', () => toggleSearch(box.hidden));
  byId('btn-close-search').addEventListener('click', () => toggleSearch(false));
  input.addEventListener('input', renderOpsTable);
  input.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && !event.isComposing) {
      event.preventDefault();
      toggleSearch(false);
    }
  });
  byId('btn-reset-ops').addEventListener('click', () => {
    sortColumn = '';
    state.opFilter = 'all';
    toggleSearch(false);
  });
  for (const btn of document.querySelectorAll('#op-filter-seg button')) {
    btn.addEventListener('click', () => {
      state.opFilter = btn.dataset.filter;
      renderOpsTable();
    });
  }
  for (const btn of document.querySelectorAll('#view-home [data-sort]')) {
    btn.addEventListener('click', () => {
      const column = btn.dataset.sort;
      const initial = ['rank', 'name'].includes(column) ? 1 : -1;
      if (column !== sortColumn) {
        sortColumn = column;
        direction = initial;
      } else if (direction === initial) direction *= -1;
      else sortColumn = '';
      renderOpsTable();
    });
  }
}

export function initHome({ onNavigate, onJumpAi }) {
  savedHomeNav = onNavigate;
  savedHomeJumpAi = onJumpAi;
  initRankModal(onNavigate);
  initOpsControls();
  byId('btn-home-events').addEventListener('click', () => {
    eventsExpanded = !eventsExpanded;
    renderActivityFeed();
  });
  byId('btn-home-go-ai').addEventListener('click', () => onNavigate('ai', { board: true, opSlug: '' }));
  for (const id of ['btn-home-go-compute', 'btn-home-go-runs', 'btn-home-resources']) {
    const computeTab = id === 'btn-home-go-runs' ? 'runs' : 'resources';
    byId(id).addEventListener('click', () => onNavigate('compute', { computeTab }));
  }
  byId('btn-home-skill-ver').addEventListener('click', () => onNavigate('kb', { stage: 'active' }));
  byId('btn-home-kb-pending').addEventListener('click', () => {
    onNavigate('kb', byId('nav-kb-count').hidden ? {} : { stage: 'pending' });
  });
  byId('btn-home-reload').addEventListener('click', () => loadHomeView().catch((err) => showToast(err.message)));
  const sync = byId('btn-home-sync-board');
  sync.addEventListener('click', async () => {
    const epoch = state.workspaceEpoch;
    sync.disabled = true;
    sync.querySelector('span').textContent = '同步中…';
    try {
      const result = await apiFetch('/api/v1/workflow/sync-board', { method: 'POST', body: JSON.stringify({}) });
      if (epoch !== state.workspaceEpoch) return;
      showToast(syncResult(result));
      await loadHomeView();
    } catch (err) {
      if (epoch === state.workspaceEpoch) showToast(err.message);
    } finally {
      sync.disabled = false;
      sync.querySelector('span').textContent = '同步榜单';
    }
  });

  // Drawer controls
  byId('btn-close-drawer').addEventListener('click', () => (byId('op-drawer').hidden = true));
  byId('op-drawer').addEventListener('click', (e) => {
    if (e.target === byId('op-drawer')) byId('op-drawer').hidden = true;
  });
  document.querySelectorAll('#dr-seg button').forEach((b) => {
    b.addEventListener('click', () => {
      drawerTab = b.dataset.dr;
      renderDrawerBody();
    });
  });
  byId('btn-dr-sync-board')?.addEventListener('click', async () => {
    const btn = byId('btn-dr-sync-board');
    if (!drawerOpSlug || !btn) return;
    btn.disabled = true;
    try {
      const slug = drawerOpSlug;
      const result = await apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(slug)}/sync-board`, {
        method: 'POST',
        body: JSON.stringify({}),
      });
      showToast(syncResult(result));
      await Promise.all([
        drawerOpSlug === slug && !byId('op-drawer').hidden ? openOpDrawer(slug) : null,
        loadHomeView(),
      ]);
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
    }
  });
  byId('btn-dr-ask-ai').addEventListener('click', () => {
    byId('op-drawer').hidden = true;
    onJumpAi(drawerOpSlug);
  });
  byId('btn-dr-toggle-promote').addEventListener('click', async () => {
    if (!drawerDetail) return;
    const nextVal = !drawerDetail.config?.auto_promote_main;
    try {
      await apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(drawerOpSlug)}/config`, {
        method: 'PATCH',
        body: JSON.stringify({ auto_promote_main: nextVal }),
      });
      showToast(nextVal ? '已开启主号自动晋升' : '已关闭主号自动晋升');
      await openOpDrawer(drawerOpSlug);
    } catch (err) {
      showToast(err.message);
    }
  });
  byId('btn-dr-unlock').addEventListener('click', async () => {
    try {
      await apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(drawerOpSlug)}/unlock-rollback`, {
        method: 'POST',
      });
      showToast('已解除回滚保护锁');
      await openOpDrawer(drawerOpSlug);
    } catch (err) {
      showToast(err.message);
    }
  });
}
