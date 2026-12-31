import { byId, el, fmtNum, fmtRelativeAge, state, svgEl, button } from './api.js?v=32';
import { contextLabel } from './batches.js?v=32';
import { openOpDrawer, samples, trend } from './home.js?v=32';
import { requiresReview, reviewLabel, lockText } from './ledger.js?v=32';

let navigate;
let done = false;

function icon(name) {
  const svg = svgEl('svg', { class: 'aw-ic', 'aria-hidden': 'true' });
  svg.append(svgEl('use', { href: '/manage/assets/apex-symbols.svg?v=2#' + name }));
  return svg;
}

export function resources({ nodes, quota }) {
  return {
    online: nodes.filter((n) => n.online).length,
    total: nodes.length,
    remaining: quota.main.remaining,
    limit: quota.main.limit,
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

  const { online, total, remaining, limit } = resources(state.overview);
  const npu = byId('aw-npu');
  const cards = setValue(npu, online ?? '—', total === 0 && '未接入');
  if (total > 0) cards.append(el('span', '', '/ ' + total));
  const bars = npu.querySelector('.aw-blocks');
  bars.replaceChildren();
  const segments = Math.min(12, total || 0);
  for (let i = 0; i < segments; i++) {
    bars.append(el('i', i < Math.round((segments * online) / total) ? '' : 'offline'));
  }
  const quota = byId('aw-quota');
  const submits = setValue(quota, remaining ?? '—');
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
const headlines = {
  golden_promoted: '黄金版推进',
  golden_recalibrated: '黄金版校准',
  golden_restored: '黄金版回滚',
  isolation_blocked: '查重拦截',
  handoff: '写锁交接',
  knowledge_published: '新知识发布',
};

function brief(title) {
  byId('aw-brief-title').textContent = title;
  const body = byId('aw-brief-content');
  body.replaceChildren();
  byId('modal-brief').hidden = false;
  return body;
}

function viewEvent(event) {
  const body = brief(headlines[event.action]);
  body.append(
    el('strong', '', [event.op_slug, contextLabel(event), event.actor].filter(Boolean).join(' · ')),
    el('p', 'lines', event.detail),
    el('time', 'c-muted', new Date(event.at).toLocaleString('zh-CN')),
  );
  body.append(
    button(event.action === 'knowledge_published' ? '查看知识' : '查看算子', () => {
      byId('btn-close-brief').click();
      if (event.action === 'knowledge_published') return navigate('kb');
      if (event.op_slug)
        return openOpDrawer(event.op_slug, 'version', event.problem_version_id ?? undefined);
      return navigate('home');
    }),
  );
}

function renderFeed(box, limit) {
  const events = state.overview.events.filter((e) => Object.hasOwn(headlines, e.action)).slice(0, limit);
  box.replaceChildren();
  if (!events.length) box.append(el('div', 'aw-empty', '暂无近期动态'));
  for (const event of events) {
    const row = button('', () => viewEvent(event), 'aw-event');
    row.dataset.level = event.action === 'isolation_blocked' ? 'warn' : 'success';
    row.title = [event.op_slug, contextLabel(event), event.actor, headlines[event.action]]
      .filter(Boolean)
      .join(' · ');
    row.append(el('i'), el('b', '', row.title), el('time', '', fmtRelativeAge(event.at)));
    box.append(row);
  }
}

export function openFeed() {
  if (state.overview) renderFeed(brief('战队动态'), state.overview.events.length);
}

function renderWork() {
  const box = byId('aw-tasks');
  const archived = state.batch.read_only;
  byId('aw-task-title').textContent = archived ? '交接与验收记录' : '写锁与待处理';
  byId('aw-tabs').hidden = archived;
  box.replaceChildren();
  function add(title, info, symbol, run) {
    const item = button('', run, 'aw-task');
    const mark = el('span', 'aw-stamp');
    mark.append(icon(symbol));
    const words = el('span', 'aw-text');
    words.append(el('b', '', title), el('small', '', info));
    item.title = info;
    item.append(mark, words, el('span', 'aw-do', '查看'));
    box.append(item);
  }
  if (archived || done) {
    for (const e of state.overview.events.filter((e) =>
      ['handoff', 'golden_promoted', 'golden_recalibrated'].includes(e.action),
    )) {
      add(
        e.op_slug + '　' + headlines[e.action],
        [e.actor, contextLabel(e), e.detail, fmtRelativeAge(e.at)].filter(Boolean).join(' · '),
        'circle-check',
        () => viewEvent(e),
      );
    }
  } else {
    for (const c of state.overview.cookies.filter((c) => c.warning)) {
      add(
        (c.track === 'main' ? '主号' : '探针号') + ' Cookie 需更新',
        c.expires_at ? new Date(c.expires_at).toLocaleString('zh-CN') + ' 到期' : '有效期未同步',
        'clock-3',
        () => navigate('compute'),
      );
    }
    for (const op of state.ops) {
      const info = [];
      if (op.lock) info.push(lockText(op.lock));
      if (op.pending) info.push('等待回执');
      else if (requiresReview(op)) info.push(reviewLabel(op));
      if (info.length)
        add(op.op_slug, info.join(' · '), op.lock ? 'lock-keyhole' : 'shield-check', () =>
          openOpDrawer(op.op_slug),
        );
    }
  }
  byId('aw-count').hidden = false;
  byId('aw-count').textContent = box.children.length;
  if (!box.children.length) {
    const empty = el(
      'div',
      'aw-empty',
      archived || done ? '暂无交接和新黄金版' : '当前没有写锁或待处理项',
    );
    empty.append(button('查看战队总览', () => navigate('home'), ''));
    box.append(empty);
  }
  for (const option of byId('aw-tabs').children)
    option.setAttribute('aria-pressed', String(done === (option.dataset.done === '1')));
}

function dailyBrief() {
  if (!state.overview) return;
  const body = brief('赛况速览');
  const { score_delta_24h: score, rank_delta_24h: rank, quota } = state.overview;
  const delta = (v, digits) =>
    v == null
      ? '暂无可比数据'
      : (v > 0 ? '上升 ' : v < 0 ? '下降 ' : '持平') + (v ? fmtNum(Math.abs(v), digits) : '');
  body.append(
    el('p', '', `过去 24 小时，排名${delta(rank, 0)}，总分${delta(score, 2)}。`),
    el(
      'p',
      '',
      `今日主号剩余 ${quota.main.remaining} 次，探针号剩余 ${quota.probe.remaining} 次，恢复预留 ${quota.recovery_reserve} 次。`,
    ),
  );
  const pending = state.ops.filter(requiresReview);
  const label = state.batch.read_only ? '归档时待处理' : '待处理';
  body.append(el('strong', '', `${label} ${pending.length} 题`));
  for (const op of pending)
    body.append(
      button(op.op_slug, () => {
        byId('btn-close-brief').click();
        return openOpDrawer(op.op_slug);
      }),
    );
}

export function initWelcome(onNavigate) {
  navigate = onNavigate;
  byId('aw-score').onclick = () => navigate('home');
  byId('aw-npu').onclick = byId('aw-quota').onclick = () => navigate('compute');
  byId('aw-all').onclick = openFeed;
  byId('aw-brief').onclick = dailyBrief;
  byId('btn-close-brief').onclick = () => (byId('modal-brief').hidden = true);
  for (const tab of byId('aw-tabs').children)
    tab.onclick = () => {
      done = tab.dataset.done === '1';
      if (state.overview) renderWork();
    };
}

export function renderWelcome() {
  renderMetrics();
  renderWork();
  renderFeed(byId('aw-feed'), 4);
}
