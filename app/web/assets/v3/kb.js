/* Knowledge directory, published entries, rule review and probe evidence. */

import {
  apiFetch,
  apiGetOptional,
  askConfirm,
  byId,
  clear,
  el,
  fmtNum,
  fmtRelativeAge,
  opOrder,
  showToast,
  state,
  svgEl,
  tagEl,
} from './api.js?v=13';
import { renderMarkdown } from '../markdown.js';
import {
  loadResearchPage,
  renderResearchDetail,
  renderResearchToolbar,
} from './research.js?v=13';

let stageUserPicked = false;
let kbRequest = 0;
const collapsedProbeOps = new Set();

const PENDING_CURATION_STATUSES = new Set([
  'pending_curate',
  'ready_review',
  'auto_submitted',
]);

const PROBE_KIND_LABELS = {
  shape_bisect: '二分探形状',
  cold_scalar: '冷热标量差',
  hidden_score: '隐藏分摸底',
  node_noise: '节点噪声校准',
  ab_verify: '平台 A/B 对照',
  custom: '自定义探针',
  xray_summary: 'X-Ray 自动归纳',
  analyst_summary: '分析师归纳',
  pre_main_review: '探针自动总结',
  general: '共享事实',
};

const researchTypes = {
  question: '问题', batch: '批次', request: '请求', evidence: '证据', observation: '观察',
  claim: '结论', relation: '关联', acceptance: '验收', experiment: '实验', decision: '决策',
  revision: '修订', rule: '规则', snapshot: '快照', calculation: '计算', prediction: '预测',
  feedback: '反馈', quarantine: '隔离记录',
};
const verdicts = {
  confirmed: '已确认', range: '范围结论', conditional: '有条件', unknown: '未判定', conflict: '有冲突',
};
const acceptanceLabels = {
  pending: '待验收', accepted: '已验收', partial: '部分验收', returned: '已退回',
  withdrawn: '已撤回', unverifiable: '无法核验',
};

function isXrayProbe(probeKind, targetSignature) {
  const kind = String(probeKind || '').trim().toLowerCase();
  if (kind === 'shape_bisect' || kind === 'node_noise') return true;
  const sig = String(targetSignature || '').trim().toLowerCase();
  return sig.startsWith('xray_') || sig.startsWith('xray:') || sig.includes('_100ms');
}

function probeStatusMeta(status) {
  const s = String(status || '').toLowerCase();
  if (s === 'completed') return { label: '已完成', cls: 'c-green' };
  if (s === 'running') return { label: '运行中', cls: 'c-blue' };
  if (s === 'reserved') return { label: '已预约', cls: 'c-orange' };
  if (s === 'failed') return { label: '失败', cls: 'c-red' };
  if (s === 'cancelled') return { label: '已取消', cls: 'c-muted' };
  return { label: status || '未知', cls: 'c-muted' };
}

function factCategoryMeta(fact) {
  if (fact?.status === 'pinned') return { label: '置顶事实', cls: 'c-purple' };
  const cat = String(fact?.category || '').trim().toLowerCase();
  if (cat === 'xray_summary') return { label: 'X-Ray 自动归纳', cls: 'c-blue' };
  if (cat === 'analyst_summary') return { label: '分析师归纳', cls: 'c-purple' };
  if (PROBE_KIND_LABELS[cat]) return { label: PROBE_KIND_LABELS[cat], cls: 'c-green' };
  return { label: '共享事实', cls: 'c-green' };
}

function kindLabel(kind) {
  const map = {
    GENERALIZE_CROSS_OP: '跨算子泛化',
    STRUCTURIZE_DRAFT: '结构化蒸馏',
    MERGE_DUPLICATES: '合并重复',
    SPLIT_CONFLICT_SCOPE: '冲突拆分',
    DEPRECATE_STALE: '失效降级',
  };
  return map[kind] || kind || '规则提案';
}

function ruleStateMeta(stateName) {
  const key = String(stateName || '').toUpperCase();
  const map = {
    AUTO_REJECTED: { label: '自动驳回', cls: 'c-red' },
    DEMOTED: { label: '已降级', cls: 'c-orange' },
    REVOKED: { label: '已撤销', cls: 'c-muted' },
    CANARY: { label: '灰度验证', cls: 'c-purple' },
    ACTIVE: { label: '生效中', cls: 'c-green' },
    NEEDS_REVIEW: { label: '待审提案', cls: 'c-blue' },
    CANDIDATE: { label: '候选提案', cls: 'c-blue' },
  };
  return map[key] || { label: stateName || '规则', cls: 'c-purple' };
}

function actionText(action) {
  const key = String(action || '').toUpperCase();
  if (key === 'DO') return '建议采用 (DO)';
  if (key === 'AVOID') return '建议规避 (AVOID)';
  return action || '通用策略';
}

function enforcementMeta(enforcement) {
  const key = String(enforcement || '').toLowerCase();
  const map = {
    hard_ban: { label: '铁律硬禁', cls: 'c-red' },
    protected_rule: { label: '核心铁律', cls: 'c-orange' },
    conditional_warn: { label: '负样本警示', cls: 'c-purple' },
    advice: { label: '正式知识', cls: 'c-green' },
  };
  return map[key] || { label: enforcement || '正式知识', cls: 'c-green' };
}

function categoryLabel(category) {
  const raw = String(category || '').trim();
  if (!raw) return '通用经验';
  const map = {
    hardware_laws: '硬件铁律',
    pitfall: '踩坑记录',
    optimization: '优化经验',
    probe: '探针结论',
    hardware: '硬件微架构',
    distilled_rule: '蒸馏规则',
    negative_blacklist: '负样本黑名单',
    iron_laws: '竞赛铁律',
    toolchain_rules: '工具链约束',
    profiling_rules: '性能分析规范',
    optimization_patterns: '优化模式',
  };
  if (map[raw]) return map[raw];
  if (raw.startsWith('family:')) return `算子族 · ${raw.slice(7)}`;
  return raw;
}

function formatConstraint(val) {
  if (val === null || val === undefined) return '';
  if (typeof val === 'string' || typeof val === 'number') return String(val).trim();
  if (Array.isArray(val)) return val.map(formatConstraint).filter(Boolean).join('/');
  if (typeof val === 'object') {
    if (val.exact !== undefined && val.exact !== null) return formatConstraint(val.exact);
    if (Array.isArray(val.in)) return val.in.map(formatConstraint).filter(Boolean).join('/');
    const bounds = [];
    if (val.min !== undefined && val.min !== null) bounds.push(`>=${formatConstraint(val.min)}`);
    if (val.gte !== undefined && val.gte !== null) bounds.push(`>=${formatConstraint(val.gte)}`);
    if (val.gt !== undefined && val.gt !== null) bounds.push(`>${formatConstraint(val.gt)}`);
    if (val.max !== undefined && val.max !== null) bounds.push(`<=${formatConstraint(val.max)}`);
    if (val.lte !== undefined && val.lte !== null) bounds.push(`<=${formatConstraint(val.lte)}`);
    if (val.lt !== undefined && val.lt !== null) bounds.push(`<${formatConstraint(val.lt)}`);
    if (bounds.length) return bounds.join(' ');
    try {
      return JSON.stringify(val);
    } catch {
      return '';
    }
  }
  return String(val);
}

function formatKbScope(scope) {
  if (!scope || typeof scope !== 'object') return '910B / CANN 9.1.0';
  const parts = [];
  const opVal = formatConstraint(scope.op_slug || scope.operator);
  if (opVal) parts.push(opVal);
  const famVal = formatConstraint(scope.family);
  if (famVal) parts.push(famVal);
  const socVal = formatConstraint(scope.soc);
  const archVal = formatConstraint(scope.arch);
  const cannVal = formatConstraint(scope.cann);
  const hw = [socVal, archVal, cannVal ? `CANN ${cannVal}` : ''].filter(Boolean);
  if (hw.length) parts.push(hw.join(' / '));
  return parts.join(' · ') || '全空间通用';
}

function readableTitle(title, category) {
  // Preserve custom titles. The generated fallback already has its slug in the metadata.
  const match = /^\[回流\] (.+) · distilled_rule$/.exec(title);
  if (!match) return title;
  const op = state.ops.find((o) => o.op_slug === match[1]);
  return `${op?.display_name || match[1]} · ${categoryLabel(category)}`;
}

