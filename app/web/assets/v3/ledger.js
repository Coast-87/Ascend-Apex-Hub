import {
  apiFetch,
  byId,
  button,
  canWrite,
  choices,
  edit,
  downloadFile,
  el,
  field,
  fmtNum,
  opOptions,
  panel,
  query,
  row,
  showToast,
  state,
  table,
  tagEl,
} from './api.js?v=32';

import { contextLabel, currentVersion, roundChoices, versionChoices } from './batches.js?v=32';

const tracks = { main: '主号', probe: '探针号' };
const kinds = { first: '首提', retest: '复测', retry: '重试' };
const allKinds = { ...kinds, restore: '恢复' };
const auditActions = {
  isolation_blocked: '查重拦截',
  source_read: '读取源码',
  source_exported: '导出留证包',
  source_denied: '拒绝访问源码',
  source_granted: '授权源码',
  source_revoked: '收回授权',
  batch_created: '新建赛题批次',
  round_advanced: '开始新阶段',
  problem_version_created: '创建题目新版',
  golden_promoted: '推进黄金版',
  golden_recalibrated: '校准黄金版',
  golden_restored: '恢复黄金版',
  handoff: '写锁交接',
  knowledge_published: '发布知识',
  policy_updated: '更新策略',
  lock_claimed: '领取写锁',
  submission_reserved: '提测预留',
  receipt_recorded: '回执入账',
  score_recorded: '补录平台得分',
};

export function requiresReview({ latest, golden, needs_recalibration }) {
  if (needs_recalibration) return true;
  return Boolean(
    latest &&
    (!golden ||
      latest.result !== 'AC' ||
      !Number.isFinite(latest.score) ||
      latest.sha256 !== golden.sha256 ||
      latest.score < golden.score),
  );
}

export function resultLabel(result) {
  return result === 'UNSCORED' ? '已通过，待补分' : result || '待回执';
}

export function reviewLabel({ latest, golden, needs_recalibration, can_promote, evaluation_round_id }) {
  if (needs_recalibration) return can_promote ? '待校准黄金版' : '原黄金版待复测';
  if (latest.evaluation_round_id && latest.evaluation_round_id !== evaluation_round_id)
    return '需在当前阶段复测';
  if (latest.result === 'UNSCORED') return resultLabel(latest.result);
  if (latest.result !== 'AC') return '待处理 ' + resultLabel(latest.result);
  if (golden && latest.score < golden.score) return '已退化，待回滚';
  return '待验收';
}

export function lockText(lock) {
  const mins = Math.ceil((Date.parse(lock.expires_at) - Date.now()) / 60_000);
  return mins > 0 ? lock.holder + ' · 剩余 ' + mins + ' 分钟' : '写锁已到期';
}

function cookieText(item) {
  if (!item?.expires_at) return '有效期未同步';
  const minutes = Math.ceil((Date.parse(item.expires_at) - Date.now()) / 60000);
  return minutes <= 0 ? '已过期' : `剩余 ${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分钟`;
}

export function evidenceButton(id) {
  return button(
    '下载留证包',
    async () => {
      const value = (typeof id === 'function' ? id() : id)?.trim();
      if (!value) throw Error('请填写提交 ID');
      return downloadFile(
        `/api/v1/ledger/submissions/${encodeURIComponent(value)}/evidence`,
        'evidence-' + state.batch.batch_id + '-' + value + '.zip',
      );
    },
    'btn-link',
  );
}

export function submissionContext(op, batch) {
  if (batch.read_only) throw Error('历史批次只读，不能提测。');
  const context = {
    batch_id: batch.batch_id,
    evaluation_round_id: batch.evaluation_round_id,
    problem_version_id: currentVersion(op.op_slug, batch),
  };
  if (Object.entries(context).some(([k, v]) => op[k] !== v))
    throw Error('批次、评测阶段或题目版本已变化，请重新加载后核对');
  return context;
}

