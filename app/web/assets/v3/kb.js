import {
  apiFetch,
  button,
  byId,
  canWrite,
  choices,
  edit,
  download,
  table,
  el,
  field,
  fmtRelativeAge,
  opOptions,
  panel,
  query,
  row,
  send,
  showToast,
  state,
  tabs,
  tagEl,
} from './api.js?v=32';
import {
  batchName,
  currentVersion,
  contextLabel,
  roundChoices,
  versionChoices,
} from './batches.js?v=32';
import { prepareSubmission } from './ledger.js?v=32';

const categories = { operator: '算子', hardware: '硬件机制', pitfall: '踩坑禁区' };

function propose(reload) {
  const text = { type: 'textarea', maxLength: 4000 };
  const scope = field('适用范围', 'applicability', 'batch', {
    options: { batch: '仅当前批次 · ' + state.batch.name, general: '跨批次通用' },
  });
  const slug = field('适用算子', 'op_slug', '', {
    options: opOptions('本批次所有算子'),
    required: false,
  });
  scope.onchange = () => {
    slug.hidden = scope.querySelector('select').value === 'general';
    slug.querySelector('select').disabled = slug.hidden;
  };
  edit(
    '提交知识候选',
    [
      field('标题', 'title', '', { maxLength: 160 }),
      field('分类', 'category', 'operator', { options: categories }),
      scope,
      slug,
      field('结论', 'content', '', text),
      field('适用条件', 'conditions', '', text),
      field('反例', 'counterexample', '', text),
      field('实测证据', 'evidence', '', text),
    ],
    '提交审核',
    (data) => {
      if (!data.op_slug) delete data.op_slug;
      return send('/api/v1/facts/knowledge', 'POST', data);
    },
    () => {
      showToast('已收件，等待队长审核');
      return reload();
    },
  );
}

const enforcementLabels = {
  hard_ban: '硬禁令',
  protected_rule: '保护规则',
  conditional_warn: '条件警告',
  advice: '建议',
};

function knowledgeItem(item, pending, reload) {
  const card = el('details', 'fact');
  const title = el('summary');
  const historical =
    item.applicability === 'batch' &&
    (item.batch_id !== state.batch.batch_id ||
      (item.op_slug && currentVersion(item.op_slug) !== item.problem_version_id));
  const origin =
    item.applicability === 'general'
      ? '跨批次通用'
      : [batchName(item.batch_id), item.problem_version_id && 'v' + item.problem_version_id]
          .filter(Boolean)
          .join(' ');
  title.append(
    tagEl(origin, historical ? 'c-orange' : 'c-muted'),
    tagEl(categories[item.category] || item.category, 'c-blue'),
    el('strong', '', item.title),
    el(
      'small',
      'c-muted',
      item.op_slug || (Object.keys(item.scope || {}).length ? '限特定范围' : '全部算子'),
    ),
  );
  if (historical) title.append(tagEl('历史参考', 'c-orange'));
  if (item.grade) title.append(tagEl(item.grade, 'c-muted'));
  if (item.enforcement) {
    title.append(
      tagEl(
        enforcementLabels[item.enforcement] || item.enforcement,
        item.enforcement === 'hard_ban' ? 'c-red' : 'c-blue',
      ),
    );
  }
  if (item.scope_match) {
    title.append(
      item.scope_match === 'MATCH' ? tagEl('条件匹配', 'c-green') : tagEl('条件需复核', 'c-orange'),
    );
  }
  card.append(title, el('p', 'lines', item.content));
  if (item.enforcement) card.append(el('code', 'mono', item.enforcement));
  if (Object.keys(item.scope || {}).length)
    card.append(el('pre', 'code', JSON.stringify(item.scope, null, 2)));
  for (const [name, value] of [
    ['适用条件', item.conditions],
    ['反例', item.counterexample],
    ['实测证据', item.evidence],
  ]) {
    card.append(el('b', 'c-muted', name), el('p', 'lines', value));
  }
  card.append(el('small', 'c-muted', [item.author, fmtRelativeAge(item.created_at)].join(' · ')));
  if (pending && canWrite() && state.isCaptain) {
    const review = (approve) =>
      edit(
        approve ? '发布知识' : '驳回候选',
        [
          el('p', '', item.title),
          el(
            'p',
            'c-muted',
            approve ? '确认已核对适用条件、反例和实测证据。' : '此条候选将从待审列表移除。',
          ),
        ],
        approve ? '确认发布' : '确认驳回',
        () => send(`/api/v1/facts/knowledge/${item.id}/review`, 'POST', { approve }),
        reload,
      );
    card.append(
      row(
        !historical && button('审核发布', () => review(true), 'btn-primary'),
        button('驳回', () => review(false)),
      ),
    );
  }
  return card;
}