function extractEntryTitle(entry) {
  const p = entry?.payload || {};
  const legacyId = String(p.legacy_id || '').trim();
  const aliases = Array.isArray(p.aliases) ? p.aliases.map((x) => String(x || '').trim()).filter(Boolean) : [];
  const descriptiveAlias = aliases.find((a) => a.toLowerCase() !== legacyId.toLowerCase());
  if (descriptiveAlias) return readableTitle(descriptiveAlias, p.category);
  if (p.title && String(p.title).trim()) return readableTitle(String(p.title).trim(), p.category);
  const stmt = String(p.claim?.statement || '').trim();
  if (stmt) {
    const first = stmt.split(/\s+—\s+|\n/)[0].trim();
    if (first) return first;
  }
  return legacyId || String(p.claim?.subject || entry?.entry_id || '已发布知识');
}

function formatRuleScope(scope) {
  if (!scope || typeof scope !== 'object') return '全空间通用';
  const collected = [];
  const pushItem = (v) => {
    if (Array.isArray(v)) {
      for (const x of v) pushItem(x);
      return;
    }
    const text = formatConstraint(v);
    if (text && !collected.includes(text)) collected.push(text);
  };
  pushItem(scope.op_slugs);
  pushItem(scope.op_slug);
  pushItem(scope.operator);
  return collected.length ? collected.join('、') : '全空间通用';
}

function currentProbesData() {
  if (
    state.kbProbeOp &&
    state.kbCache.probesByOp &&
    state.kbCache.probesByOp[state.kbProbeOp]
  ) {
    return state.kbCache.probesByOp[state.kbProbeOp];
  }
  return state.kbCache.probes || {};
}

async function ensureOpProbesLoaded(opSlug) {
  if (!opSlug) return;
  const request = kbRequest;
  const epoch = state.workspaceEpoch;
  if (!state.kbCache.probesByOp) state.kbCache.probesByOp = {};
  const res = await apiGetOptional(`/api/v1/probes?op_slug=${encodeURIComponent(opSlug)}`);
  if (epoch !== state.workspaceEpoch || request !== kbRequest) return;
  state.kbCache.probesByOp[opSlug] = res;
  if (state.kbStage === 'probes' && state.kbProbeOp === opSlug) {
    renderKbList();
  }
}

function collectStageRows(stage) {
  const skills = state.kbCache.skills || {};
  const rules = Array.isArray(skills.rules) ? skills.rules : [];
  const curation = Array.isArray(state.kbCache.curation) ? state.kbCache.curation : [];
  const entries = Array.isArray(state.kbCache.entries) ? state.kbCache.entries : [];
  const rows = [];

  if (stage === 'pending') {
    for (const c of curation) {
      const awaitingRelease = c.status === 'approved' && !c.draft_payload?.published_release;
      if (!awaitingRelease && !PENDING_CURATION_STATUSES.has(c.status)) continue;
      rows.push({
        key: `cur:${c.id}`,
        source: 'curator',
        id: c.id,
        kind: awaitingRelease ? '已批准 · 待发布' : kindLabel(c.curation_kind),
        tagCls: 'c-blue',
        title: readableTitle(c.title, c.draft_payload?.category) || c.draft_payload?.statement || '策划提案',
        op: c.op_slug || '全空间通用',
        status: c.status,
        raw: c,
      });
    }
    for (const r of rules) {
      if (!['NEEDS_REVIEW', 'CANDIDATE'].includes(String(r.state || '').toUpperCase())) continue;
      const sm = ruleStateMeta(r.state);
      rows.push({
        key: `skill:${r.rule_id}`,
        source: 'skill_review',
        id: r.rule_id,
        kind: sm.label,
        tagCls: sm.cls,
        title: r.trigger_text || r.rule_text || r.rule_id || '待审规则',
        op: formatRuleScope(r.scope),
        status: 'pending',
        raw: r,
      });
    }
  } else if (stage === 'canary') {
    for (const r of rules) {
      if (String(r.state || '').toUpperCase() !== 'CANARY') continue;
      rows.push({
        key: `can:${r.rule_id}`,
        source: 'rule',
        id: r.rule_id,
        kind: '灰度验证',
        tagCls: 'c-purple',
        title: r.trigger_text || r.rule_text || r.rule_id || '灰度规则',
        op: formatRuleScope(r.scope),
        status: 'canary',
        raw: r,
      });
    }
  } else if (stage === 'active') {
    for (const r of rules) {
      if (String(r.state || '').toUpperCase() !== 'ACTIVE') continue;
      const total = Number(r.win_count || 0) + Number(r.fail_count || 0);
      const wr = total > 0 ? Math.round((Number(r.win_count || 0) / total) * 100) : 0;
      rows.push({
        key: `act:${r.rule_id}`,
        source: 'rule',
        id: r.rule_id,
        kind: String(r.action || '').toUpperCase() === 'AVOID' ? '动态规避' : '动态规则',
        tagCls: 'c-green',
        title: r.trigger_text || r.rule_text || r.rule_id || '生效规则',
        op: total > 0 ? `胜率 ${wr}%` : formatRuleScope(r.scope),
        status: 'active',
        raw: r,
      });
    }
    for (const e of entries) {
      const em = enforcementMeta(e.enforcement);
      const p = e.payload || {};
      const code = p.legacy_id || p.claim?.subject || '';
      const meta = [code, e.grade].filter(Boolean).join(' · ');
      rows.push({
        key: `kb:${e.entry_id}`,
        source: 'kb_entry',
        id: e.entry_id,
        kind: em.label,
        tagCls: em.cls,
        title: extractEntryTitle(e),
        op: meta || categoryLabel(p.category),
        status: 'active',
        raw: e,
      });
    }
  } else if (stage === 'probes') {
    const rItems = Array.isArray(state.researchCache.data?.items)
      ? state.researchCache.data.items
      : [];
    const activeScope = state.researchCache.scopes[state.researchCache.scopeIdx]?.scope || null;
    for (const ri of rItems) {
      if (!ri) continue;
      rows.push({
        key: `res:${ri.id}`,
        source: 'research_entry',
        id: ri.id,
        opSlug: activeScope?.op_slug || '研究索引',
        isXray: false,
        kind: '研究' + (researchTypes[ri.kind] || ri.kind || '条目'),
        tagCls: ri.acceptance === 'accepted' ? 'c-green' : ri.conflicts?.length ? 'c-red' : 'c-purple',
        title: `${ri.subject || ri.id}${ri.attribute ? ` · ${ri.attribute}` : ''}`,
        op: [
          ri.grade && ri.grade !== 'UNKNOWN' ? ri.grade : '未分级',
          verdicts[ri.verdict] || ri.verdict || '未判定',
          acceptanceLabels[ri.acceptance] || ri.acceptance || '待验收',
        ].join(' · '),
        status: ri.acceptance || 'pending',
        raw: ri,
      });
    }
    const probesData = currentProbesData();
    const facts = Array.isArray(probesData.facts) ? probesData.facts : [];
    const records = Array.isArray(probesData.records) ? probesData.records : [];
    const activeFacts = facts
      .filter((f) => f && f.status !== 'deprecated')
      .slice()
      .sort((a, b) => {
        const pinA = a.status === 'pinned' ? 0 : a.category === 'xray_summary' ? 1 : 2;
        const pinB = b.status === 'pinned' ? 0 : b.category === 'xray_summary' ? 1 : 2;
        if (pinA !== pinB) return pinA - pinB;
        return (Date.parse(b.created_at || '') || 0) - (Date.parse(a.created_at || '') || 0);
      });
    for (const f of activeFacts) {
      const fm = factCategoryMeta(f);
      const isXray = f.category === 'xray_summary' || isXrayProbe('', f.target_signature);
      rows.push({
        key: `pf:${f.id}`,
        source: 'probe_fact',
        id: f.id,
        opSlug: f.op_slug || '未归类',
        isXray,
        kind: fm.label,
        tagCls: fm.cls,
        title: f.fact_text || f.target_signature || '探针事实',
        op: f.target_signature ? `${f.target_signature}` : fmtRelativeAge(f.created_at),
        status: f.status,
        raw: f,
      });
    }
    for (const r of records) {
      if (!r) continue;
      const isXray = isXrayProbe(r.probe_kind, r.target_signature);
      const stMeta = probeStatusMeta(r.status);
      const kindText = isXray
        ? 'X-Ray'
        : PROBE_KIND_LABELS[r.probe_kind] || r.probe_kind || '探针';
      const metricBits = [];
      if (r.score !== null && r.score !== undefined) metricBits.push(`分 ${fmtNum(r.score, 2)}`);
      if (r.est_hid !== null && r.est_hid !== undefined) metricBits.push(`隐 ${fmtNum(r.est_hid, 2)}`);
      if (r.is_noise_only) metricBits.push('纯噪声');
      if (!metricBits.length) metricBits.push(stMeta.label);
      rows.push({
        key: `pr:${r.id}`,
        source: 'probe_record',
        id: r.id,
        opSlug: r.op_slug || '未归类',
        isXray,
        kind: kindText,
        tagCls: r.is_noise_only ? 'c-muted' : isXray ? 'c-blue' : stMeta.cls,
        title: r.target_signature || r.conclusion || '探针记录',
        op: metricBits.join(' · '),
        status: r.status,
        raw: r,
      });
    }
  } else {
    for (const r of rules) {
      if (!['DEMOTED', 'AUTO_REJECTED', 'REVOKED'].includes(String(r.state || '').toUpperCase())) {
        continue;
      }
      const sm = ruleStateMeta(r.state);
      rows.push({
        key: `aud:${r.rule_id}`,
        source: 'audit',
        id: r.rule_id,
        kind: sm.label,
        tagCls: sm.cls,
        title: r.trigger_text || r.rule_text || r.rule_id || '审计记录',
        op: r.action ? `${String(r.action).toUpperCase()} · ${formatRuleScope(r.scope)}` : formatRuleScope(r.scope),
        status: 'audit',
        raw: r,
      });
    }
    for (const job of skills.pending_ab_jobs || []) {
      rows.push({
        key: `ab:${job.id}`,
        source: 'ab_job',
        id: job.id,
        kind: 'A/B 冲突仲裁',
        tagCls: 'c-purple',
        title: `评测任务 #${String(job.id || '').slice(0, 6)} (${job.status || 'queued'})`,
        op: job.step || '排队中',
        status: 'audit',
        raw: job,
      });
    }
  }
  return rows;
}

