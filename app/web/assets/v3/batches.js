import {
  apiFetch,
  byId,
  button,
  choices,
  edit,
  el,
  field,
  opOptions,
  panel,
  query,
  row,
  send,
  state,
  tagEl,
} from './api.js?v=32';

export function batchName(id) {
  return state.batches.find((b) => b.batch_id === id)?.name || id;
}

export function currentVersion(slug, batch = state.batch) {
  return Object.hasOwn(batch.problem_versions, slug) ? batch.problem_versions[slug] : 1;
}

export function contextLabel(entry) {
  return [
    entry.problem_version_id && '题版 v' + entry.problem_version_id,
    entry.evaluation_round_id && '阶段 ' + entry.evaluation_round_id,
  ]
    .filter(Boolean)
    .join('　');
}

export function roundChoices(all = false) {
  const options = new Map();
  if (all) options.set('', '全部阶段');
  for (const r of state.batch.rounds) {
    const current = r.evaluation_round_id === state.batch.evaluation_round_id;
    const points = r.public_points ? ' / ' + r.public_points + ' 点' : '';
    options.set(
      String(r.evaluation_round_id),
      (current ? '当前' : '') + '阶段 ' + r.evaluation_round_id + points,
    );
  }
  return choices(
    '评测阶段',
    Object.fromEntries(options),
    all ? '' : String(state.batch.evaluation_round_id),
  );
}

export function versionChoices(slug, all = false) {
  const max = slug ? currentVersion(slug) : Math.max(1, ...Object.values(state.batch.problem_versions));
  const options = {};
  if (all) options[''] = '全部题版';
  for (let i = max; i >= 1; i--) options[i] = (i === max && slug ? '当前' : '') + '题版 v' + i;
  return choices('题目版本', options, all ? '' : String(max));
}

// Scope selection to this tab and identity. A document reload also discards all in-flight
// responses, modal closures and previously rendered submissions before the new batch loads.
function workspaceKey() {
  const { space_id, team_id } = state.activeWorkspace;
  return [state.me.user.user_id, space_id, team_id].join('/');
}

function rememberBatch(id, policy = false) {
  history.replaceState(
    { workspace: workspaceKey(), batch: id, defaultBatch: state.defaultBatchId, policy },
    '',
  );
}

function switchBatch(id, policy = !!document.querySelector('#batch-management')) {
  rememberBatch(id, policy);
  document.querySelector('.shell').inert = true;
  location.reload();
}

function renderPicker() {
  const picker = byId('batch-switcher');
  const batch = state.batch;
  picker.replaceChildren(
    ...state.batches.map(
      (item) => new Option(item.name + (item.read_only ? '（只读）' : ''), item.batch_id),
    ),
  );
  picker.value = batch.batch_id;
  picker.onchange = () => switchBatch(picker.value);
  const points =
    batch.mode === 'public' ? '　' + batch.public_points + '/' + batch.total_points + ' 点' : '';
  byId('round-label').textContent = '阶段 ' + batch.evaluation_round_id + points;
  byId('batch-picker').title =
    batch.name + ' (' + batch.batch_id + ')　' + byId('round-label').textContent;
  byId('batch-picker').hidden = false;
  const archive = byId('batch-archive');
  archive.hidden = !batch.read_only;
  if (batch.read_only) {
    archive.replaceChildren(
      el('span', '', batch.name + '只读，仅供历史查询和复盘。'),
      button(
        '切回' + batchName(state.defaultBatchId),
        () => switchBatch(state.defaultBatchId),
        'btn-link',
      ),
    );
  }
}

export async function bootBatches() {
  const { items, default_batch_id = 'b1' } = await apiFetch('/api/v1/batches');
  state.batches = items;
  state.defaultBatchId = default_batch_id;
  // Older pages saved b1 even on a first visit. Only resume a selection made
  // in this workspace under the same default, including an explicit archive view.
  const previous = history.state;
  const resume =
    previous?.workspace === workspaceKey() && (previous.defaultBatch ?? 'b1') === default_batch_id;
  state.batch =
    (resume && items.find((b) => b.batch_id === previous.batch)) ||
    items.find((b) => b.batch_id === default_batch_id);
  if (!state.batch) throw Error('当前战队的默认赛题批次不可用');
  rememberBatch(state.batch.batch_id);
  renderPicker();
  return resume && previous.policy ? 'policy' : undefined;
}

