/* H11: Per-attribute coverage summary and independent 4-status display for Home Op Drawer */

import { clear, el, tagEl } from './api.js?v=10';

/**
 * Summarize research claims by attribute without fabricating percentages or extrapolating
 * a single attribute (such as totalNum) into overall restoration.
 */
export function summarizeAttributeCoverage(researchResp) {
  const items = Array.isArray(researchResp?.items) ? researchResp.items : [];
  const scope = researchResp?.scope || null;
  const scopeComplete = Boolean(
    scope && scope.platform && scope.competition_id && scope.problem_id && scope.op_slug,
  );
  const byAttr = new Map();
  let conflicts = 0;

  for (const item of items) {
    if (!item || item.kind !== 'claim') continue;
    const attr = String(item.attribute || 'unspecified');
    const slot = byAttr.get(attr) || {
      attribute: attr,
      confirmed: 0,
      range: 0,
      conditional: 0,
      unknown: 0,
      untested: 0,
      conflict: 0,
      pending: 0,
    };
    const hasConflict =
      item.verdict === 'conflict' ||
      item.value_state === 'CONFLICT' ||
      (Array.isArray(item.conflicts) && item.conflicts.length > 0);
    if (hasConflict) {
      slot.conflict += 1;
      conflicts += 1;
    } else if (item.usable_as_confirmed) {
      slot.confirmed += 1;
    } else if (item.verdict === 'range' && item.acceptance === 'accepted') {
      slot.range += 1;
    } else if (item.value_state === 'UNTESTED') {
      slot.untested += 1;
    } else if (item.verdict === 'conditional') {
      slot.conditional += 1;
    } else {
      slot.unknown += 1;
    }
    if (item.acceptance === 'pending') slot.pending += 1;
    byAttr.set(attr, slot);
  }

  return {
    scopeComplete,
    attributes: Array.from(byAttr.values()).sort((a, b) =>
      a.attribute.localeCompare(b.attribute),
    ),
    totalClaims: items.filter((x) => x && x.kind === 'claim').length,
    conflicts,
    // Denominator of hidden testcase attributes is server-owned and unknown unless explicitly proved
    showPercentage: false,
  };
}

export function renderOpResearchSummary(
  container,
  { opSlug, scopesResp, researchResp, errorMessage, onOpenEvidence, onCreateDraft },
) {
  if (!container) return;
  clear(container);

  const box = el('div', 'soft-box');
  const head = el('div', 'row-between');
  head.appendChild(el('b', '', '研究结论、属性覆盖与缺口'));
  const acts = el('div', 'toolbar-group');
  if (onOpenEvidence) {
    const bEv = el('button', 'btn-link', '查看证据 ›');
    bEv.type = 'button';
    bEv.addEventListener('click', () => onOpenEvidence(opSlug));
    acts.appendChild(bEv);
  }
  if (onCreateDraft) {
    const bDr = el('button', 'btn-link', '创建复核草稿');
    bDr.type = 'button';
    bDr.addEventListener('click', () =>
      onCreateDraft(
        opSlug,
        `请按 ascend-apex-probe 复核 ${opSlug} 当前已确认属性、未知缺口与冲突主张，仅生成只读复核草稿，不派发外部提交。`,
      ),
    );
    acts.appendChild(bDr);
  }
  head.appendChild(acts);
  box.appendChild(head);

  if (errorMessage) {
    box.appendChild(el('span', 'lbl', `研究索引暂不可用：${errorMessage}`));
    container.appendChild(box);
    return;
  }

  const scopes = Array.isArray(scopesResp?.scopes) ? scopesResp.scopes : [];
  if (!scopes.length || !researchResp) {
    box.appendChild(
      el(
        'span',
        'lbl',
        '当前算子暂无已登记的研究范围或身份未完整绑定；分母与身份不明时不展示覆盖百分比。',
      ),
    );
    container.appendChild(box);
    return;
  }

  const cov = summarizeAttributeCoverage(researchResp);
  const s = researchResp.summary || {};
  box.appendChild(
    el(
      'span',
      'lbl mono',
      `独立回执 ${s.distinct_receipts ?? 0} · 主张 ${s.distinct_claims ?? 0} · 未知 ${s.unknown ?? 0} · 冲突 ${s.conflicts ?? cov.conflicts}`,
    ),
  );
  box.appendChild(
    el(
      'span',
      'lbl',
      '按属性分列（分母未证实不计算整体百分比，单属性确认不代表整体样本还原）。',
    ),
  );

  if (!cov.attributes.length) {
    box.appendChild(el('span', 'lbl', '当前范围尚无逐属性主张条目。'));
  } else {
    const list = el('div', 'stack-list');
    for (const a of cov.attributes) {
      const row = el('div', 'row-between');
      row.appendChild(el('b', 'mono', a.attribute));
      const pills = el('div', 'toolbar-group');
      if (a.confirmed) pills.appendChild(tagEl(`已确认 ${a.confirmed}`, 'c-green'));
      if (a.range) pills.appendChild(tagEl(`范围 ${a.range}`, 'c-blue'));
      if (a.conditional) pills.appendChild(tagEl(`条件 ${a.conditional}`, 'c-purple'));
      if (a.unknown) pills.appendChild(tagEl(`未知 ${a.unknown}`, 'c-orange'));
      if (a.untested) pills.appendChild(tagEl(`未测 ${a.untested}`, 'c-muted'));
      if (a.conflict) pills.appendChild(tagEl(`冲突 ${a.conflict}`, 'c-red'));
      if (a.pending) pills.appendChild(tagEl(`待审 ${a.pending}`, 'c-muted'));
      row.appendChild(pills);
      list.appendChild(row);
    }
    box.appendChild(list);
  }
  container.appendChild(box);
}