function selectStage(stage, clearSearch = false) {
  stageUserPicked = true;
  state.kbStage = stage;
  currentPage = 0;
  if (clearSearch) byId('kb-search').value = state.kbQuery = '';
  hideDetail();
  for (const button of document.querySelectorAll('#kb-stage-seg button')) {
    button.setAttribute('aria-pressed', button.dataset.stage === stage);
  }
}

function syncStageCounts() {
  for (const button of document.querySelectorAll('#kb-stage-seg button')) {
    const stage = button.dataset.stage;
    const current = stage === state.kbStage;
    const count = collectStageRows(stage).length;
    const incomplete = stageErrors(stage).length > 0;
    button.setAttribute('aria-pressed', current);
    button.querySelector('.library-count').textContent = incomplete ? (count ? count + '+' : '—') : count;
  }
}

function syncProbeOpFilter() {
  const sel = byId('kb-probe-op-filter');
  if (!sel) return;
  const isProbes = state.kbStage === 'probes';
  sel.hidden = !isProbes;
  if (!isProbes) return;

  const globalProbes = state.kbCache.probes || {};
  const counts = new Map();
  for (const f of Array.isArray(globalProbes.facts) ? globalProbes.facts : []) {
    if (!f || f.status === 'deprecated') continue;
    const slug = f.op_slug || '未归类';
    const cur = counts.get(slug) || { records: 0, facts: 0 };
    cur.facts += 1;
    counts.set(slug, cur);
  }
  for (const r of Array.isArray(globalProbes.records) ? globalProbes.records : []) {
    if (!r) continue;
    const slug = r.op_slug || '未归类';
    const cur = counts.get(slug) || { records: 0, facts: 0 };
    cur.records += 1;
    counts.set(slug, cur);
  }
  const researchOps = state.researchCache.scopes.map((s) => s.scope?.op_slug);
  for (const slug of [...researchOps, state.kbProbeOp]) {
    if (slug && !counts.has(slug)) counts.set(slug, { records: 0, facts: 0 });
  }
  const slugs = Array.from(counts.keys()).sort((a, b) => {
    const oa = opOrder(a);
    const ob = opOrder(b);
    return oa !== ob ? oa - ob : a.localeCompare(b);
  });

  clear(sel);
  const allOpt = el('option', '', '全部算子');
  allOpt.value = '';
  sel.appendChild(allOpt);
  for (const slug of slugs) {
    const c = counts.get(slug);
    const meta = [c.records ? `${c.records}探针` : '', c.facts ? `${c.facts}事实` : '']
      .filter(Boolean)
      .join('/');
    const opt = el('option', '', meta ? `${slug}（${meta}）` : slug);
    opt.value = slug;
    sel.appendChild(opt);
  }
  sel.value = state.kbProbeOp || '';
}

function collectItems() {
  const q = (state.kbQuery || '').trim().toLowerCase();
  let rows = collectStageRows(state.kbStage);
  if (state.kbStage === 'probes' && state.kbProbeOp) {
    rows = rows.filter((item) => (item.opSlug || '未归类') === state.kbProbeOp);
  }
  if (q) {
    rows = rows.filter((item) =>
      `${item.title} ${item.op} ${item.opSlug || ''} ${item.kind} ${JSON.stringify(item.raw)}`
        .toLowerCase()
        .includes(q),
    );
  }
  return rows;
}

function textOrJson(val) {
  if (val === null || val === undefined) return '';
  if (typeof val === 'string') return val.trim();
  try {
    return JSON.stringify(val, null, 2);
  } catch {
    return String(val);
  }
}

function buildSection(label, content, mode = 'text') {
  const sec = el('div', 'kb-section');
  sec.appendChild(el('div', 'kb-section-lbl', label));
  if (mode === 'code') {
    sec.appendChild(el('pre', 'code-snippet', content));
  } else if (mode === 'markdown') {
    sec.appendChild(renderMarkdown(content, { className: 'kb-prose md-rich' }));
  } else {
    sec.appendChild(el('div', 'kb-prose', content));
  }
  return sec;
}