function knowledgePane(pane) {
  const slug = choices('算子', opOptions());
  const scope = choices(
    '知识范围',
    { current: '当前适用', general: '通用知识', batch: '本批次专属', all: '全部历史' },
    'current',
  );
  const category = choices('分类', { '': '全部分类', ...categories });
  const status = choices('审核状态', { published: '生效知识', pending: '待审核' }, 'published');
  const q = el('input', 'inp');
  q.placeholder = '检索结论、条件或证据';
  q.setAttribute('aria-label', q.placeholder);
  q.maxLength = 500;
  q.type = 'search';
  const controls = el('form', 'filters');
  const list = el('div', 'facts');
  let request = 0;
  const reload = async () => {
    const id = ++request;
    const pending = status.value === 'pending';
    scope.querySelector('option[value="all"]').textContent = pending ? '本批次含旧题版' : '全部历史';
    const params = query({
      op_slug: slug.value,
      q: q.value.trim(),
      category: category.value,
      applicability: scope.value,
      status: status.value,
    });
    try {
      const { items } = await apiFetch(`/api/v1/facts/knowledge?${params}`);
      if (id !== request) return;
      list.replaceChildren(...items.map((item) => knowledgeItem(item, pending, reload)));
      if (!items.length)
        list.append(el('div', 'empty', pending ? '没有待审核的知识' : '暂无匹配的生效知识'));
    } catch (error) {
      if (id === request) list.replaceChildren(el('p', 'c-red', error.message));
    }
  };
  controls.append(scope, slug, category);
  if (state.isCaptain) controls.append(status);
  controls.append(q, el('button', 'btn-soft', '检索'));
  if (canWrite()) controls.append(button('提交知识', () => propose(reload), 'btn-primary'));
  controls.onchange = reload;
  controls.onsubmit = (e) => {
    e.preventDefault();
    reload();
  };
  pane.append(panel('Layer 1 知识库', controls, list));
  return reload();
}

export function parsePoints(raw, count) {
  if (!raw.trim()) throw Error('请填写至少一个公开测试点');
  const ids = new Set();
  return raw
    .trim()
    .split(/\r?\n/)
    .filter((line) => line.trim())
    .map((line, i) => {
      const cols = line
        .trim()
        .split(line.includes('\t') ? '\t' : /[,，]/)
        .map((s) => s.trim());
      const [id, time, best, shape, dtype] = cols;
      const point_id = Number(id);
      const time_i = Number(time);
      const best_time_i = Number(best);
      if (
        cols.length > 5 ||
        !Number.isInteger(point_id) ||
        point_id < 1 ||
        point_id > count ||
        ids.has(point_id)
      )
        throw Error('第 ' + (i + 1) + ' 行需填写 1 至 ' + count + ' 之间的唯一点号和有效列');
      ids.add(point_id);
      if (![time_i, best_time_i].every((n) => Number.isFinite(n) && n > 0))
        throw Error('第 ' + (i + 1) + ' 行的实测和最优耗时必须为正数');
      return { point_id, time_i, best_time_i, ...(shape && { shape }), ...(dtype && { dtype }) };
    });
}

export function parseResult(data) {
  const times = data.vis_times
    .trim()
    .split(/[\s,，]+/)
    .filter(Boolean)
    .map(Number);
  if (!times.length || times.some((n) => !Number.isFinite(n) || n < 0)) {
    throw Error('可见用时应为用逗号或空格分隔的非负数');
  }
  let buckets;
  try {
    buckets = JSON.parse(data.buckets);
  } catch {
    throw Error('请按示例填写 JSON 桶图');
  }
  if (
    !buckets ||
    typeof buckets !== 'object' ||
    Array.isArray(buckets) ||
    !Object.keys(buckets).length ||
    Object.entries(buckets).some(([k, v]) => !k.trim() || !Number.isFinite(v) || v < 0)
  )
    throw Error('每个桶需要名称和非负数值');
  return { ...data, buckets, vis_times: times };
}

