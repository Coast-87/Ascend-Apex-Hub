/* Landing page. Team figures always come from the same snapshot as the overview. */
import {
  apiFetch,
  byId,
  el,
  fmtNum,
  fmtRelativeAge,
  resetWorkspaceState,
  showToast,
  state,
  svgEl,
  taskStatusMeta,
} from './api.js?v=13';
import { openTeamEvent, samples, trend } from './home.js?v=13';

let navigate;
let dashboard;
let done = false;
let requestId = 0;
let detailId = 0;

function icon(name) {
  const svg = svgEl('svg', { class: 'aw-ic', 'aria-hidden': 'true' });
  svg.append(svgEl('use', { href: '/manage/assets/apex-symbols.svg?v=2#' + name }));
  return svg;
}

function button(label, run, css = '') {
  const node = el('button', css, label);
  node.type = 'button';
  node.addEventListener('click', run);
  return node;
}

export function resources(kpi, chips) {
  const hasQuota =
    kpi.main_submitters > 0 &&
    Number.isFinite(kpi.main_daily_limit) &&
    Number.isFinite(kpi.main_daily_used);
  return {
    hardware: chips?.total > 0 ? '910B' : 'NPU',
    online: chips?.total > 0 ? chips.online : kpi.active_npus,
    total: chips?.total > 0 ? chips.total : kpi.total_npus,
    remaining: hasQuota ? Math.max(0, kpi.main_daily_limit - kpi.main_daily_used) : null,
    limit: hasQuota ? kpi.main_daily_limit : null,
  };
}

function setValue(root, text, missing) {
  const number = el('strong', missing ? 'missing' : '', missing || text);
  const row = root.querySelector('.aw-value');
  row.replaceChildren(number);
  return row;
}

function renderTrend(root, points, ranking) {
  root.querySelector('.aw-line')?.remove();
  const line = trend(points, root.id + '-gradient', ranking, true);
  if (line) root.append(line);
}

function renderMetrics() {
  const kpi = state.overview?.kpi || {};
  const rank = byId('aw-rank');
  rank.disabled = !state.overview;
  const history = samples(kpi.rank_history, 'rank', 7);
  const value = setValue(
    rank,
    kpi.team_rank,
    !kpi.team_rank && (state.overview ? (kpi.board_team_name ? '待同步' : '未绑定') : '—'),
  );
  rank.querySelector('.aw-caption span').textContent = kpi.estimated_rank
    ? '战队排名（估算）'
    : '战队排名';
  if (kpi.team_rank) {
    value.firstChild.prepend(el('small', '', '#'));
    if (!kpi.estimated_rank && history.length > 1 && history.at(-1).value === kpi.team_rank) {
      const delta = history[0].value - kpi.team_rank;
      if (delta) {
        const change = el('em', delta < 0 ? 'down' : '');
        change.append(icon('arrow-up'), String(Math.abs(delta)));
        change.title =
          '较' +
          new Date(history[0].time).toLocaleDateString('zh-CN') +
          (delta > 0 ? '上升' : '下降') +
          Math.abs(delta) +
          ' 名';
        change.setAttribute('aria-label', change.title);
        value.append(change);
      }
    }
  }
  renderTrend(rank, history, true);
  const score = byId('aw-score');
  setValue(score, fmtNum(kpi.team_total_score, 2));
  renderTrend(score, samples(kpi.team_score_history, 'score', 7), false);

  const { hardware, online, total, remaining, limit } = resources(kpi, dashboard?.npu_910b);
  const npu = byId('aw-npu');
  npu.querySelector('.aw-caption span').textContent = hardware + ' 在线';
  const cards = setValue(npu, online ?? '—', total === 0 && '未接入');
  if (total > 0) cards.append(el('span', '', '/ ' + total));
  const bars = npu.querySelector('.aw-blocks');
  bars.replaceChildren();
  const segments = Math.min(12, total || 0);
  for (let i = 0; i < segments; i++) {
    bars.append(el('i', i < Math.round((segments * online) / total) ? '' : 'offline'));
  }
  const quota = byId('aw-quota');
  const submits = setValue(quota, remaining ?? '—', kpi.main_submitters === 0 && '未接入');
  if (limit !== null) submits.append(el('span', '', '/ ' + limit));
  const ring = quota.querySelector('.aw-ring');
  ring.toggleAttribute('hidden', !(limit > 0));
  const arc = ring.lastElementChild;
  const ratio = limit > 0 ? Math.min(1, remaining / limit) : 0;
  arc.setAttribute('stroke-dasharray', `${100 * ratio} 100`);
  arc.setAttribute('stroke-linecap', ratio > 0 ? 'round' : 'butt');

  for (const meter of [rank, score, npu, quota]) {
    const length = meter.querySelector('.aw-value').textContent.replaceAll(' ', '').length;
    meter.classList.toggle('aw-wide-value', length > (meter === score ? 7 : 6));
  }
}