function renderDetail(item) {
  const titleEl = byId('kb-detail-title');
  const kindEl = byId('kb-detail-kind');
  const body = byId('kb-detail-body');
  clear(body);

  if (!item) {
    titleEl.textContent = '知识与规则详情';
    kindEl.hidden = true;
    body.appendChild(el('div', 'empty', '当前分组暂无条目'));
    return;
  }

  titleEl.textContent = item.title;
  kindEl.textContent = item.kind;
  kindEl.className = `tag ${item.tagCls || 'c-purple'}`;
  kindEl.hidden = false;

  const raw = item.raw || {};
  if (item.source === 'curator') {
    const draft = raw.draft_payload || raw.draft_payload_json || {};
    const grid = el('div', 'two-col');
    const b1 = el('div', 'soft-box');
    b1.appendChild(el('span', 'lbl', '适用条件'));
    b1.appendChild(el('b', '', draft.when_to_apply || raw.summary || '通用优化场景'));
    const b2 = el('div', 'soft-box');
    b2.appendChild(el('span', 'lbl', '禁止边界'));
    b2.appendChild(el('b', '', draft.when_not_to_apply || '审批时可补充禁止边界'));
    grid.appendChild(b1);
    grid.appendChild(b2);
    body.appendChild(grid);

    if (draft.statement || raw.summary) {
      body.appendChild(el('p', '', draft.statement || raw.summary));
    }
    if (draft.code_fingerprint) {
      body.appendChild(
        el('pre', 'code-snippet', JSON.stringify(draft.code_fingerprint, null, 2)),
      );
    }

    if (state.isCaptain && PENDING_CURATION_STATUSES.has(raw.status)) {
      const foot = el('div', 'form-end');
      const btnNo = el('button', 'btn-soft', '驳回');
      btnNo.type = 'button';
      btnNo.addEventListener('click', async () => {
        try {
          await apiFetch(`/api/v1/kb/curation-queue/${encodeURIComponent(raw.id)}/dismiss`, {
            method: 'POST',
            body: JSON.stringify({ note: '工作台驳回' }),
          });
          showToast('已驳回策划提案');
          await loadKbView();
        } catch (err) {
          showToast(err.message);
        }
      });
      const btnOk = el('button', 'btn-primary', '批准提案');
      btnOk.type = 'button';
      btnOk.addEventListener('click', async () => {
        try {
          const result = await apiFetch(`/api/v1/kb/curation-queue/${encodeURIComponent(raw.id)}/approve`, {
            method: 'POST',
            body: JSON.stringify({ note: '工作台批准入治理流水线' }),
          });
          const release = result.draft_payload?.published_release;
          showToast(release ? `已批准并发布至 v${release}` : '已批准提案，等待发布');
          await loadKbView();
        } catch (err) {
          showToast(err.message);
        }
      });
      foot.appendChild(btnNo);
      foot.appendChild(btnOk);
      body.appendChild(foot);
    }
    return;
  }

  if (item.source === 'skill_review') {
    const box = el('div', 'soft-box');
    box.appendChild(el('span', 'lbl', '规则摘要'));
    box.appendChild(el('b', '', raw.rule_text || raw.trigger_text || ''));
    body.appendChild(box);
    if (state.isCaptain && raw.rule_id) {
      const foot = el('div', 'form-end');
      for (const [decision, label, cls] of [
        ['reject', '拒绝', 'btn-soft'],
        ['approve', '批准生效', 'btn-primary'],
      ]) {
        const b = el('button', cls, label);
        b.type = 'button';
        b.addEventListener('click', async () => {
          try {
            await apiFetch(`/api/v1/skills/rules/${encodeURIComponent(raw.rule_id)}/review`, {
              method: 'POST',
              body: JSON.stringify({ decision }),
            });
            showToast(decision === 'approve' ? '已批准该规则' : '已拒绝该规则');
            await loadKbView();
          } catch (err) {
            showToast(err.message);
          }
        });
        foot.appendChild(b);
      }
      body.appendChild(foot);
    }
    return;
  }

  if (item.source === 'kb_entry') {
    const p = raw.payload || {};
    const em = enforcementMeta(raw.enforcement);
    const grid = el('div', 'two-col');
    const m1 = el('div', 'soft-box');
    m1.appendChild(el('span', 'lbl', '分级与约束'));
    m1.appendChild(el('b', '', `${raw.grade || '未标注'} · ${em.label}`));
    const m2 = el('div', 'soft-box');
    m2.appendChild(el('span', 'lbl', '知识分类'));
    m2.appendChild(el('b', '', categoryLabel(p.category || p.claim?.predicate)));
    grid.appendChild(m1);
    grid.appendChild(m2);
    body.appendChild(grid);

    const stats = el('div', 'kb-stat-row');
    const s1 = el('div', 'soft-box');
    s1.appendChild(el('span', 'lbl', '知识编号'));
    s1.appendChild(el('b', 'mono', p.legacy_id || p.claim?.subject || '—'));
    const s2 = el('div', 'soft-box');
    s2.appendChild(el('span', 'lbl', '发布版本'));
    const relSeq = state.kbCache.releaseSeq || 0;
    s2.appendChild(el('b', 'mono', relSeq ? `v${relSeq} · rev ${raw.revision || 1}` : `rev ${raw.revision || 1}`));
    const s3 = el('div', 'soft-box');
    s3.appendChild(el('span', 'lbl', '关联证据'));
    s3.appendChild(el('b', 'mono', raw.evidence_count == null ? '—' : `${raw.evidence_count} 条`));
    stats.appendChild(s1);
    stats.appendChild(s2);
    stats.appendChild(s3);
    body.appendChild(stats);

    const statement = textOrJson(p.claim?.statement);
    if (statement) {
      body.prepend(buildSection('核心结论与实践', statement, 'markdown'));
    }
    const boundary = textOrJson(p.boundary);
    if (boundary) {
      body.appendChild(buildSection('适用与失效边界', boundary, typeof p.boundary === 'string' ? 'markdown' : 'code'));
    }
    const whenApply = textOrJson(p.when_to_apply);
    if (whenApply) {
      body.appendChild(buildSection('适用条件', whenApply, typeof p.when_to_apply === 'string' ? 'markdown' : 'code'));
    }
    const whenNot = textOrJson(p.when_not_to_apply);
    if (whenNot) {
      body.appendChild(buildSection('禁止边界', whenNot, typeof p.when_not_to_apply === 'string' ? 'markdown' : 'code'));
    }
    if (p.code_fingerprint) {
      body.appendChild(
        buildSection('代码指纹', JSON.stringify(p.code_fingerprint, null, 2), 'code'),
      );
    }
    body.appendChild(
      el('div', 'kb-id-line mono', `条目 ID：${raw.entry_id || '—'} · 适用域：${formatKbScope(p.scope)}`),
    );
    return;
  }

  if (item.source === 'research_entry') {
    renderResearchDetail(body, raw, {
      onTraceEntry: async (entryId) => {
        hideDetail();
        currentPage = 0;
        byId('kb-search').value = state.kbQuery = '';
        state.researchCache.view = 'evidence_trace';
        state.researchCache.entryId = entryId;
        state.researchCache.offset = 0;
        await refreshResearchForKb();
      },
    });
    return;
  }

  if (item.source === 'probe_fact') {
    const fm = factCategoryMeta(raw);
    const grid = el('div', 'two-col');
    const m1 = el('div', 'soft-box');
    m1.appendChild(el('span', 'lbl', '所属算子'));
    m1.appendChild(el('b', 'mono', raw.op_slug || '—'));
    const m2 = el('div', 'soft-box');
    m2.appendChild(el('span', 'lbl', '分类与状态（置顶仅影响排序，不提升证据等级）'));
    m2.appendChild(el('b', '', `${fm.label} · ${raw.confidence || 'medium'}`));
    grid.appendChild(m1);
    grid.appendChild(m2);
    body.appendChild(grid);

    body.appendChild(buildSection('共享事实正文', raw.fact_text || '—'));
    if (raw.target_signature) {
      body.appendChild(buildSection('关联探针签名', raw.target_signature, 'code'));
    }
    body.appendChild(
      el(
        'div',
        'kb-id-line mono',
        `来源：${raw.created_by || '—'} · 更新：${fmtRelativeAge(raw.updated_at || raw.created_at)} · ID：${raw.id || '—'}`,
      ),
    );
    if (state.isCaptain && raw.id) {
      const foot = el('div', 'form-end');
      const isPinned = raw.status === 'pinned';
      const pinBtn = el('button', 'btn-soft', isPinned ? '取消置顶' : '置顶事实');
      pinBtn.type = 'button';
      pinBtn.addEventListener('click', async () => {
        pinBtn.disabled = true;
        try {
          await apiFetch(`/api/v1/probes/facts/${encodeURIComponent(raw.id)}`, {
            method: 'PATCH',
            body: JSON.stringify({ status: isPinned ? 'verified' : 'pinned' }),
          });
          showToast(isPinned ? '已取消置顶' : '已置顶该探针事实');
          await loadKbView();
        } catch (err) {
          showToast(err.message);
          pinBtn.disabled = false;
        }
      });
      const depBtn = el('button', 'btn-danger', '作废');
      depBtn.type = 'button';
      depBtn.addEventListener('click', () => {
        askConfirm('作废探针事实', '确认将这条探针事实标记为作废？作废后将不再注入全队上下文。', async () => {
          await apiFetch(`/api/v1/probes/facts/${encodeURIComponent(raw.id)}`, {
            method: 'PATCH',
            body: JSON.stringify({ status: 'deprecated' }),
          });
          showToast('已作废该探针事实');
          state.kbSelectedKey = null;
          await loadKbView();
        });
      });
      foot.appendChild(pinBtn);
      foot.appendChild(depBtn);
      body.appendChild(foot);
    }
    return;
  }

  if (item.source === 'probe_record') {
    const stMeta = probeStatusMeta(raw.status);
    const grid = el('div', 'two-col');
    const m1 = el('div', 'soft-box');
    m1.appendChild(el('span', 'lbl', '所属算子'));
    m1.appendChild(el('b', 'mono', raw.op_slug || '—'));
    const m2 = el('div', 'soft-box');
    m2.appendChild(el('span', 'lbl', '状态与类型'));
    m2.appendChild(
      el(
        'b',
        '',
        `${stMeta.label} · ${item.isXray ? 'X-Ray 权重探针' : PROBE_KIND_LABELS[raw.probe_kind] || raw.probe_kind || '探针'}${raw.is_noise_only ? '（纯噪声）' : ''}`,
      ),
    );
    grid.appendChild(m1);
    grid.appendChild(m2);
    body.appendChild(grid);

    const stats = el('div', 'kb-stat-row');
    const s1 = el('div', 'soft-box');
    s1.appendChild(el('span', 'lbl', '探针得分'));
    s1.appendChild(el('b', 'mono', raw.score !== null && raw.score !== undefined ? fmtNum(raw.score, 2) : '—'));
    const s2 = el('div', 'soft-box');
    s2.appendChild(el('span', 'lbl', '隐藏估算 (est_hid)'));
    s2.appendChild(el('b', 'mono', raw.est_hid !== null && raw.est_hid !== undefined ? fmtNum(raw.est_hid, 2) : '—'));
    const s3 = el('div', 'soft-box');
    s3.appendChild(el('span', 'lbl', 'h/v · 节点噪声'));
    const hvTxt = raw.hv !== null && raw.hv !== undefined ? fmtNum(raw.hv, 3) : '—';
    const noiseTxt = raw.node_noise_tag || raw.node_speed_band || '';
    s3.appendChild(el('b', 'mono', noiseTxt ? `${hvTxt} · ${noiseTxt}` : hvTxt));
    stats.appendChild(s1);
    stats.appendChild(s2);
    stats.appendChild(s3);
    body.appendChild(stats);

    const rm = raw.raw_metrics || {};
    const extraBits = [];
    if (rm.vis_score !== null && rm.vis_score !== undefined) extraBits.push(`可见分 ${fmtNum(rm.vis_score, 2)}`);
    if (rm.local_proxy !== null && rm.local_proxy !== undefined) extraBits.push(`本地代理 ${fmtNum(rm.local_proxy, 4)}`);
    if (rm.w_bi_ratio !== null && rm.w_bi_ratio !== undefined) extraBits.push(`大桶带宽比 ${fmtNum(rm.w_bi_ratio, 3)}`);
    if (rm.baseline_score !== null && rm.baseline_score !== undefined) extraBits.push(`基线分 ${fmtNum(rm.baseline_score, 2)}`);
    if (rm.baseline_hv !== null && rm.baseline_hv !== undefined) extraBits.push(`基线 h/v ${fmtNum(rm.baseline_hv, 4)}`);
    if (rm.paired_delta_score !== null && rm.paired_delta_score !== undefined) {
      const ds = Number(rm.paired_delta_score);
      extraBits.push(`配对Δ分 ${ds >= 0 ? '+' : ''}${fmtNum(ds, 2)}`);
    }
    if (rm.paired_delta_hv !== null && rm.paired_delta_hv !== undefined) {
      const dh = Number(rm.paired_delta_hv);
      extraBits.push(`配对Δhv ${dh >= 0 ? '+' : ''}${fmtNum(dh, 4)}`);
    }
    if (rm.paired_node_id) extraBits.push(`配对节点 ${rm.paired_node_id}`);
    if (extraBits.length) {
      body.appendChild(buildSection('去噪与配对基线遥测', extraBits.join(' · '), 'code'));
    }

    body.appendChild(buildSection('目标防重签名', raw.target_signature || '—', 'code'));
    if (raw.conclusion) {
      body.appendChild(buildSection('结论摘要', raw.conclusion));
    }
    if (raw.hypothesis) {
      body.appendChild(buildSection('实验假设', raw.hypothesis));
    }
    const relatedFacts = (currentProbesData().facts || []).filter(
      (f) =>
        f &&
        f.status !== 'deprecated' &&
        f.op_slug === raw.op_slug &&
        ((raw.id && f.probe_record_id === raw.id) ||
          (raw.target_signature && f.target_signature === raw.target_signature)),
    );
    if (relatedFacts.length) {
      body.appendChild(
        buildSection(
          `关联共享事实 (${relatedFacts.length})`,
          relatedFacts.map((f) => `• ${f.fact_text}`).join('\n'),
        ),
      );
    }
    if (raw.vis_times) {
      body.appendChild(buildSection('可见点耗时 (vis_times)', textOrJson(raw.vis_times), 'code'));
    }
    const displayTime = raw.reported_at || raw.created_at;
    body.appendChild(
      el(
        'div',
        'kb-id-line mono',
        `回流：${fmtRelativeAge(displayTime)} · 提交人：${raw.author_name || '—'}${raw.submission_id ? ` · Sub ${raw.submission_id}` : ''} · ID：${raw.id || '—'}`,
      ),
    );
    return;
  }

  if (item.source === 'ab_job') {
    const grid = el('div', 'two-col');
    const m1 = el('div', 'soft-box');
    m1.appendChild(el('span', 'lbl', '任务状态'));
    m1.appendChild(el('b', 'mono', raw.status || 'queued'));
    const m2 = el('div', 'soft-box');
    m2.appendChild(el('span', 'lbl', '当前阶段'));
    m2.appendChild(el('b', '', raw.step || 'A/B 仲裁'));
    grid.appendChild(m1);
    grid.appendChild(m2);
    body.appendChild(grid);
    body.appendChild(buildSection('仲裁任务负载', JSON.stringify(raw.payload || raw, null, 2), 'code'));
    body.appendChild(el('div', 'kb-id-line mono', `任务 ID：${raw.id || '—'}`));
    return;
  }

  // Active / Canary / Audit rule detail
  const grid = el('div', 'two-col');
  const m1 = el('div', 'soft-box');
  m1.appendChild(el('span', 'lbl', '策略方向'));
  m1.appendChild(el('b', '', actionText(raw.action)));
  const m2 = el('div', 'soft-box');
  m2.appendChild(el('span', 'lbl', '适用范围'));
  m2.appendChild(el('b', '', formatRuleScope(raw.scope)));
  grid.appendChild(m1);
  grid.appendChild(m2);
  body.appendChild(grid);

  const stats = el('div', 'kb-stat-row');
  const s1 = el('div', 'soft-box');
  s1.appendChild(el('span', 'lbl', '证据 / 应用'));
  s1.appendChild(el('b', 'mono', `${raw.evidence_count || 0} 证据 · ${raw.applied_count || 0} 次`));
  const s2 = el('div', 'soft-box');
  s2.appendChild(el('span', 'lbl', '胜 / 负 / 反例'));
  s2.appendChild(el('b', 'mono', `${raw.win_count || 0} / ${raw.fail_count || 0} / ${raw.counterexample_count || 0}`));
  const s3 = el('div', 'soft-box');
  s3.appendChild(el('span', 'lbl', '效用评分'));
  s3.appendChild(el('b', 'mono', fmtNum(raw.utility_score ?? 0, 2)));
  stats.appendChild(s1);
  stats.appendChild(s2);
  stats.appendChild(s3);
  body.appendChild(stats);

  if (raw.trigger_text) {
    body.appendChild(buildSection('触发条件', raw.trigger_text));
  }
  if (raw.rule_text) {
    body.appendChild(buildSection(item.source === 'audit' ? '规则与审计正文' : '规则正文', raw.rule_text));
  }
  if (raw.scope?.rationale) {
    body.appendChild(buildSection('审计 / 提炼依据', raw.scope.rationale));
  }
  body.appendChild(
    el('div', 'kb-id-line mono', `规则标识：${raw.rule_id || raw.id || '—'}${raw.source_kind ? ` · 来源 ${raw.source_kind}` : ''}`),
  );
}