export function prepareSubmission(op, mode, reload, reservation = null) {
  const scope = submissionContext(op, state.batch);
  const restore = mode === 'restore';
  const track = mode === 'probe' ? 'probe' : 'main';
  if (track === 'main' && !op.lock?.mine) throw Error('请先在战队总览中领取本题写锁');
  if (restore && !op.golden) throw Error('当前没有可恢复的黄金版');
  if (restore && !op.can_read_source) throw Error('恢复需要本题的源码权限');
  const channel = state.overview.cookies.find((c) => c.track === track);
  if (channel?.enabled === false) {
    return edit(tracks[track] + '提测', [
      el('p', 'c-orange', '该通道尚未授权。请联系部署方核对提测开关和账号绑定。'),
    ]);
  }
  const fields = [
    el('strong', '', state.batch.name + '　' + contextLabel(scope)),
    el('p', 'lines', `目标算子 ${op.op_slug}，${tracks[track]}。本次将消耗平台配额。`),
    el('p', 'c-muted', '在本机启动对应算子和通道的提测 CLI。请核对通道、版本和测试结果。'),
    el(
      'code',
      'code',
      `python3 apex_submit.py --serve --op ${op.op_slug} --track ${track}` +
        ` --batch ${scope.batch_id} --round ${scope.evaluation_round_id} --problem-version ${scope.problem_version_id}` +
        (restore ? '' : ' --project ./project --tests ./tests.json'),
    ),
  ];
  if (restore) fields.push(el('p', 'lines', '恢复黄金版 r' + op.golden.rev + '　' + op.golden.sha256));
  else
    fields.push(
      field('提测类型', 'kind', op.latest && track === 'main' ? 'retest' : 'first', { options: kinds }),
    );
  fields.push(field('审批说明', 'note', '', { type: 'textarea', maxLength: 500 }));
  edit(
    restore ? '回滚至黄金版' : tracks[track] + '提测',
    fields,
    '确认提测',
    async ({ kind, note }) => {
      if (!note.trim()) throw Error('请填写审批说明');
      if (track === 'main' && Date.parse(op.lock.expires_at) <= Date.now()) {
        throw Error('写锁已过期，请刷新后重新领取');
      }
      const request = {
        ...scope,
        op_slug: op.op_slug,
        track,
        kind: restore ? 'restore' : kind,
        note,
        confirm_submit: true,
        ...(track === 'probe'
          ? { reservation_id: reservation }
          : {
              lock_id: op.lock.id,
              expected_parent_rev: op.expected_parent_rev,
              golden_sha256: op.golden_sha256,
            }),
      };
      let response;
      try {
        response = await fetch('http://127.0.0.1:17861/submit', {
          method: 'POST',
          credentials: 'omit',
          redirect: 'error',
          cache: 'no-store',
          headers: { 'Content-Type': 'application/json', 'X-Apex-Requested-With': 'web' },
          body: JSON.stringify(request),
        });
      } catch {
        throw Error('本机提测 CLI 未响应。请先核对提测流水和本机记录，再检查 CLI 是否已启动。');
      }
      const result = await response.json();
      if (!response.ok) throw Error(result.message || result.code || '提测失败');
      return result;
    },
    async (result) => {
      showToast('已提交 ' + (result.submission_id || result.id));
      await reload();
    },
  );
}

function search(label) {
  const input = el('input', 'inp');
  input.type = 'search';
  input.placeholder = label;
  input.setAttribute('aria-label', label);
  return input;
}

function filterPane(pane, controls, load, ...extra) {
  const result = el('div', 'results');
  let request = 0;
  const refresh = async (offset = 0) => {
    const id = ++request;
    const data = Object.fromEntries(Object.entries(controls).map(([k, n]) => [k, n.value.trim()]));
    try {
      const contents = await load(data, offset, refresh);
      if (id === request) result.replaceChildren(...contents);
    } catch (error) {
      if (id === request) result.replaceChildren(el('p', 'c-red', error.message));
    }
  };
  const form = el('form', 'filters');
  const submit = el('button', 'btn-soft', '查询');
  submit.type = 'submit';
  form.append(...Object.values(controls), submit, ...extra);
  form.onsubmit = (event) => {
    event.preventDefault();
    refresh();
  };
  for (const node of form.querySelectorAll('select')) node.onchange = () => refresh();
  pane.append(form, result);
  return refresh();
}

export function submissionsPane(pane, slug, problemVersion) {
  const filters = {
    ...(!slug && { op_slug: choices('算子', opOptions()) }),
    problem_version_id: versionChoices(slug, true),
    evaluation_round_id: roundChoices(true),
    track: choices('轨道', { '': '全部轨道', ...tracks }),
    kind: choices('提测类型', { '': '全部类型', ...allKinds }),
    result: search('结果，例如 AC'),
  };
  if (slug) filters.problem_version_id.value = String(problemVersion);
  return filterPane(pane, filters, async (values, offset, refresh) => {
    const limit = 50;
    const params = query({
      ...values,
      result: values.result.toUpperCase(),
      ...(slug && { op_slug: slug }),
      ...(!values.problem_version_id && { all_versions: true }),
      offset,
      limit,
    });
    const data = await apiFetch(`/api/v1/ledger/submissions?${params}`);
    const rows = data.items.map((item) => {
      const op = state.ops.find((o) => o.op_slug === item.op_slug);
      const actions = row(evidenceButton(item.id));
      if (
        item.track === 'main' &&
        item.id === op?.latest?.id &&
        item.evaluation_round_id === op.evaluation_round_id &&
        item.problem_version_id === op.problem_version_id &&
        op.golden &&
        requiresReview(op) &&
        canWrite()
      ) {
        actions.append(
          button('回滚', () =>
            prepareSubmission(op, 'restore', () => byId('btn-global-refresh').click()),
          ),
        );
      }
      return [
        el('span', 'lines', new Date(item.created_at).toLocaleString('zh-CN') + '\n' + item.actor),
        el('span', 'lines', item.op_slug + '\n' + contextLabel(item)),
        tracks[item.track],
        allKinds[item.kind],
        tagEl(resultLabel(item.result), item.result === 'AC' ? 'c-green' : 'c-orange'),
        fmtNum(item.score, 2),
        el('code', 'mono', item.submission_id || item.id),
        actions,
      ];
    });
    const pager = row();
    if (offset) pager.append(button('上一页', () => refresh(offset - limit)));
    if (rows.length === limit) pager.append(button('下一页', () => refresh(offset + limit)));
    return [
      table(
        ['提测时间 / 成员', '算子', '轨道', '类型', '结果', '分数', '提交 ID', '操作'],
        rows,
        '没有匹配的提测记录',
      ),
      pager,
    ];
  });
}