function renderActivity() {
  const list = state.overview?.recent_events;
  const box = byId('aw-feed');
  box.replaceChildren();
  if (!list?.length) {
    box.append(el('div', 'aw-empty', list ? '暂无近期动态' : '暂时无法获取战队动态'));
    return;
  }
  for (const event of list.slice(0, 4)) {
    const row = button('', () => openTeamEvent(event), 'aw-event');
    row.title = event.summary || event.kind;
    row.dataset.level = event.severity;
    const time = el('time', '', fmtRelativeAge(event.created_at));
    time.dateTime = event.created_at;
    time.title = new Date(event.created_at).toLocaleString('zh-CN');
    row.append(el('i'), el('b', '', row.title), time);
    box.append(row);
  }
}

function showBrief(title) {
  detailId++;
  const modal = byId('modal-brief');
  const body = byId('aw-brief-content');
  byId('aw-brief-title').textContent = title;
  body.replaceChildren();
  modal.hidden = false;
  body.scrollTop = 0;
  return body;
}

function closeBrief() {
  detailId++;
  byId('modal-brief').hidden = true;
}

async function openTask(task) {
  closeBrief();
  const epoch = state.workspaceEpoch;
  if (task.status !== 'verified') {
    await navigate('ai', { opSlug: task.op_slug, board: true });
    if (state.activeView !== 'ai' || epoch !== state.workspaceEpoch) return;
    const row = Array.from(byId('rail-orders-list').querySelectorAll('article')).find(
      (node) => node.dataset.id === task.id,
    );
    if (!row) {
      showToast('工单已更新或不在当前列表中，请查看最新看板');
      return;
    }
    row.tabIndex = -1;
    const details = row.querySelector('details');
    if (details) details.open = true;
    row.focus({ preventScroll: true });
    row.scrollIntoView({ block: 'center' });
    return;
  }
  const body = showBrief('已验收工单');
  const id = detailId;
  body.append(el('p', '', '正在读取工单…'));
  try {
    const result = await apiFetch(`/api/v1/command-center/tasks/${encodeURIComponent(task.id)}`);
    if (id !== detailId || epoch !== state.workspaceEpoch) return;
    body.replaceChildren(
      el('strong', '', result.title),
      el(
        'p',
        '',
        [
          result.op_slug,
          taskStatusMeta(result.status).label,
          fmtRelativeAge(result.updated_at),
        ].join(' · '),
      ),
    );
    for (const text of [result.goal, result.result?.summary, result.verification?.summary]) {
      if (text) body.append(el('p', '', text));
    }
    body.append(
      button('查看相关工单', () => navigate('ai', { opSlug: task.op_slug, board: true })),
    );
  } catch (error) {
    if (id === detailId && epoch === state.workspaceEpoch)
      body.replaceChildren(el('p', '', error.message));
  }
}

function renderTasks() {
  const box = byId('aw-tasks');
  const lane = done ? dashboard?.completed : dashboard?.pending;
  const count = byId('aw-count');
  count.hidden = !lane;
  count.textContent = lane?.total ?? '';
  byId('aw-task-title').textContent = !done && dashboard?.can_review ? '我的待办' : '战队工单';
  for (const option of byId('aw-tabs').children) {
    option.setAttribute('aria-pressed', String(done === (option.dataset.done === '1')));
  }
  box.replaceChildren();
  if (!lane?.items.length) {
    const text = !lane ? '暂时无法读取工单' : done ? '暂无已验收工单' : '暂无待审批或待验收的工单';
    const empty = el('div', 'aw-empty', text);
    empty.append(button('查看工单看板', openBoard));
    box.append(empty);
    return;
  }
  for (const task of lane.items) {
    const review = task.status === 'proposed';
    const row = button('', () => openTask(task), 'aw-task');
    row.title = task.title;
    row.dataset.status = task.status;
    const mark = el('span', 'aw-stamp');
    mark.append(icon(done ? 'circle-check' : review ? 'clipboard-list' : 'shield-check'));
    const words = el('span', 'aw-text');
    const info = [
      task.created_by || task.op_slug,
      taskStatusMeta(task.status).label,
      fmtRelativeAge(task.completed_at || task.updated_at),
    ]
      .filter(Boolean)
      .join(' · ');
    words.append(el('b', '', task.title), el('small', '', info));
    const action = done || !dashboard.can_review ? '查看' : review ? '去审批' : '去验收';
    row.append(mark, words, el('span', 'aw-do', action));
    box.append(row);
  }
  if (lane.total > lane.items.length) {
    if (done) box.append(el('p', 'aw-recent', '仅显示最近三条验收记录'));
    else box.append(button('打开工单看板', openBoard, 'aw-more'));
  }
}