export async function refreshBatches() {
  const { items, default_batch_id = 'b1' } = await apiFetch('/api/v1/batches');
  const current = items.find((b) => b.batch_id === state.batch.batch_id);
  if (
    !current ||
    current.revision !== state.batch.revision ||
    current.read_only !== state.batch.read_only ||
    default_batch_id !== state.defaultBatchId
  ) {
    switchBatch(state.batch.batch_id);
    return false;
  }
  state.batches = items;
  renderPicker();
  return true;
}

function reopen(batch) {
  switchBatch(batch.batch_id, true);
}

function createBatch() {
  const mode = field('评测方式', 'mode', 'public', {
    options: { public: '公开测试点', hidden: '隐藏分布' },
  });
  const points = el('div', 'two-col');
  const number = { type: 'number', min: 1, max: 4096 };
  points.append(
    field('首阶段公开点数', 'public_points', '', number),
    field('总点数', 'total_points', '', number),
  );
  mode.onchange = () => {
    points.hidden = mode.querySelector('select').value !== 'public';
    for (const input of points.querySelectorAll('input')) input.disabled = points.hidden;
  };
  edit(
    '新建赛题批次',
    [
      field('批次名称', 'name', '', { placeholder: '第二批', maxLength: 64 }),
      field('批次编号，保存后不可修改', 'batch_id', '', {
        placeholder: 'b2',
        pattern: '[a-z][a-z0-9_\\-]{0,31}',
        maxLength: 32,
        title: '小写字母开头，可用数字、下划线和连字符',
      }),
      mode,
      points,
      el('p', 'c-muted', '新批次将共用通用知识和全队配额。题目、探针与版本账本独立管理。'),
    ],
    '创建并切换',
    (data) => {
      if (data.mode === 'hidden') {
        delete data.public_points;
        delete data.total_points;
      } else if (data.public_points > data.total_points) {
        throw Error('公开点数不能超过总点数');
      }
      return send('/api/v1/batches', 'POST', data);
    },
    reopen,
  );
}

function advanceRound(batch) {
  const fields = [
    field('新阶段名称', 'label', '', {
      placeholder: '第 ' + (batch.evaluation_round_id + 1) + ' 阶段',
      maxLength: 64,
    }),
  ];
  if (batch.mode === 'public')
    fields.push(
      field(
        '累计公开点数（当前 ' + batch.public_points + ' / ' + batch.total_points + '）',
        'public_points',
        '',
        {
          type: 'number',
          min: batch.public_points + 1,
          max: batch.total_points,
        },
      ),
    );
  fields.push(
    el(
      'p',
      'c-muted',
      '启动后不可撤回。原黄金版源码会保留，须在新阶段复测并校准后再比较得分。请先结清在途提测。',
    ),
  );
  edit(
    '开始下一阶段 · ' + batch.name,
    fields,
    '开始新阶段',
    (data) => send(`/api/v1/batches/${batch.batch_id}/rounds`, 'POST', data),
    reopen,
  );
}

function upgradeProblem(batch) {
  const slug = field('算子', 'op_slug', '', { options: opOptions('选择算子') });
  const preview = el('p', 'c-muted');
  slug.onchange = () => {
    const v = currentVersion(slug.querySelector('select').value);
    preview.textContent = '当前题版 v' + v + '，即将创建 v' + (v + 1);
  };
  edit(
    '创建题目新版 · ' + batch.name,
    [
      slug,
      preview,
      field('变更原因', 'reason', '', {
        type: 'textarea',
        maxLength: 500,
        placeholder: '例如题目规格或模板发生变化',
      }),
      el(
        'p',
        'c-muted',
        '只增加公开测试点时，请使用「开始下一阶段」。新版须重新登记参考资料与源码授权，旧版只读留存。',
      ),
    ],
    '创建题目新版',
    ({ op_slug, reason }) =>
      send(`/api/v1/batches/${batch.batch_id}/ops/${encodeURIComponent(op_slug)}/versions`, 'POST', {
        reason,
      }),
    reopen,
  );
}

const historyFields = {
  operator: {
    display_name: '名称',
    weight: '权重',
    main_best_score: '主号最好成绩',
    base_rev: '基线版本',
  },
  submission: {
    submission_id: '提交 ID',
    track: '通道',
    status: '状态',
    score: '得分',
    snapshot_id: '快照 ID',
  },
  probe: { category: '分类', confidence: '置信度', conclusion: '探针结论' },
};