export function auditPane(pane, slug, problemVersion) {
  const id = search('提交 ID');
  pane.append(
    el(
      'p',
      'c-muted',
      '双轨隔离采用 Winnowing，k = 7，相似度达到 35% 时拦截。读取和导出源码均记录审计。',
    ),
  );
  const filters = {
    ...(!slug && { op_slug: choices('算子', opOptions()) }),
    problem_version_id: versionChoices(slug, true),
    evaluation_round_id: roundChoices(true),
    action: choices('审计动作', { '': '全部记录', ...auditActions }),
    submission_id: id,
  };
  if (slug) filters.problem_version_id.value = String(problemVersion);
  return filterPane(
    pane,
    filters,
    async (values) => {
      const params = query({
        ...values,
        ...(slug && { op_slug: slug }),
        ...(!values.problem_version_id && { all_versions: true }),
      });
      const { items } = await apiFetch(`/api/v1/ledger/audits?${params}`);
      return [
        table(
          ['时间', '算子', '成员', '动作', '提交 ID', '详情'],
          items.map((entry) => [
            new Date(entry.created_at).toLocaleString('zh-CN'),
            el('span', 'lines', [entry.op_slug, contextLabel(entry)].filter(Boolean).join('\n')),
            entry.actor,
            auditActions[entry.action] || entry.action,
            entry.submission_id,
            el('span', 'lines', entry.detail),
          ]),
          '没有匹配的审计记录',
        ),
      ];
    },
    evidenceButton(() => id.value),
  );
}

export function renderCompute() {
  const { quota, cookies, nodes } = state.overview;
  const cards = el('div', 'two-col');
  for (const [track, label] of Object.entries(tracks)) {
    const q = quota[track];
    const cookie = cookies.find((c) => c.track === track);
    const total = el('div', 'quota-count');
    total.append(el('b', '', q.remaining), el('span', 'c-muted', '/ ' + q.limit + ' 次'));
    const usage = el('div', 'usage');
    for (const [key, name] of Object.entries(allKinds)) {
      const part = el('div', '');
      part.append(el('span', 'c-muted', name), el('strong', 'num', q[key]));
      usage.append(part);
    }
    cards.append(
      panel(
        label + '今日剩余',
        total,
        usage,
        row(
          tagEl(
            cookie?.enabled ? '通道授权已开启' : '通道未授权',
            cookie?.enabled ? 'c-green' : 'c-orange',
          ),
          tagEl('Cookie ' + cookieText(cookie), cookie?.warning ? 'c-orange' : 'c-muted'),
          el('span', 'c-muted', '待回执 ' + q.pending),
        ),
      ),
    );
  }
  const occupancy = row();
  for (const n of nodes)
    occupancy.append(
      tagEl(
        n.name + '　' + (n.online ? n.occupant || '空闲' : '离线'),
        n.online ? (n.occupant ? 'c-orange' : 'c-green') : 'c-muted',
      ),
    );
  if (!nodes.length) occupancy.append(el('span', 'c-muted', '暂无 910B 在线或占用信息'));
  const history = panel('全队提测流水');
  byId('view-compute').replaceChildren(
    cards,
    row(
      tagEl('主号恢复预留 ' + quota.recovery_reserve + ' 次', 'c-blue'),
      tagEl(
        quota.cutoff_locked ? '截榜保护中，仅可恢复' : '截榜保护未开启',
        quota.cutoff_locked ? 'c-orange' : 'c-muted',
      ),
      el('span', 'c-muted', quota.date + ' 北京时间，所有批次共享每日配额'),
    ),
    panel('910B 在线与占用', occupancy),
    history,
  );
  submissionsPane(history);
}
