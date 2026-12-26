/* H11: 10-view Research Explorer for KB Probes Pool (per-op pagination, provenance & invalidation chain) */

import { apiFetch, clear, el, showToast, tagEl } from './api.js?v=10';
import { buildServerScoringView } from './scoring.js?v=10';

export const RESEARCH_VIEWS = [
  { id: 'operator_overview', label: '算子概览' },
  { id: 'case_profile', label: '样本' },
  { id: 'group_profile', label: '组' },
  { id: 'knowledge_gaps', label: '缺口' },
  { id: 'evidence_trace', label: '证据溯源' },
  { id: 'experiment_history', label: '实验' },
  { id: 'counterexamples', label: '反例' },
  { id: 'compare_versions', label: '版本对照' },
  { id: 'prediction_review', label: '估分复核' },
  { id: 'handoff', label: '交接' },
];

export const RESEARCH_ROLES = [
  { id: 'planning', label: '规划视角' },
  { id: 'probe', label: '探针视角' },
  { id: 'optimization', label: '优化视角' },
];

export async function queryResearchView({
  scope,
  view = 'operator_overview',
  role = 'planning',
  level = 2,
  entryId = null,
  offset = 0,
  limit = 20,
}) {
  const payload = {
    scope,
    view,
    role,
    level,
    offset,
    limit,
  };
  if (entryId) payload.entry_id = entryId;
  return apiFetch('/api/v1/probes/research/query', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export async function loadResearchPage(options, query = queryResearchView) {
  if (options.view === 'evidence_trace' && !options.entryId) {
    return { data: null, error: '请先在算子概览选择一条研究条目，再打开证据溯源。' };
  }
  try {
    const data = await query(options);
    return { data, error: null };
  } catch (err) {
    return { data: null, error: err?.message || '研究视图加载失败，请重试。' };
  }
}

export function renderResearchDetail(container, item, { onTraceEntry } = {}) {
  if (!container) return;
  clear(container);
  if (!item) {
    container.appendChild(el('div', 'empty', '选择左侧研究条目查看详情、来源与失效链'));
    return;
  }

  const headGrid = el('div', 'two-col');
  const c1 = el('div', 'soft-box');
  c1.appendChild(el('span', 'lbl', '条目 ID 与类型'));
  c1.appendChild(el('b', 'mono', `${item.id} · ${item.kind}`));
  const c2 = el('div', 'soft-box');
  c2.appendChild(el('span', 'lbl', '证据等级与适用性'));
  c2.appendChild(el('b', 'mono', `${item.grade || 'UNKNOWN'} · ${item.applicability || '—'}`));
  headGrid.appendChild(c1);
  headGrid.appendChild(c2);
  container.appendChild(headGrid);

  // 4 independent statuses
  const stRow = el('div', 'toolbar-group');
  stRow.appendChild(tagEl(`执行:${item.execution || 'unknown'}`, 'c-muted'));
  stRow.appendChild(tagEl(`有效:${item.validity || 'unknown'}`, item.validity === 'valid' ? 'c-green' : 'c-orange'));
  stRow.appendChild(tagEl(`结论:${item.verdict || 'unknown'}`, item.verdict === 'confirmed' ? 'c-green' : 'c-blue'));
  stRow.appendChild(
    tagEl(`验收:${item.acceptance || 'pending'}`, item.acceptance === 'accepted' ? 'c-green' : 'c-purple'),
  );
  stRow.appendChild(tagEl(`值态:${item.value_state || 'UNKNOWN'}`, 'c-muted'));
  container.appendChild(stRow);

  if (item.restricted) {
    const rBox = el('div', 'soft-box');
    rBox.appendChild(el('b', '', '受限证据引用'));
    rBox.appendChild(el('span', 'lbl mono', `脱敏编号：${item.reference || '未提供'}`));
    container.appendChild(rBox);
    return;
  }

  if (item.subject || item.attribute) {
    const sa = el('div', 'soft-box');
    sa.appendChild(el('span', 'lbl', '对象 / 属性'));
    sa.appendChild(el('b', 'mono', `${item.subject || '—'} / ${item.attribute || '—'}`));
    container.appendChild(sa);
  }

  if (
    ['calculation', 'prediction', 'feedback', 'snapshot'].includes(item.kind) ||
    (item.result && Object.keys(item.result).length > 0)
  ) {
    container.appendChild(buildServerScoringView(item));
  }

  // Provenance & invalidation chain
  const chain = el('div', 'soft-box');
  chain.appendChild(el('b', '', '来源与失效传播链'));
  const lines = [];
  if (Array.isArray(item.supports) && item.supports.length) {
    lines.push(`支持证据：${item.supports.join(', ')}`);
  }
  if (Array.isArray(item.refutes) && item.refutes.length) {
    lines.push(`反证：${item.refutes.join(', ')}`);
  }
  if (Array.isArray(item.depends_on) && item.depends_on.length) {
    lines.push(`依赖：${item.depends_on.join(', ')}`);
  }
  if (item.supersedes) {
    lines.push(`替代旧条目：${item.supersedes}`);
  }
  if (Array.isArray(item.conflicts) && item.conflicts.length) {
    lines.push(`冲突条目：${item.conflicts.join(', ')}`);
  }
  if (item.reason) {
    lines.push(`理由：${item.reason}`);
  }
  chain.appendChild(el('span', 'lbl mono', lines.length ? lines.join('\n') : '无关联上游或修订记录'));

  if (item.affected && typeof item.affected === 'object') {
    const affBits = Object.entries(item.affected)
      .filter(([, arr]) => Array.isArray(arr) && arr.length > 0)
      .map(([k, arr]) => `${k}: ${arr.join(', ')}`);
    if (affBits.length) {
      chain.appendChild(el('span', 'lbl mono', `受影响待核下游：${affBits.join(' | ')}`));
    }
  }
  if (onTraceEntry && item.id) {
    const trBtn = el('button', 'btn-link', '按此条目展开证据溯源');
    trBtn.type = 'button';
    trBtn.addEventListener('click', () => onTraceEntry(item.id));
    chain.appendChild(trBtn);
  }
  container.appendChild(chain);

  if (item.summary && Object.keys(item.summary).length) {
    const sBox = el('div', 'soft-box');
    sBox.appendChild(el('b', '', '结构化摘要'));
    sBox.appendChild(el('pre', 'code-snippet', JSON.stringify(item.summary, null, 2)));
    container.appendChild(sBox);
  }
}

export function renderResearchToolbar(container, { scopes, selectedIdx, view, role, offset, total, limit, error, onChange }) {
  if (!container) return;
  clear(container);
  if (error) {
    const notice = el('div', 'soft-box', error);
    notice.setAttribute('role', 'alert');
    container.appendChild(notice);
  }

  if (!Array.isArray(scopes) || !scopes.length) {
    const empty = el('div', 'soft-box');
    empty.appendChild(el('b', '', '研究索引十视图'));
    empty.appendChild(
      el('span', 'lbl', '当前空间尚无已登记研究范围（导入 A13 交接或执行历史迁移后即可按题浏览十视图）。'),
    );
    container.appendChild(empty);
    return;
  }

  const row1 = el('div', 'toolbar-group');
  const scopeSel = el('select', 'pill-select');
  scopeSel.setAttribute('aria-label', '选择研究范围');
  scopes.forEach((sc, idx) => {
    const s = sc.scope || {};
    const opt = el(
      'option',
      '',
      `${s.op_slug} · ${s.platform}/${s.competition_id}#${s.problem_id} (${sc.entry_count})`,
    );
    opt.value = String(idx);
    if (idx === selectedIdx) opt.selected = true;
    scopeSel.appendChild(opt);
  });
  scopeSel.addEventListener('change', () => onChange({ scopeIdx: Number(scopeSel.value), offset: 0 }));

  const viewSel = el('select', 'pill-select');
  viewSel.setAttribute('aria-label', '选择研究视图');
  for (const v of RESEARCH_VIEWS) {
    const opt = el('option', '', v.label);
    opt.value = v.id;
    if (v.id === view) opt.selected = true;
    viewSel.appendChild(opt);
  }
  viewSel.addEventListener('change', () => onChange({ view: viewSel.value, offset: 0 }));

  const roleSel = el('select', 'pill-select');
  roleSel.setAttribute('aria-label', '选择角色展示');
  for (const r of RESEARCH_ROLES) {
    const opt = el('option', '', r.label);
    opt.value = r.id;
    if (r.id === role) opt.selected = true;
    roleSel.appendChild(opt);
  }
  roleSel.addEventListener('change', () => onChange({ role: roleSel.value, offset: 0 }));

  row1.appendChild(scopeSel);
  row1.appendChild(viewSel);
  row1.appendChild(roleSel);
  container.appendChild(row1);

  if (total > limit) {
    const pager = el('div', 'row-between');
    pager.appendChild(
      el('span', 'lbl mono', `第 ${offset + 1}–${Math.min(total, offset + limit)} / 共 ${total} 条`),
    );
    const btns = el('div', 'toolbar-group');
    const prevBtn = el('button', 'btn-soft', '上一页');
    prevBtn.type = 'button';
    prevBtn.disabled = offset <= 0;
    prevBtn.addEventListener('click', () => onChange({ offset: Math.max(0, offset - limit) }));
    const nextBtn = el('button', 'btn-soft', '下一页');
    nextBtn.type = 'button';
    nextBtn.disabled = offset + limit >= total;
    nextBtn.addEventListener('click', () => onChange({ offset: offset + limit }));
    btns.appendChild(prevBtn);
    btns.appendChild(nextBtn);
    pager.appendChild(btns);
    container.appendChild(pager);
  }
}

export async function runHandoffImport(rawJsonText, { dryRun = true } = {}) {
  let parsed;
  try {
    parsed = JSON.parse(String(rawJsonText || ''));
  } catch {
    throw new Error('交接 JSON 格式无效，请检查后重试');
  }
  if (!parsed || typeof parsed !== 'object') {
    throw new Error('交接内容必须是 JSON 对象');
  }
  const payload = { ...parsed, dry_run: Boolean(dryRun) };
  const res = await apiFetch('/api/v1/probes/research/handoff', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
  showToast(dryRun ? 'A13 交接预演完成（零业务写入）' : `A13 交接导入完成：新增 ${res?.new ?? 0} 条`);
  return res;
}