const stageTitles = {
  active: '生效知识',
  pending: '知识提案',
  canary: '灰度验证',
  probes: '探针与研究',
  audit: '审计记录',
};
const stageIcons = {
  active: 'book-open',
  pending: 'clipboard-list',
  canary: 'git-branch',
  probes: 'microscope',
  audit: 'shield-check',
};

const pageSize = 18;
let currentPage = 0;

function icon(symbol) {
  const svg = svgEl('svg', { class: 'ic', 'aria-hidden': 'true' });
  svg.append(svgEl('use', { href: '/manage/assets/apex-symbols.svg?v=2#' + symbol }));
  return svg;
}

function itemSummary(item) {
  const raw = item.raw;
  switch (item.source) {
    case 'kb_entry': {
      const p = raw.payload || {};
      return [p.claim?.statement, categoryLabel(p.category), formatKbScope(p.scope)];
    }
    case 'curator':
      return [raw.draft_payload?.statement, raw.summary, raw.draft_payload?.when_to_apply];
    case 'probe_record':
      return [raw.conclusion, raw.hypothesis, probeStatusMeta(raw.status).label];
    case 'probe_fact':
      return [raw.target_signature, item.opSlug];
    case 'research_entry':
      return [raw.reason, item.opSlug];
    case 'ab_job':
      return [raw.step, raw.status];
    default:
      return [raw.rule_text, formatRuleScope(raw.scope), actionText(raw.action)];
  }
}

