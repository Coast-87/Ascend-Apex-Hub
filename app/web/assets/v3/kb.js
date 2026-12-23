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

const PENDING_CURATION_STATUSES = new Set([
  'pending_curate',
  'ready_review',
  'auto_submitted',
]);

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

function collectItems() {
  const q = (state.kbQuery || '').trim().toLowerCase();
  const skills = state.kbCache.skills || {};
  const rules = Array.isArray(skills.rules) ? skills.rules : [];
  const curation = Array.isArray(state.kbCache.curation) ? state.kbCache.curation : [];
  let rows = [];

  if (state.kbStage === 'pending') {
    for (const c of curation) {
      if (!PENDING_CURATION_STATUSES.has(c.status)) continue;
      rows.push({
        key: `cur:${c.id}`,
        source: 'curator',
        id: c.id,
        kind: kindLabel(c.curation_kind),
        title: c.title || c.draft_payload?.statement || '策划提案',
        op: c.op_slug || '全空间',
        status: c.status,
        raw: c,
      });
    }
    for (const r of rules) {
      if (!['NEEDS_REVIEW', 'CANDIDATE'].includes(String(r.state || '').toUpperCase())) continue;
      rows.push({
        key: `skill:${r.rule_id}`,
        source: 'skill_review',
        id: r.rule_id,
        kind: 'AI Skill 提案',
        title: r.trigger_text || r.rule_id || '待审规则',
        op: r.rule_id || '',
        status: 'pending',
        raw: r,
      });
    }
  } else if (state.kbStage === 'canary') {
    for (const r of rules) {
      if (String(r.state || '').toUpperCase() !== 'CANARY') continue;
      rows.push({
        key: `can:${r.rule_id}`,
        source: 'rule',
        id: r.rule_id,
        kind: '灰度验证',
        title: r.trigger_text || r.rule_id,
        op: r.action || 'CANARY',
        status: 'canary',
        raw: r,
      });
    }
  } else if (state.kbStage === 'active') {
    for (const r of rules) {
      if (String(r.state || '').toUpperCase() !== 'ACTIVE') continue;
      const total = Number(r.win_count || 0) + Number(r.fail_count || 0);
      const wr = total > 0 ? Math.round((Number(r.win_count || 0) / total) * 100) : 0;
      rows.push({
        key: `act:${r.rule_id}`,
        source: 'rule',
        id: r.rule_id,
        kind: r.action || '生效规则',
        title: r.trigger_text || r.rule_id,
        op: total > 0 ? `胜率 ${wr}%` : '生效中',
        status: 'active',
        raw: r,
      });
    }
  } else {
    for (const r of rules) {
      if (!['DEMOTED', 'AUTO_REJECTED', 'REVOKED'].includes(String(r.state || '').toUpperCase())) {
        continue;
      }
      rows.push({
        key: `aud:${r.rule_id}`,
        source: 'audit',
        id: r.rule_id,
        kind: r.state || '已降级',
        title: r.trigger_text || r.rule_id,
        op: r.rule_id || '',
        status: 'audit',
        raw: r,
      });
    }
    for (const job of skills.pending_ab_jobs || []) {
      rows.push({
        key: `ab:${job.id}`,
        source: 'audit',
        id: job.id,
        kind: 'A/B 冲突仲裁',
        title: `评测任务 #${String(job.id || '').slice(0, 6)} (${job.status || 'queued'})`,
        op: job.step || '',
        status: 'audit',
        raw: job,
      });
    }
  }

  if (q) {
    rows = rows.filter((item) =>
      `${item.title} ${item.op} ${item.kind} ${JSON.stringify(item.raw)}`.toLowerCase().includes(q),
    );
  }
  return rows;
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

  // Active / Canary / Audit detail
  const grid = el('div', 'two-col');
  const m1 = el('div', 'soft-box');
  m1.appendChild(el('span', 'lbl', '规则标识'));
  m1.appendChild(el('b', 'mono', raw.rule_id || raw.id || '—'));
  const m2 = el('div', 'soft-box');
  m2.appendChild(el('span', 'lbl', '效用 / 胜率'));
  m2.appendChild(
    el(
      'b',
      'mono',
      raw.utility_score !== undefined
        ? `${fmtNum(raw.utility_score, 2)} · ${raw.win_count || 0} 胜 / ${raw.fail_count || 0} 负`
        : item.op || '—',
    ),
  );
  grid.appendChild(m1);
  grid.appendChild(m2);
  body.appendChild(grid);
  body.appendChild(el('pre', 'code-snippet', raw.rule_text || raw.trigger_text || JSON.stringify(raw, null, 2)));
}

function renderKbList() {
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
    const top = el('div', 'row-between');
    top.appendChild(tagEl(item.kind, 'c-purple'));
    if (item.op) top.appendChild(el('span', 'mono', item.op));
    b.appendChild(top);
    b.appendChild(el('strong', '', item.title));
    b.addEventListener('click', () => {
      state.kbSelectedKey = item.key;
      renderKbList();
    });
    list.appendChild(b);
  }
  renderDetail(selected);
}

export async function loadKbView() {
  byId('btn-kb-scan').hidden = !state.isCaptain;
  byId('btn-kb-evolve').hidden = !state.isCaptain;
  byId('btn-kb-rollback').hidden = !state.isCaptain;

  const [cur, skills] = await Promise.all([
    apiGetOptional('/api/v1/kb/curation-queue?limit=80'),
    apiGetOptional('/api/v1/skills/status'),
  ]);
  state.kbCache.curation = Array.isArray(cur?.items) ? cur.items : [];
  state.kbCache.skills = skills || {};

  const pendingCur = state.kbCache.curation.filter((c) => PENDING_CURATION_STATUSES.has(c.status)).length;
  const pendingSkill = (Array.isArray(skills?.rules) ? skills.rules : []).filter((r) =>
    ['NEEDS_REVIEW', 'CANDIDATE'].includes(String(r.state || '').toUpperCase()),
  ).length;
  const pendingTotal = pendingCur + pendingSkill;
  const badge = byId('nav-kb-count');
  badge.textContent = String(pendingTotal);
  badge.hidden = pendingTotal <= 0;

  renderKbList();
}

export function initKb() {
  document.querySelectorAll('#kb-stage-seg button').forEach((b) => {
    b.addEventListener('click', () => {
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