function legacyHistory() {
  const types = { '': '全部记录', operator: '算子', submission: '提测', probe: '探针' };
  const kind = choices('记录类型', types);
  const slug = el('input', 'inp');
  slug.type = 'search';
  slug.placeholder = '完整算子编号';
  slug.setAttribute('aria-label', slug.placeholder);
  const list = el('div', 'facts');
  const pages = row();
  let request = 0;
  const limit = 30;
  const load = async (offset = 0) => {
    const id = ++request;
    pages.replaceChildren();
    list.replaceChildren(el('span', 'c-muted', '正在读取旧记录…'));
    const params = query({ op_slug: slug.value.trim(), kind: kind.value, limit: limit + 1, offset });
    try {
      const { items } = await apiFetch(`/api/v1/batches/b1/history?${params}`);
      if (id !== request) return;
      list.replaceChildren(
        ...items.slice(0, limit).map((entry) => {
          const record = el('details', 'fact');
          const title = el('summary');
          title.append(
            tagEl(types[entry.kind], 'c-muted'),
            el('strong', '', entry.op_slug),
            el('small', 'c-muted', new Date(entry.created_at).toLocaleString('zh-CN')),
          );
          record.append(title);
          for (const [key, label] of Object.entries(historyFields[entry.kind]))
            if (entry.data[key] != null) record.append(el('p', 'lines', label + '　' + entry.data[key]));
          record.append(el('small', 'c-muted', '原记录 ID　' + entry.legacy_id));
          return record;
        }),
      );
      if (!items.length) list.append(el('div', 'empty', '没有匹配的旧记录'));
      if (offset) pages.append(button('上一页', () => load(offset - limit)));
      if (offset || items.length > limit)
        pages.append(el('span', 'c-muted', '第 ' + (offset / limit + 1) + ' 页'));
      if (items.length > limit) pages.append(button('下一页', () => load(offset + limit)));
    } catch (error) {
      if (id === request) list.replaceChildren(el('p', 'c-red', error.message));
    }
  };
  kind.onchange = () => load();
  slug.onkeydown = (event) => {
    if (event.key === 'Enter') {
      event.preventDefault();
      load();
    }
  };
  edit('第一批 · 旧平台历史', [
    el('p', 'c-muted', '导入的旧记录仅供查阅。旧成绩未经本账本验证，不能作为黄金版。'),
    row(
      kind,
      slug,
      button('查询', () => load()),
    ),
    list,
    pages,
  ]);
  return load();
}

export function batchManagement() {
  const batch = state.batch;
  const heading = row(
    el('h2', '', batch.name + '（' + batch.batch_id + '）'),
    tagEl(batch.mode === 'public' ? '公开测试点' : '隐藏分布', 'c-blue'),
  );
  if (batch.batch_id === 'b1' && state.overview.has_legacy_history)
    heading.append(button('查看旧平台历史', legacyHistory, 'btn-link'));
  const block = panel('', heading);
  block.id = 'batch-management';
  const history = el('ol', 'round-history');
  history.setAttribute('aria-label', '评测阶段记录');
  for (const r of batch.rounds) {
    const item = el('li');
    if (r.evaluation_round_id === batch.evaluation_round_id) item.setAttribute('aria-current', 'step');
    item.append(
      el(
        'small',
        '',
        '阶段 ' + r.evaluation_round_id + (item.hasAttribute('aria-current') ? ' · 当前' : ''),
      ),
      el('strong', '', r.label),
    );
    if (batch.mode === 'public')
      item.append(el('span', 'num', '公开 ' + r.public_points + ' / ' + batch.total_points + ' 点'));
    if (r.started_at) {
      const when = new Date(r.started_at);
      item.append(
        el(
          'small',
          'num',
          when.toLocaleString('zh-CN', { dateStyle: 'short', timeStyle: 'short' }) + ' 起',
        ),
      );
    }
    history.append(item);
  }
  block.append(history);
  if (state.isCaptain && !batch.read_only) {
    const advance = batch.mode === 'hidden' || batch.public_points < batch.total_points;
    block.append(
      row(
        advance && button('开始下一阶段', () => advanceRound(batch), 'btn-primary'),
        state.ops.length > 0 && button('创建题目新版', () => upgradeProblem(batch)),
        button('新建赛题批次', createBatch),
      ),
    );
  }
  return block;
}