function showDetail(item) {
  state.kbSelectedKey = item.key;
  renderDetail(item);
  const drawer = byId('kb-detail-drawer');
  drawer.hidden = false;
  drawer.querySelector('.scroll').scrollTop = 0;
}

function hideDetail() {
  byId('kb-detail-drawer').hidden = true;
  state.kbSelectedKey = null;
}

function buildKbItemButton(item) {
  const btn = el('button', 'kb-item library-item');
  btn.type = 'button';
  btn.setAttribute('aria-haspopup', 'dialog');
  btn.title = item.title;
  const tag = el('span', 'library-kind ' + item.tagCls);
  tag.append(icon(stageIcons[state.kbStage]), el('span', '', item.kind));
  const text = el('span', 'library-text');
  const summary = itemSummary(item).find((s) =>
    typeof s === 'string' && s.trim() && s.trim() !== item.title && s.trim() !== item.op,
  );
  text.append(el('strong', 'kb-item-title', item.title));
  if (summary) text.append(el('span', 'library-excerpt', summary));
  const meta = el('span', 'library-meta');
  if (item.op) meta.append(el('span', '', item.op));
  const evidence = item.raw.evidence_count;
  if (Number.isFinite(evidence)) meta.append(el('span', '', `${evidence} 条证据`));
  btn.append(tag, text, meta, icon('chevron-right'));
  btn.addEventListener('click', () => showDetail(item));
  return btn;
}

function stageErrors(stage) {
  const cache = state.kbCache;
  const errors = [];
  if (stage === 'probes') {
    if (cache.probesError) errors.push(cache.probesError);
    if (state.kbProbeOp && cache.probesByOp?.[state.kbProbeOp] === null) {
      errors.push('单题历史加载失败');
    }
    const rc = state.researchCache;
    if (rc.scopesError || (rc.error && (rc.view !== 'evidence_trace' || rc.entryId))) {
      errors.push('研究索引暂不可用');
    }
  } else {
    if (!cache.skills) errors.push('技能规则加载失败');
    if (stage === 'pending' && cache.curationError) errors.push('提案加载失败');
    if (stage === 'active' && cache.entriesError) errors.push('已发布知识加载失败');
  }
  return errors;
}

function action(label, handler) {
  const btn = el('button', 'btn-soft', label);
  btn.type = 'button';
  btn.addEventListener('click', handler);
  return btn;
}

function emptyCatalog() {
  const box = el('div', 'paper library-empty');
  const query = state.kbQuery.trim();
  const filtered = query || (state.kbStage === 'probes' && state.kbProbeOp);
  const stage = state.kbStage;
  box.append(icon(filtered ? 'search' : stageIcons[stage]));
  if (filtered) {
    box.append(
      el('strong', '', '没有匹配的条目'),
      el('p', '', '试试其他关键词，或清除筛选查看当前目录。'),
      action('清除筛选', () => {
        byId('kb-search').value = state.kbQuery = '';
        if (stage === 'probes') state.kbProbeOp = '';
        currentPage = 0;
        renderKbList();
      }),
    );
    return box;
  }
  const headings = {
    pending: '暂无待处理提案',
    active: '暂无生效知识',
    canary: '暂无灰度验证中的规则',
    probes: '暂无探针记录或共享事实',
    audit: '暂无审计记录',
  };
  box.append(el('strong', '', headings[stage]));
  if (stage === 'active' && !byId('btn-kb-propose').hidden && state.ops.length) {
    box.append(
      el('p', '', '把实测结论、适用条件和已知限制整理成团队知识。'),
      action('提交知识', () => byId('btn-kb-propose').click()),
    );
  } else if (stage === 'probes') {
    const link = el('a', 'btn-soft', '查看算力与流水');
    link.href = '#compute';
    box.append(link);
  } else if (stage !== 'active') {
    box.append(action('浏览生效知识', () => byId('kb-stage-seg').querySelector('[data-stage="active"]').click()));
  } else {
    box.append(action('刷新目录', () => loadKbView()));
  }
  return box;
}

function renderProbeGroups(list, items) {
  const groups = new Map();
  for (const item of items) {
    const slug = item.opSlug || '未归类';
    if (!groups.has(slug)) groups.set(slug, []);
    groups.get(slug).push(item);
  }
  const sortedSlugs = [...groups.keys()].sort((a, b) => opOrder(a) - opOrder(b) || a.localeCompare(b));
  for (const slug of sortedSlugs) {
    const group = groups.get(slug);
    const counts = [
      ['研究', group.filter((x) => x.source === 'research_entry').length],
      ['探针', group.filter((x) => x.source === 'probe_record').length],
      ['事实', group.filter((x) => x.source === 'probe_fact').length],
      ['X-Ray', group.filter((x) => x.source === 'probe_record' && x.isXray).length],
    ];
    const head = el('button', 'kb-group-head');
    head.type = 'button';
    head.append(icon('chevron-down'), el('strong', '', slug));
    for (const [label, count] of counts) {
      if (count) head.append(el('span', '', count + ' ' + label));
    }
    const groupBody = el('div', 'library-items');
    groupBody.hidden = !state.kbQuery.trim() && collapsedProbeOps.has(slug);
    head.setAttribute('aria-expanded', !groupBody.hidden);
    head.addEventListener('click', () => {
      groupBody.hidden = !groupBody.hidden;
      head.setAttribute('aria-expanded', !groupBody.hidden);
      if (groupBody.hidden) collapsedProbeOps.add(slug);
      else collapsedProbeOps.delete(slug);
    });
    for (const item of group) groupBody.append(buildKbItemButton(item));
    list.append(head, groupBody);
  }
}

function renderKbList() {
  syncStageCounts();
  syncProbeOpFilter();
  const list = byId('kb-list');
  const stage = state.kbStage;
  const errors = stageErrors(stage);
  const items = collectItems();
  clear(list);
  byId('kb-catalog-label').textContent = stageTitles[stage];
  byId('kb-results').textContent = errors.length
    ? (items.length ? `已加载 ${items.length} 条` : '加载不完整')
    : `${items.length} 条`;
  byId('kb-pager').hidden = true;
  if (errors.length) {
    const banner = el('div', 'library-error');
    banner.setAttribute('role', 'alert');
    banner.append(el('span', '', errors.join('，')), action('重新加载', () => loadKbView()));
    list.append(banner);
  }
  if (!byId('kb-detail-drawer').hidden) {
    const selected = items.find((item) => item.key === state.kbSelectedKey);
    if (selected) renderDetail(selected);
    else hideDetail();
  }
  if (!items.length) {
    if (!errors.length) list.append(emptyCatalog());
    return;
  }
  if (stage === 'probes' && !state.kbProbeOp) {
    if ((state.kbCache.probes?.records?.length || 0) >= 80) {
      list.append(el('div', 'kb-id-line', '已显示最近 80 条探针记录，可按算子筛选查看更多。'));
    }
    renderProbeGroups(list, items);
    return;
  }

  const lastPage = Math.ceil(items.length / pageSize) - 1;
  currentPage = Math.max(0, Math.min(currentPage, lastPage));
  const start = currentPage * pageSize;
  const content = el('div', 'library-items');
  for (const item of items.slice(start, start + pageSize)) content.append(buildKbItemButton(item));
  list.append(content);
  byId('kb-pager').hidden = lastPage === 0;
  byId('kb-page').textContent = `${currentPage + 1} / ${lastPage + 1}`;
  byId('kb-prev-page').disabled = currentPage === 0;
  byId('kb-next-page').disabled = currentPage === lastPage;
}

