import {
  apiFetch,
  byId,
  el,
  fmtNum,
  row,
  fmtRelativeAge,
  state,
  svgEl,
  tagEl,
  button,
  table,
  showToast,
  field,
  edit,
  tabs,
  send,
  canWrite,
} from './api.js?v=32';
import {
  auditPane,
  submissionsPane,
  prepareSubmission,
  evidenceButton,
  requiresReview,
  reviewLabel,
  resultLabel,
  lockText,
} from './ledger.js?v=32';
import { currentVersion, contextLabel, versionChoices } from './batches.js?v=32';
import { probePane } from './kb.js?v=32';

const dayMs = 86_400_000;
const symbols = '/manage/assets/apex-symbols.svg?v=2#';
function icon(name) {
  const svg = svgEl('svg', { class: 'ic', 'aria-hidden': 'true' });
  svg.append(svgEl('use', { href: symbols + name }));
  return svg;
}

function dateLabel(time) {
  const d = new Date(time);
  const clock = d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false });
  return d.toDateString() === new Date().toDateString()
    ? clock
    : `${d.getMonth() + 1}/${d.getDate()} ${clock}`;
}

// Both graphs use observed timestamps. Never fill missing days or synthesize a baseline.
export function samples(history, key, days) {
  const now = Date.now();
  const cutoff = now - days * dayMs;
  return (Array.isArray(history) ? history : [])
    .map((p) => ({ time: Date.parse(p?.at), value: p?.[key] }))
    .filter(
      (p) =>
        p.time >= cutoff && p.time <= now && Number.isFinite(p.value) && (key !== 'rank' || p.value > 0),
    )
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
  const label = (p) =>
    `${dateLabel(p.time)} ${ranking ? '第 ' + p.value + ' 名' : fmtNum(p.value, 2) + ' 分'}`;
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
      svg.append(
        svgEl('line', {
          x1: pad,
          x2: w - pad,
          y1: y,
          y2: y,
          stroke: 'var(--edge)',
          'stroke-dasharray': '4 4',
        }),
      );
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
      d,
      fill: 'none',
      stroke: 'var(--blue)',
      'stroke-width': ranking ? 2.5 : 1.7,
      'stroke-linecap': 'round',
      'stroke-linejoin': 'round',
    }),
  );
  if (detailed) {
    // At up to one observation per hour, 30 days would otherwise be a solid band of dots.
    plot.forEach(({ x, y }, i) => {
      const end = i === plot.length - 1;
      if (plot.length > 30 && i && !end) return;
      const dot = svgEl('circle', {
        cx: x,
        cy: y,
        r: end ? 5 : 3,
        fill: end ? 'var(--blue)' : 'var(--paper)',
        stroke: 'var(--blue)',
        'stroke-width': 2,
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
    const hint = state.batch.read_only ? '' : '，请同步榜单';
    wrap.replaceChildren(el('div', 'empty', '该时段的排名记录不足两次' + hint));
    return;
  }
  const labels = el('div', 'rank-labels');
  for (const { time, value } of [points[0], points.at(-1)]) {
    labels.append(el('span', '', `${dateLabel(time)}　#${value}`));
  }
  wrap.replaceChildren(chart, labels);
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
      delta.setAttribute(
        'aria-label',
        `较 ${start} ${diff ? (diff > 0 ? '上升' : '下降') + Math.abs(diff) + ' 名' : '持平'}`,
      );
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
  const pending = byId('kpi-pending');
  pending.previousElementSibling.textContent = state.batch.read_only ? '归档时待验收' : '待验收';
  pending.textContent = ops.filter(requiresReview).length;
  byId('home-rank-summary').textContent = [
    kpi.board_team_name || '未绑定队名',
    rank.textContent,
    byId('kpi-total').textContent + ' 分',
  ].join('　');
  renderRankChart();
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

export async function loadOverview(fresh = () => true) {
  const [board, ledger, quota] = await Promise.all([
    apiFetch('/api/v1/dashboard'),
    apiFetch('/api/v1/ledger/ops'),
    apiFetch('/api/v1/ledger/quota'),
  ]);
  if (!fresh()) return;
  // Archiving can change access without changing the phase or problem revision.
  // Discard open editors and let bootBatches select the new default on a fresh page.
  if (board.batch.read_only !== state.batch.read_only) {
    document.querySelector('.shell').inert = true;
    location.reload();
    return false;
  }
  const ops = new Map(board.ops.map((op) => [op.op_slug, op]));
  for (const op of ledger.items) ops.set(op.op_slug, { ...ops.get(op.op_slug), ...op });
  // A version change can leave only archived notes and no current ledger or board entry.
  for (const [op_slug, problem_version_id] of Object.entries(state.batch.problem_versions)) {
    if (!ops.has(op_slug)) ops.set(op_slug, { op_slug, problem_version_id });
  }
  state.ops = [...ops.values()].sort((a, b) => (b.roi ?? -1) - (a.roi ?? -1));
  state.overview = {
    ...board,
    quota,
    kpi: {
      board_team_name: board.team_name,
      team_rank: board.rank,
      team_total_score: board.score,
      gap_to_top10: board.gap_top10,
      rank_history: board.trend,
      team_score_history: board.trend,
    },
  };
  return true;
}

function versionText(version, round) {
  if (version && round && version.evaluation_round_id !== round)
    return 'r' + version.rev + '　阶段 ' + version.evaluation_round_id + ' 记录';
  return version
    ? 'r' +
        version.rev +
        '　' +
        (version.result === 'AC' ? fmtNum(version.score, 2) : resultLabel(version.result))
    : '—';
}

function renderBoard() {
  const text = byId('op-query').value.trim().toLowerCase();
  const ops = state.ops.filter((op) =>
    [op.op_slug, op.display_name].join(' ').toLowerCase().includes(text),
  );
  const rows = ops.map((op) => [
    row(
      button(
        op.display_name && !op.op_slug.toLowerCase().endsWith(op.display_name.toLowerCase())
          ? op.op_slug + '  ' + op.display_name
          : op.op_slug,
        () => openOpDrawer(op.op_slug),
        'btn-link op-name',
      ),
      tagEl('v' + currentVersion(op.op_slug)),
    ),
    fmtNum(op.roi, 2),
    fmtNum(op.leader_score, 2),
    versionText(op.golden, op.evaluation_round_id),
    versionText(op.latest, op.evaluation_round_id),
    op.lock ? lockText(op.lock) : '空闲',
    op.pending
      ? tagEl('待回执', 'c-blue')
      : requiresReview(op)
        ? tagEl(reviewLabel(op), 'c-orange')
        : '',
  ]);
  byId('ops-table').replaceChildren(
    table(
      ['算子', '加权缺口 ↓', '榜首', '黄金版', '末次提交', '写锁', '状态'],
      rows,
      text || state.batch.read_only ? '没有匹配的算子' : '队长可在「设置与审计」的赛事策略中添加算子。',
    ),
  );
}

export function renderHome() {
  const board = state.overview;
  renderRanking(board.kpi, state.ops);
  byId('home-sync-time').hidden = !board.board_synced_at;
  byId('home-sync-time').textContent = fmtRelativeAge(board.board_synced_at) + '同步';
  byId('announcement').textContent = board.announcement || '暂无公告';
  byId('home-onboard').hidden = state.batch.read_only;
  for (const id of ['btn-home-sync-board', 'btn-bind-team', 'edit-announcement'])
    byId(id).hidden = !state.isCaptain || state.batch.read_only;
  renderBoard();
}

let refreshPage;
export function initHome(navigate) {
  refreshPage = () => navigate(state.activeView);
  initRankModal(navigate);
  byId('btn-close-drawer').onclick = () => {
    byId('op-drawer').hidden = true;
    byId('dr-body').replaceChildren();
    ++drawerId;
  };
  byId('edit-announcement').onclick = () =>
    edit(
      '队长置顶公告',
      [
        field('公告内容，留空可撤下公告', 'text', state.overview.announcement, {
          type: 'textarea',
          required: false,
          maxLength: 1500,
        }),
      ],
      '保存公告',
      (data) => send('/api/v1/dashboard/announcement', 'PUT', data),
      () => navigate('home'),
    );
  byId('btn-home-sync-board').onclick = async (event) => {
    const b = event.currentTarget;
    b.disabled = true;
    try {
      await send('/api/v1/dashboard/sync', 'POST', {});
      if (state.activeView === 'home') await navigate('home');
    } catch (err) {
      showToast(err.message);
    } finally {
      b.disabled = false;
    }
  };
  byId('op-query').oninput = renderBoard;
}

function versionPane(pane, op, reload) {
  const slug = encodeURIComponent(op.op_slug);
  const parent = { expected_parent_rev: op.expected_parent_rev, golden_sha256: op.golden_sha256 };
  const lock = op.lock;
  const held =
    canWrite() && !op.historical_version && lock?.mine && Date.parse(lock.expires_at) > Date.now();
  const actions = el('div', 'row-actions');
  const lockBody = { lock_id: lock?.id };
  const version = versionChoices(op.op_slug);
  version.value = String(op.problem_version_id);
  version.onchange = () => openOpDrawer(op.op_slug, 'version', version.value);
  pane.append(
    row(
      el('strong', '', state.batch.name),
      version,
      tagEl(op.historical_version ? '历史题版，只读' : '阶段 ' + op.evaluation_round_id, 'c-blue'),
      state.batch.read_only && tagEl('历史批次，只读', 'c-orange'),
    ),
  );
  const title = el('strong', '', lock ? lockText(lock) : '当前无人持锁');
  actions.append(title, button('刷新', reload, 'btn-link'));
  if (canWrite() && !lock && !op.historical_version) {
    actions.append(
      button(
        '领取写锁',
        async () => {
          await send(`/api/v1/ledger/ops/${slug}/claim`, 'POST', parent);
          await reload();
        },
        'btn-primary',
      ),
    );
  }
  if (held) {
    actions.append(
      button('续期', async () => {
        pane.inert = true;
        try {
          await send(`/api/v1/ledger/ops/${slug}/heartbeat`, 'POST', lockBody);
          await reload();
        } finally {
          pane.inert = false;
        }
      }),
      button('释放并交接', () =>
        edit(
          '交接 ' + op.op_slug,
          [
            field('交接卡，最多 10 行', 'handoff', '', {
              type: 'textarea',
              maxLength: 2000,
              placeholder: '当前版本、下一步、风险点',
            }),
          ],
          '确认释放',
          (data) => {
            if (data.handoff.split(/\r?\n/).length > 10 || !data.handoff.trim())
              throw Error('请填写 1 至 10 行交接内容');
            return send(`/api/v1/ledger/ops/${slug}/release`, 'POST', { ...lockBody, ...data });
          },
          reload,
        ),
      ),
    );
  }
  if (!op.historical_version) pane.append(actions);
  if (held) pane.append(el('code', 'mono', '写锁 ID　' + lock.id));
  if (op.pending && !state.batch.read_only)
    pane.append(el('p', 'c-orange', '有一笔提测待回执，请先在本机同步结果。'));
  const versions = [
    ['末次提交', op.latest],
    ['黄金版', op.golden],
    ['上一黄金版', op.previous_golden],
  ];
  for (const [name, v] of versions) {
    const block = el('div', 'version');
    const line = el('div', 'row-actions');
    line.append(el('strong', '', name), el('span', 'num', versionText(v)));
    if (v) line.append(el('small', 'c-muted', contextLabel(v)), evidenceButton(v.id));
    block.append(line);
    if (v)
      block.append(
        el('code', 'mono', v.sha256),
        el('small', 'c-muted', [v.actor, v.submission_id, fmtRelativeAge(v.created_at)].join(' · ')),
      );
    pane.append(block);
  }
  const note = [el('h3', '', '单题备注'), el('div', 'lines', op.note || '暂无备注')];
  if (op.historical_version || state.batch.read_only) return pane.append(...note);
  if (op.needs_recalibration) {
    pane.append(
      el(
        'p',
        'c-orange',
        op.can_promote
          ? '原黄金版已在当前阶段复测通过。请核对同一份源码的回执，再校准本阶段基线。'
          : '评测阶段已变化，旧分数不可直接比较。请先复测或恢复原黄金版，取得当前阶段的通过回执与得分。',
      ),
    );
  } else if (
    op.latest?.result === 'AC' &&
    Number.isFinite(op.comparable_latest_score) &&
    Number.isFinite(op.comparable_golden_score) &&
    op.comparable_latest_score < op.comparable_golden_score
  ) {
    pane.append(el('p', 'c-orange', '末次得分低于黄金版，暂不可推进。'));
  }
  if (held && !op.pending) {
    const group = el('div', 'row-actions');
    group.append(button('主号提测', () => prepareSubmission(op, 'main', reload), 'btn-primary'));
    if (op.can_promote) {
      const promotion = op.needs_recalibration ? '校准黄金版' : '推进黄金版';
      group.append(
        button(promotion, () =>
          edit(
            promotion,
            [
              el(
                'p',
                '',
                op.needs_recalibration
                  ? '以本阶段的同源码复测结果 ' +
                      versionText(op.latest) +
                      ' 建立可比基线？上一黄金版将保留。'
                  : '确认验收 ' + versionText(op.latest) + ' 并替换当前黄金版？',
              ),
            ],
            op.needs_recalibration ? '确认校准' : '确认推进',
            () => send(`/api/v1/ledger/ops/${slug}/promote`, 'POST', { ...lockBody, ...parent }),
            reload,
          ),
        ),
      );
    }
    if (op.golden && requiresReview(op) && !(op.needs_recalibration && op.can_promote))
      group.append(button('回滚至黄金版', () => prepareSubmission(op, 'restore', reload)));
    pane.append(group);
  }
  pane.append(...note);
  if (canWrite())
    pane.append(
      button('编辑备注', () =>
        edit(
          '单题备注',
          [field('备注内容', 'text', op.note, { type: 'textarea', required: false, maxLength: 1500 })],
          '保存备注',
          (data) => send(`/api/v1/dashboard/ops/${slug}/note`, 'PUT', data),
          reload,
        ),
      ),
    );
}

let drawerId = 0;
export async function openOpDrawer(slug, active = 'version', problemVersion = currentVersion(slug)) {
  const id = ++drawerId;
  const body = byId('dr-body');
  byId('op-drawer').hidden = false;
  byId('dr-title').textContent = slug;
  body.replaceChildren(el('div', 'empty', '正在加载…'));
  try {
    const details = await apiFetch(
      `/api/v1/ledger/ops/${encodeURIComponent(slug)}?problem_version_id=${problemVersion}`,
    );
    if (id !== drawerId) return;
    const op = details.historical_version
      ? details
      : { ...state.ops.find((o) => o.op_slug === slug), ...details };
    const reload = async () => {
      if (id !== drawerId) return;
      body.replaceChildren(el('div', 'empty', '正在更新…'));
      await refreshPage();
      if (id !== drawerId) return;
      await openOpDrawer(slug);
    };
    body.replaceChildren(
      tabs(
        {
          version: '版本与写锁',
          submissions: '提测流水',
          probe: state.batch.mode === 'public' ? '逐点实测' : '探针事实',
          audit: '查重与溯源',
        },
        active,
        (key, pane) => {
          if (key === 'version') return versionPane(pane, op, reload);
          if (key === 'submissions') return submissionsPane(pane, slug, problemVersion);
          if (key === 'probe') return probePane(pane, slug, problemVersion);
          if (key === 'audit') return auditPane(pane, slug, problemVersion);
        },
      ),
    );
  } catch (error) {
    if (id === drawerId)
      body.replaceChildren(
        el('p', 'c-red', error.message),
        button('重试', () => openOpDrawer(slug)),
      );
  }
}