function complete(item, reload) {
  if (!item.is_current) throw Error('历史记录仅供查阅');
  if (item.mode === 'public') {
    const count = state.batch.public_points;
    return edit(
      '回填逐点实测 · ' + item.op_slug,
      [
        el('strong', '', state.batch.name + '　' + contextLabel(item)),
        el('p', 'lines', item.hypothesis),
        el(
          'p',
          'c-muted',
          `本阶段已公开 ${count} 个点，可填写其中一部分。每行一个点，用逗号或制表符分列。Shape 与 dtype 可省略。`,
        ),
        field('点号、实测耗时（µs）、最优耗时（µs）、Shape、dtype', 'points', '', {
          type: 'textarea',
          rows: 6,
          placeholder: '1, 12.4, 9.2, 32x128, fp16\n2, 7.2, 7.1',
        }),
        field('实测结论', 'conclusion', '', { type: 'textarea', maxLength: 4000 }),
      ],
      '确认回填',
      ({ points, conclusion }) =>
        send(`/api/v1/facts/probes/${item.id}/result`, 'POST', {
          points: parsePoints(points, count),
          conclusion,
        }),
      reload,
    );
  }
  edit(
    '回填 ' + item.op_slug,
    [
      el('p', 'lines', item.hypothesis),
      field('Δest_hid', 'delta_est_hid', '', { type: 'number', step: 'any' }),
      field('ΔWALL', 'delta_wall', '', { type: 'number', step: 'any' }),
      field('vis_times（用逗号分隔）', 'vis_times'),
      field('隐藏分布桶图（JSON）', 'buckets', '', {
        type: 'textarea',
        placeholder: '{"小型": 2, "中型": 8, "大型": 3}',
      }),
      field('探针结论', 'conclusion', '', { type: 'textarea', maxLength: 4000 }),
    ],
    '确认回填',
    (data) => send(`/api/v1/facts/probes/${item.id}/result`, 'POST', parseResult(data)),
    reload,
  );
}

function probeItem(item, reload) {
  const card = el('article', 'probe');
  const summary = row(
    el('strong', '', item.op_slug),
    el('small', 'c-muted', contextLabel(item)),
    (!item.is_current || state.batch.read_only) && tagEl('历史记录，只读', 'c-orange'),
    tagEl(
      { reserved: '预约中', completed: '已回填', expired: '已过期' }[item.status],
      item.status === 'completed' ? 'c-green' : 'c-muted',
    ),
    el('small', 'c-muted', item.author + ' · ' + fmtRelativeAge(item.created_at)),
  );
  card.append(summary, el('h3', 'lines', item.hypothesis));
  if (item.status === 'completed') {
    if (item.mode === 'public') {
      const points = [...item.points].sort((a, b) => b.ratio - a.ratio);
      card.append(
        el('p', 'lines', item.conclusion),
        el(
          'small',
          'c-muted',
          `已测 ${points.length} 点合计 ${Number(item.vis_sum.toPrecision(8))} µs。仅与同一阶段、相同点集比较。`,
        ),
        table(
          ['点号', '实测 µs', '最优 µs', '耗时比 ↓', 'Shape', 'dtype'],
          points.map((point) => [
            point.point_id,
            point.time_i,
            point.best_time_i,
            tagEl(point.ratio.toFixed(3) + ' ×', point.ratio > 1 ? 'c-orange' : 'c-green'),
            point.shape,
            point.dtype,
          ]),
        ),
      );
      return card;
    }
    const bars = el('div', 'bars');
    const max = Math.max(...Object.values(item.buckets)) || 1;
    for (const [key, value] of Object.entries(item.buckets)) {
      const bar = el('progress');
      bar.max = max;
      bar.value = value;
      bar.setAttribute('aria-label', key);
      bars.append(el('span', '', key), bar, el('span', 'num', value));
    }
    card.append(
      el('p', 'lines', item.conclusion),
      row(
        tagEl('Δest_hid ' + item.delta_est_hid, 'c-blue'),
        tagEl('ΔWALL ' + item.delta_wall, 'c-blue'),
      ),
      el('p', 'mono', 'vis_times　' + item.vis_times.join(', ')),
      bars,
    );
  } else if (item.status === 'reserved' && item.is_current) {
    card.append(
      el('p', 'c-muted', '有效至 ' + new Date(item.expires_at).toLocaleString('zh-CN')),
      el('code', 'mono', item.id),
    );
    const actions = row();
    if (canWrite() && item.mine)
      actions.append(button('探针号提测', () => prepareSubmission(item, 'probe', reload, item.id)));
    if (canWrite() && (state.isCaptain || item.mine))
      actions.append(button('回填结果', () => complete(item, reload), 'btn-primary'));
    card.append(actions);
  }
  return card;
}