async function fetchAllPublishedKbEntries(request, epoch) {
  const pageSize = 1000;
  let offset = 0;
  let releaseSeq;
  let invalidationEpoch;
  const all = [];
  while (request === kbRequest && epoch === state.workspaceEpoch) {
    const res = await apiGetOptional(`/api/v1/kb/entries?offset=${offset}&limit=${pageSize}`);
    if (!Array.isArray(res?.items) || res.offset !== offset) return null;
    // Never combine pages from two releases or display a partial release as complete.
    if (offset && (res.release_seq !== releaseSeq || res.invalidation_epoch !== invalidationEpoch)) return null;
    releaseSeq = res.release_seq;
    invalidationEpoch = res.invalidation_epoch;
    all.push(...res.items);
    if (!res.has_more) {
      return all.length === res.total ? { releaseSeq, total: res.total, items: all } : null;
    }
    if (!res.items.length || all.length >= res.total) return null;
    offset += res.items.length;
  }
  return null;
}

let researchRequest = 0;

async function refreshResearchForKb() {
  const request = ++researchRequest;
  const epoch = state.workspaceEpoch;
  const tb = byId('kb-research-toolbar');
  if (tb) tb.hidden = state.kbStage !== 'probes';
  if (state.kbStage !== 'probes') return;
  const scopes = state.researchCache.scopes || [];
  if (state.researchCache.scopesError) {
    state.researchCache.data = null;
    state.researchCache.entryId = null;
    clear(tb);
    const errBox = el('div', 'soft-box');
    errBox.appendChild(el('b', '', '研究索引十视图加载失败'));
    errBox.appendChild(el('span', 'lbl', state.researchCache.scopesError));
    tb.appendChild(errBox);
    renderKbList();
    return;
  }
  if (!scopes.length) {
    state.researchCache.data = null;
    state.researchCache.error = null;
    state.researchCache.entryId = null;
    renderResearchToolbar(tb, {
      scopes: [],
      selectedIdx: 0,
      view: state.researchCache.view,
      role: state.researchCache.role,
      offset: 0,
      total: 0,
      limit: state.researchCache.limit,
      onChange: () => {},
    });
    renderKbList();
    return;
  }
  const idx = Math.min(state.researchCache.scopeIdx, scopes.length - 1);
  state.researchCache.scopeIdx = Math.max(0, idx);
  const scope = scopes[state.researchCache.scopeIdx].scope;
  const cache = state.researchCache;
  const page = await loadResearchPage({
    scope,
    view: cache.view,
    role: cache.role,
    level: 2,
    entryId: cache.view === 'evidence_trace' ? cache.entryId : null,
    offset: cache.offset,
    limit: cache.limit,
  });
  if (epoch !== state.workspaceEpoch || request !== researchRequest) return;
  Object.assign(cache, page);
  if (cache.error && state.kbSelectedKey?.startsWith('res:')) state.kbSelectedKey = null;
  renderResearchToolbar(tb, {
    scopes,
    selectedIdx: state.researchCache.scopeIdx,
    view: state.researchCache.view,
    role: state.researchCache.role,
    offset: state.researchCache.offset,
    total: Number(state.researchCache.data?.total || 0),
    error: cache.error,
    limit: state.researchCache.limit,
    onChange: async (patch) => {
      currentPage = 0;
      if (patch.scopeIdx !== undefined) {
        cache.scopeIdx = patch.scopeIdx;
        cache.entryId = null;
        if (cache.view === 'evidence_trace') cache.view = 'operator_overview';
        if (state.kbProbeOp && scopes[patch.scopeIdx]?.scope?.op_slug !== state.kbProbeOp) {
          state.kbProbeOp = '';
        }
        if (state.kbSelectedKey?.startsWith('res:')) state.kbSelectedKey = null;
      }
      if (patch.view !== undefined) {
        cache.view = patch.view;
        cache.entryId = patch.view === 'evidence_trace' && state.kbSelectedKey?.startsWith('res:')
          ? state.kbSelectedKey.slice(4) : null;
      }
      if (patch.role !== undefined) state.researchCache.role = patch.role;
      if (patch.offset !== undefined) state.researchCache.offset = patch.offset;
      await refreshResearchForKb();
    },
  });
  renderKbList();
}

export async function loadKbView(opts = {}) {
  const request = ++kbRequest;
  const epoch = state.workspaceEpoch;
  if (opts.stage) selectStage(opts.stage, true);
  if (opts.opSlug !== undefined && opts.opSlug !== state.kbProbeOp) {
    state.kbProbeOp = opts.opSlug || '';
    state.researchCache.offset = 0;
    state.researchCache.entryId = null;
    state.researchCache.data = null;
    if (state.researchCache.view === 'evidence_trace') state.researchCache.view = 'operator_overview';
  }
  byId('btn-kb-scan').hidden = !state.isCaptain;
  byId('btn-kb-propose').hidden = state.activeWorkspace?.role === 'reader';
  if (state.activeWorkspace?.role === 'reader') byId('kb-propose-drawer').hidden = true;
  if (byId('btn-kb-llm-propose')) byId('btn-kb-llm-propose').hidden = !state.isCaptain;
  byId('btn-kb-evolve').hidden = !state.isCaptain;
  byId('btn-kb-rollback').hidden = !state.isCaptain;
  const propOpSel = byId('kb-prop-op');
  if (propOpSel) {
    const prevOp = propOpSel.value;
    clear(propOpSel);
    for (const op of state.ops || []) {
      const o = el('option', '', op.op_slug);
      o.value = op.op_slug;
      propOpSel.appendChild(o);
    }
    if (prevOp) propOpSel.value = prevOp;
  }

  const [cur, skills, kbRes, probesRes, scopesRes] = await Promise.all([
    apiGetOptional('/api/v1/kb/curation-queue?limit=80'),
    apiGetOptional('/api/v1/skills/status'),
    fetchAllPublishedKbEntries(request, epoch),
    apiGetOptional('/api/v1/probes'),
    apiGetOptional('/api/v1/probes/research/scopes'),
  ]);
  if (epoch !== state.workspaceEpoch || request !== kbRequest) return;
  state.kbCache.curation = Array.isArray(cur?.items) ? cur.items : [];
  state.kbCache.curationError = !cur;
  state.kbCache.skills = skills;
  state.kbCache.entries = kbRes?.items || [];
  state.kbCache.entriesTotal = kbRes?.total;
  state.kbCache.releaseSeq = kbRes?.releaseSeq;
  state.kbCache.entriesError = !kbRes;
  state.kbCache.probes = probesRes;
  state.kbCache.probesError = probesRes ? null : '探针池加载失败';
  state.kbCache.probesByOp = {};
  if (!Array.isArray(scopesRes?.scopes)) {
    state.researchCache.scopesError = '研究范围暂不可用，请重试。';
    state.researchCache.scopes = [];
  } else {
    state.researchCache.scopesError = null;
    state.researchCache.scopes = scopesRes.scopes;
    if (state.kbProbeOp) {
      const matchIdx = scopesRes.scopes.findIndex((s) => s.scope?.op_slug === state.kbProbeOp);
      if (matchIdx >= 0) state.researchCache.scopeIdx = matchIdx;
    }
  }
  if (state.kbProbeOp) {
    const slug = state.kbProbeOp;
    const opRes = await apiGetOptional(`/api/v1/probes?op_slug=${encodeURIComponent(slug)}`);
    if (epoch !== state.workspaceEpoch || request !== kbRequest) return;
    state.kbCache.probesByOp[slug] = opRes;
  }

  const pendingCur = state.kbCache.curation.filter((c) => PENDING_CURATION_STATUSES.has(c.status)).length;
  const pendingSkill = (Array.isArray(skills?.rules) ? skills.rules : []).filter((r) =>
    ['NEEDS_REVIEW', 'CANDIDATE'].includes(String(r.state || '').toUpperCase()),
  ).length;
  const pendingTotal = pendingCur + pendingSkill;
  const badge = byId('nav-kb-count');
  badge.textContent = String(pendingTotal);
  badge.hidden = pendingTotal <= 0;

  if (!stageUserPicked && state.kbStage === 'pending' && pendingTotal === 0 && collectStageRows('active').length > 0) {
    state.kbStage = 'active';
  }
  await refreshResearchForKb();
  if (state.kbStage !== 'probes') renderKbList();
}

