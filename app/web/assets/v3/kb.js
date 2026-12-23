/* View 3: Knowledge Flywheel (L3 KB Curator Queue + Skill Canary/Active/Audit Rules) */

import {
  apiFetch,
  apiGetOptional,
  askConfirm,
  byId,
  clear,
  el,
  fmtNum,
  showToast,
  state,
  tagEl,
} from './api.js';
import { renderMarkdown } from '../markdown.js';

let stageUserPicked = false;

const PENDING_CURATION_STATUSES = new Set([
  'pending_curate',
  'ready_review',
  'auto_submitted',
]);

const STAGE_LABELS = {
  pending: '待审',
  canary: '灰度',
  active: '生效',
  audit: '审计',
};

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

function extractEntryTitle(entry) {
  const p = entry?.payload || {};
  const legacyId = String(p.legacy_id || '').trim();
  const aliases = Array.isArray(p.aliases) ? p.aliases.map((x) => String(x || '').trim()).filter(Boolean) : [];
  const descriptiveAlias = aliases.find((a) => a.toLowerCase() !== legacyId.toLowerCase());
  if (descriptiveAlias) return descriptiveAlias;
  if (p.title && String(p.title).trim()) return String(p.title).trim();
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

function collectStageRows(stage) {
  const skills = state.kbCache.skills || {};
  const rules = Array.isArray(skills.rules) ? skills.rules : [];
  const curation = Array.isArray(state.kbCache.curation) ? state.kbCache.curation : [];
  const entries = Array.isArray(state.kbCache.entries) ? state.kbCache.entries : [];
  const rows = [];

  if (stage === 'pending') {
    for (const c of curation) {
      if (!PENDING_CURATION_STATUSES.has(c.status)) continue;
      rows.push({
        key: `cur:${c.id}`,
        source: 'curator',
        id: c.id,
        kind: kindLabel(c.curation_kind),
        tagCls: 'c-blue',
        title: c.title || c.draft_payload?.statement || '策划提案',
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

function syncStageCounts() {
  document.querySelectorAll('#kb-stage-seg button').forEach((b) => {
    const stage = b.dataset.stage;
    const base = STAGE_LABELS[stage] || stage;
    const n = collectStageRows(stage).length;
    b.textContent = n > 0 ? `${base} ${n}` : base;
  });
}

function collectItems() {
  const q = (state.kbQuery || '').trim().toLowerCase();
  let rows = collectStageRows(state.kbStage);
  if (q) {
    rows = rows.filter((item) =>
      `${item.title} ${item.op} ${item.kind} ${JSON.stringify(item.raw)}`.toLowerCase().includes(q),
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
      const btnOk = el('button', 'btn-primary', '批准入库');
      btnOk.type = 'button';
      btnOk.addEventListener('click', async () => {
        try {
          await apiFetch(`/api/v1/kb/curation-queue/${encodeURIComponent(raw.id)}/approve`, {
            method: 'POST',
            body: JSON.stringify({ note: '工作台批准入治理流水线' }),
          });
          showToast('已批准并写入治理提案');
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
    m1.appendChild(el('b', '', `${raw.grade || 'L1'} · ${em.label}`));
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
    s3.appendChild(el('b', 'mono', `${raw.evidence_count || 0} 条`));
    stats.appendChild(s1);
    stats.appendChild(s2);
    stats.appendChild(s3);
    body.appendChild(stats);

    const statement = textOrJson(p.claim?.statement);
    if (statement) {
      body.appendChild(buildSection('核心结论与实践', statement, 'markdown'));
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

function renderKbList() {
  syncStageCounts();
  const list = byId('kb-list');
  clear(list);
  const items = collectItems();
  if (!items.length) {
    list.appendChild(el('div', 'empty', '暂无匹配条目'));
    renderDetail(null);
    return;
  }
  let selected = items.find((x) => x.key === state.kbSelectedKey) || items[0];
  state.kbSelectedKey = selected.key;

  for (const item of items) {
    const b = el('button', `kb-item${item.key === selected.key ? ' selected' : ''}`);
    b.type = 'button';
    const top = el('div', 'kb-item-top');
    top.appendChild(tagEl(item.kind, item.tagCls || 'c-purple'));
    if (item.op) top.appendChild(el('span', 'kb-item-meta', item.op));
    b.appendChild(top);
    b.appendChild(el('span', 'kb-item-title', item.title));
    b.addEventListener('click', () => {
      state.kbSelectedKey = item.key;
      renderKbList();
    });
    list.appendChild(b);
  }
  renderDetail(selected);
}

async function fetchAllPublishedKbEntries() {
  const pageSize = 1000;
  let offset = 0;
  let releaseSeq = 0;
  let total = 0;
  const all = [];
  for (let page = 0; page < 10; page += 1) {
    const res = await apiGetOptional(`/api/v1/kb/entries?offset=${offset}&limit=${pageSize}`);
    if (!res || !Array.isArray(res.items)) break;
    releaseSeq = Number(res.release_seq || releaseSeq);
    total = Number(res.total ?? all.length + res.items.length);
    all.push(...res.items);
    if (!res.has_more || res.items.length === 0) break;
    offset += res.items.length;
  }
  return { releaseSeq, total: Math.max(total, all.length), items: all };
}

export async function loadKbView() {
  byId('btn-kb-scan').hidden = !state.isCaptain;
  byId('btn-kb-evolve').hidden = !state.isCaptain;
  byId('btn-kb-rollback').hidden = !state.isCaptain;

  const [cur, skills, kbRes] = await Promise.all([
    apiGetOptional('/api/v1/kb/curation-queue?limit=80'),
    apiGetOptional('/api/v1/skills/status'),
    fetchAllPublishedKbEntries(),
  ]);
  state.kbCache.curation = Array.isArray(cur?.items) ? cur.items : [];
  state.kbCache.skills = skills || {};
  state.kbCache.entries = kbRes.items;
  state.kbCache.entriesTotal = kbRes.total;
  state.kbCache.releaseSeq = kbRes.releaseSeq;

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
    document.querySelectorAll('#kb-stage-seg button').forEach((x) => {
      x.classList.toggle('active', x.dataset.stage === 'active');
    });
  }

  renderKbList();
}

export function initKb() {
  document.querySelectorAll('#kb-stage-seg button').forEach((b) => {
    b.addEventListener('click', () => {
      stageUserPicked = true;
      state.kbStage = b.dataset.stage;
      state.kbSelectedKey = null;
      document.querySelectorAll('#kb-stage-seg button').forEach((x) => x.classList.toggle('active', x === b));
      renderKbList();
    });
  });

  byId('kb-search').addEventListener('input', (e) => {
    state.kbQuery = e.target.value;
    renderKbList();
  });

  byId('btn-kb-scan').addEventListener('click', async () => {
    try {
      await apiFetch('/api/v1/kb/curation-runs', { method: 'POST', body: JSON.stringify({}) });
      showToast('已触发 KB Curator 全空间扫描');
      await loadKbView();
    } catch (err) {
      showToast(err.message);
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