export function probePane(pane, slug, problemVersion) {
  const isPublic = state.batch.mode === 'public';
  const stage = roundChoices();
  let version = versionChoices(slug);
  if (problemVersion) version.value = String(problemVersion);
  version.hidden = !slug || version.length === 1;
  const selection = choices('算子', opOptions(), slug || '');
  const list = el('div', 'facts');
  let request = 0;
  const reload = async () => {
    const id = ++request;
    const op = slug || selection.value;
    const past =
      Number(stage.value) !== state.batch.evaluation_round_id ||
      (op && Number(version.value) !== currentVersion(op));
    if (create) create.hidden = !!past;
    list.replaceChildren();
    const params = query({
      op_slug: op,
      evaluation_round_id: stage.value,
      problem_version_id: op ? version.value : '',
    });
    try {
      const { items } = await apiFetch(`/api/v1/facts/probes?${params}`);
      if (id !== request) return;
      items.sort((a, b) => a.op_slug.localeCompare(b.op_slug));
      list.replaceChildren(...items.map((item) => probeItem(item, reload)));
      if (!items.length)
        list.append(el('div', 'empty', past ? '此阶段与题版暂无记录' : '暂无预约或实测结论'));
    } catch (error) {
      if (id === request) list.replaceChildren(el('p', 'c-red', error.message));
    }
  };
  const reserve = () =>
    edit(
      isPublic ? '预约逐点实测' : '预约独立壳探针',
      [
        el('p', 'c-muted', state.batch.name + '　阶段 ' + state.batch.evaluation_round_id),
        slug
          ? el('strong', '', slug)
          : field('算子', 'op_slug', selection.value, { options: opOptions('选择算子') }),
        field('待验证假设', 'hypothesis', '', { type: 'textarea', maxLength: 1000 }),
        el('p', 'c-muted', '预约保留 24 小时。请使用独立探针壳，禁止携带主线代码。'),
      ],
      '防重预约',
      (data) => send('/api/v1/facts/probes', 'POST', { ...data, op_slug: slug || data.op_slug }),
      (result) => {
        selection.value = result.op_slug;
        return selectVersion();
      },
    );
  const create = canWrite() && button(isPublic ? '预约实测' : '预约探针', reserve, 'btn-primary');
  const controls = row(!slug && selection, stage, version, create);
  const selectVersion = () => {
    const op = slug || selection.value;
    const next = versionChoices(op);
    next.hidden = !op || next.length === 1;
    next.onchange = reload;
    version.replaceWith(next);
    version = next;
    return reload();
  };
  selection.onchange = selectVersion;
  stage.onchange = version.onchange = reload;
  if (slug) pane.append(controls, list);
  else pane.append(panel(isPublic ? '公开测试点与实验事实' : '探针事实库', controls, list));
  return reload();
}

export function renderLibrary() {
  const root = byId('view-kb');
  root.replaceChildren(
    tabs(
      {
        kb: '知识库',
        probes: state.batch.mode === 'public' ? '逐点实测' : '探针事实',
        ...(!state.batch.read_only && { skills: '技能包' }),
      },
      null,
      (key, pane) => {
        if (key === 'kb') return knowledgePane(pane);
        if (key === 'probes') return probePane(pane);
        pane.append(
          panel(
            'ascendc-op-contest-kit',
            el('p', 'c-muted', '主线优化、四集测试与提测预检。'),
            download('下载主线技能包', '/api/v1/skills/contest-kit.zip'),
          ),
          panel(
            'ascend-apex-probe',
            el('p', 'c-muted', '在独立壳中本地推演隐藏分布，回填实测结论。'),
            download('下载探针技能包', '/api/v1/skills/probe.zip'),
          ),
        );
      },
    ),
  );
}