function initLibraryControls() {
  const menu = byId('kb-actions');
  const trigger = byId('btn-kb-more');
  function setMenu(open) {
    menu.hidden = !open;
    trigger.setAttribute('aria-expanded', open);
  }
  trigger.addEventListener('click', () => setMenu(menu.hidden));
  document.addEventListener('click', (event) => {
    if (!menu.hidden && !trigger.contains(event.target)) setMenu(false);
  });
  document.addEventListener('focusin', (event) => {
    if (!menu.hidden && !trigger.parentElement.contains(event.target)) setMenu(false);
  });
  trigger.parentElement.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && !menu.hidden) {
      setMenu(false);
      trigger.focus();
    }
  });

  for (const button of document.querySelectorAll('#kb-layout button')) {
    button.addEventListener('click', () => {
      byId('kb-list').dataset.layout = button.dataset.layout;
      for (const option of document.querySelectorAll('#kb-layout button')) {
        option.setAttribute('aria-pressed', option === button);
      }
    });
  }
  for (const [id, step] of [['kb-prev-page', -1], ['kb-next-page', 1]]) {
    byId(id).addEventListener('click', () => {
      currentPage += step;
      renderKbList();
      byId('kb-catalog-label').scrollIntoView({ block: 'start' });
      byId('kb-list').querySelector('.library-item')?.focus({ preventScroll: true });
    });
  }
  const proposal = byId('kb-propose-drawer');
  function hideProposal() {
    proposal.hidden = true;
  }
  for (const [drawer, dismiss] of [[byId('kb-detail-drawer'), hideDetail], [proposal, hideProposal]]) {
    drawer.querySelector('[id^="btn-close-"]').addEventListener('click', dismiss);
    drawer.addEventListener('click', (event) => {
      if (event.target === drawer) dismiss();
    });
  }
  byId('btn-kb-propose').addEventListener('click', () => {
    if (!state.ops.length) {
      showToast('当前没有可选算子，请先刷新战队总览');
      return;
    }
    proposal.hidden = false;
    proposal.querySelector('.scroll').scrollTop = 0;
  });
  byId('btn-kb-prop-cancel').addEventListener('click', hideProposal);
}

export function initKb() {
  initLibraryControls();
  document.querySelectorAll('#kb-stage-seg button').forEach((b) => {
    b.addEventListener('click', () => {
      if (state.kbStage === b.dataset.stage) return;
      selectStage(b.dataset.stage);
      renderKbList();
      refreshResearchForKb();
    });
  });

  byId('kb-probe-op-filter').addEventListener('change', (e) => {
    state.kbProbeOp = e.target.value || '';
    currentPage = 0;
    hideDetail();
    renderKbList();
    if (state.kbProbeOp) {
      ensureOpProbesLoaded(state.kbProbeOp);
      const cache = state.researchCache;
      const idx = cache.scopes.findIndex((s) => s.scope?.op_slug === state.kbProbeOp);
      if (idx >= 0 && idx !== cache.scopeIdx) {
        cache.scopeIdx = idx;
        cache.offset = 0;
        cache.entryId = null;
        cache.data = null;
        if (cache.view === 'evidence_trace') cache.view = 'operator_overview';
        refreshResearchForKb();
      }
    }
  });

  byId('kb-search').addEventListener('input', (e) => {
    state.kbQuery = e.target.value;
    currentPage = 0;
    renderKbList();
  });

  byId('kb-propose-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const form = byId('kb-propose-form');
    const subBtn = form?.querySelector('button[type="submit"]');
    const opSlug = byId('kb-prop-op')?.value;
    const stmt = byId('kb-prop-stmt')?.value.trim();
    if (!opSlug || !stmt) return;
    const tags = (byId('kb-prop-tags')?.value || '')
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean);
    if (subBtn) subBtn.disabled = true;
    try {
      const res = await apiFetch('/api/v1/kb/curation-propose', {
        method: 'POST',
        body: JSON.stringify({
          op_slug: opSlug,
          category: byId('kb-prop-cat')?.value || 'optimization',
          effect: byId('kb-prop-effect')?.value || 'improvement',
          statement: stmt,
          when_to_apply: byId('kb-prop-when')?.value.trim() || '',
          when_not_to_apply: byId('kb-prop-when-not')?.value.trim() || '',
          mechanism_tags: tags.length ? tags : null,
        }),
      });
      form.reset();
      byId('kb-propose-drawer').hidden = true;
      const relSeq = res?.draft_payload?.published_release;
      selectStage(relSeq ? 'active' : 'pending', true);
      const blockedReason = res?.draft_payload?.auto_publish_block_reason;
      if (relSeq) showToast(`知识已发布（v${relSeq}）`);
      else if (res?.status === 'approved') showToast('提案已批准，等待发布');
      else if (blockedReason === 'PROTECTED_RULE') showToast('命中受保护铁律，已进入待审队列');
      else showToast('已提交至知识整理队列');
      await loadKbView();
    } catch (err) {
      showToast(err.message);
    } finally {
      if (subBtn) subBtn.disabled = false;
    }
  });

  byId('btn-kb-scan').addEventListener('click', async () => {
    try {
      const res = await apiFetch('/api/v1/kb/curation-runs', { method: 'POST', body: JSON.stringify({}) });
      const pubCnt = (res?.items || []).filter((item) => item.draft_payload?.published_release).length;
      const createdCnt = Number(res?.created_count || 0);
      showToast(
        pubCnt > 0
          ? `扫描完成，已自动发布 ${pubCnt} 条知识`
          : createdCnt > 0
            ? `扫描完成，新增 ${createdCnt} 条知识提案`
            : '全空间扫描完成，暂无新增条目',
      );
      await loadKbView();
    } catch (err) {
      showToast(err.message);
    }
  });

  byId('btn-kb-llm-propose')?.addEventListener('click', async () => {
    const btn = byId('btn-kb-llm-propose');
    if (!btn) return;
    btn.disabled = true;
    const label = btn.querySelector('span');
    const oldText = label.textContent;
    label.textContent = 'AI 提炼中…';
    try {
      const res = await apiFetch('/api/v1/skills/llm-propose?max_rules=3', {
        method: 'POST',
      });
      const cnt = Number(res?.proposed_count ?? (res?.rules || []).length ?? 0);
      const activeCnt = Number(res?.auto_activated_count || 0);
      const abCnt = Number(res?.conflicts_queued_count || 0);
      const relSeq = res?.release_seq;
      if (activeCnt > 0) {
        const suffix = abCnt > 0 ? `，${abCnt} 条冲突已入队 A/B 仲裁` : '';
        showToast(
          `AI 已提炼 ${cnt} 条规则，${activeCnt} 条已自动生效${relSeq ? `（v${relSeq}）` : ''}${suffix}`,
        );
        selectStage('active', true);
      } else if (cnt > 0) {
        showToast(`AI 已提炼 ${cnt} 条规则（存在冲突或待审，已入队列）`);
        selectStage('pending', true);
      } else {
        showToast(res?.summary || '暂无可提炼的新规则');
      }
      await loadKbView();
    } catch (err) {
      showToast(String(err.message).includes('EXTERNAL_GATE_DISABLED')
        ? '当前空间已暂停外部模型调用，未生成新规则。'
        : err.message);
    } finally {
      btn.disabled = false;
      label.textContent = oldText;
    }
  });

  byId('btn-kb-evolve').addEventListener('click', async () => {
    try {
      await apiFetch('/api/v1/skills/evolve', { method: 'POST' });
      showToast('已触发 Skill 演化');
      await loadKbView();
    } catch (err) {
      showToast(err.message);
    }
  });

  byId('btn-kb-rollback').addEventListener('click', () => {
    const seq = state.kbCache.skills?.current_release?.release_seq;
    if (!seq || seq <= 1) {
      showToast('当前没有可回滚的历史版本');
      return;
    }
    askConfirm('紧急回滚 Skill', `确定回滚到动态规则 v${seq - 1} 吗？`, async () => {
      await apiFetch(`/api/v1/skills/releases/${seq - 1}/rollback`, { method: 'POST' });
      showToast(`已回滚至 v${seq - 1}`);
      await loadKbView();
    });
  });
}