function openBoard() {
  navigate('ai', { board: true, opSlug: '' });
}

function dailyBrief() {
  const body = showBrief('今日简报');
  const kpi = state.overview?.kpi;
  const lines = [];
  if (kpi) {
    if (kpi.team_rank)
      lines.push(`战队${kpi.estimated_rank ? '估算' : ''}排名第 ${kpi.team_rank} 名`);
    if (kpi.team_total_score != null) lines.push(`总分 ${fmtNum(kpi.team_total_score, 2)}`);
    if (kpi.gap_to_top10 > 0)
      lines.push(
        `距前十${kpi.estimated_gap_to_top10 ? '约' : ''} ${fmtNum(kpi.gap_to_top10, 2)} 分`,
      );
    body.append(el('p', '', lines.length ? lines.join('，') + '。' : '同步榜单后可查看战队成绩。'));
    const { hardware, total, online, remaining } = resources(kpi, dashboard?.npu_910b);
    const devices = total ? `${hardware} 在线 ${online} / ${total} 台` : '尚未接入算力节点';
    const quota = remaining !== null ? `今日主号还可提测 ${remaining} 次` : '暂无主号提测配额信息';
    body.append(el('p', '', devices + '，' + quota + '。'));
  } else body.append(el('p', '', '暂时无法获取战队概况。'));
  if (dashboard) {
    body.append(el('strong', '', `待审批或验收的工单共 ${dashboard.pending.total} 份`));
    for (const task of dashboard.pending.items) {
      body.append(button(task.title, () => openTask(task)));
    }
  }
  body.append(
    button('查看战队总览', () => navigate('home')),
    button('查看工单看板', openBoard),
  );
}

export function initWelcome(onNavigate) {
  navigate = onNavigate;
  const compute = () => navigate('compute', { computeTab: 'resources' });
  byId('aw-score').addEventListener('click', () => navigate('home'));
  byId('aw-npu').addEventListener('click', compute);
  byId('aw-quota').addEventListener('click', compute);
  byId('aw-all').addEventListener('click', () => byId('btn-events').click());
  byId('aw-brief').addEventListener('click', dailyBrief);
  byId('btn-close-brief').addEventListener('click', closeBrief);
  byId('modal-brief').addEventListener('click', (e) => {
    if (e.target === e.currentTarget) closeBrief();
  });
  for (const tab of byId('aw-tabs').children) {
    tab.addEventListener('click', () => {
      done = tab.dataset.done === '1';
      renderTasks();
    });
  }
}

export function resetWelcome() {
  requestId++;
  closeBrief();
  dashboard = null;
  done = false;
  renderMetrics();
  renderTasks();
  renderActivity();
}

export async function loadWelcome(ensureOverview) {
  const id = ++requestId;
  const hadAccess = Boolean(dashboard && state.overview);
  const current = () => id === requestId && state.activeView === 'welcome';
  const brief = byId('aw-brief');
  brief.disabled = true;
  if (!dashboard) byId('aw-tasks').replaceChildren(el('div', 'aw-empty', '正在加载工单…'));
  if (!state.overview) byId('aw-feed').replaceChildren(el('div', 'aw-empty', '正在加载动态…'));
  const tasks = apiFetch('/api/v1/dashboard')
    .catch((error) => {
      if (error.status === 403 || error.message === 'UNAUTHENTICATED') throw error;
      return null;
    })
    .then((data) => {
      if (!current()) return;
      dashboard = data;
      renderTasks();
      renderMetrics();
    });
  const overview = ensureOverview().then(() => {
    if (!current()) return;
    renderMetrics();
    renderActivity();
  });
  try {
    await Promise.all([tasks, overview]);
  } catch (error) {
    if (!current()) return;
    if (error.status === 403) {
      // Revoke both snapshots and invalidate the other in-flight response.
      resetWorkspaceState();
      resetWelcome();
      byId('modal-ranks').hidden = true;
      byId('op-drawer').hidden = true;
      brief.disabled = true;
      if (hadAccess && error.data?.code !== 'SESSION_CHANGED') window.location.reload();
    }
    throw error;
  } finally {
    if (current()) {
      brief.disabled = false;
      if (!state.overview) renderActivity();
    }
  }
}
