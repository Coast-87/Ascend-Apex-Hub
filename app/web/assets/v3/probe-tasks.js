import { channelText } from '../judge-onboarding.js?v=1';

/* H11: Probe task rail, strict V1/V2 reserve/complete branching, A13 handoff import, and stop-state separation */

import { apiFetch, clear, el, fmtNum, showToast, state, tagEl } from './api.js?v=13';

export const RESERVE_ACTIONS = Object.freeze({
  PROCEED: 'PROCEED',
  RESERVED: 'RESERVED',
  DUPLICATE_REUSED: 'DUPLICATE_REUSED',
  IN_FLIGHT_WAIT: 'IN_FLIGHT_WAIT',
  SOFT_PROBE_CAP_REACHED: 'SOFT_PROBE_CAP_REACHED',
});

/**
 * Pure branching decision for POST /api/v1/probes/reserve response (Audit D04 / H11).
 * Never falls back to existing_record.id for completion.
 */
export function classifyReserveResponse(reserved) {
  if (!reserved || typeof reserved !== 'object') {
    return {
      canComplete: false,
      probeId: null,
      kind: 'error',
      title: '预约响应异常',
      message: '服务端未返回有效预约结果，已保留当前输入。',
    };
  }
  const action = String(reserved.action || '').toUpperCase();
  if (action === RESERVE_ACTIONS.PROCEED || action === RESERVE_ACTIONS.RESERVED) {
    const pid = reserved.probe?.id || reserved.probe_id || null;
    if (!pid) {
      return {
        canComplete: false,
        probeId: null,
        kind: 'error',
        title: '缺少服务端预约 ID',
        message: '预约响应缺少 probe.id，已拒绝写入完成态并保留表单内容。',
      };
    }
    return {
      canComplete: true,
      probeId: String(pid),
      kind: action === RESERVE_ACTIONS.RESERVED ? 'resumed' : 'proceed',
      title: action === RESERVE_ACTIONS.RESERVED ? '已接管本人有效预约' : '预约成功',
      message: reserved.message || '',
      probe: reserved.probe || null,
    };
  }
  if (action === RESERVE_ACTIONS.DUPLICATE_REUSED) {
    return {
      canComplete: false,
      probeId: null,
      kind: 'reused',
      title: '命中历史可复用探针（只读展示）',
      message:
        reserved.message || '已存在同目标历史探针记录，本次不会改写原记录。',
      existingRecord: reserved.existing_record || null,
      existingFacts: Array.isArray(reserved.existing_facts) ? reserved.existing_facts : [],
    };
  }
  if (action === RESERVE_ACTIONS.IN_FLIGHT_WAIT) {
    return {
      canComplete: false,
      probeId: null,
      kind: 'in_flight',
      title: '同目标探针正在执行（等待在途）',
      message: reserved.message || '已有在途探针，请等待共享结果。',
      inFlightRecord: reserved.in_flight_record || null,
    };
  }
  if (action === RESERVE_ACTIONS.SOFT_PROBE_CAP_REACHED) {
    return {
      canComplete: false,
      probeId: null,
      kind: 'budget_cap',
      title: '已触发软预算上限',
      message: reserved.message || '当前算子探针软上限已达，已暂停写入。',
      budget: reserved,
    };
  }
  return {
    canComplete: false,
    probeId: null,
    kind: 'error',
    title: `未识别预约动作 (${action || 'UNKNOWN'})`,
    message: reserved.message || '服务端返回未知状态，已保留输入。',
  };
}

/**
 * Verify that POST /api/v1/probes/complete returned a server-confirmed write matching target & ownership.
 */
export function verifyCompleteResponse(completed, expectedProbeId, expectedOpSlug) {
  const rec = completed?.probe || completed?.record || completed;
  const confirmedId = rec?.id || completed?.probe_id || null;
  if (!confirmedId || String(confirmedId) !== String(expectedProbeId)) {
    return { ok: false, reason: '服务端未确认匹配的目标探针 ID' };
  }
  if (expectedOpSlug && rec?.op_slug && String(rec.op_slug) !== String(expectedOpSlug)) {
    return { ok: false, reason: '服务端返回的算子归属与提交目标不一致' };
  }
  const st = String(rec?.status || completed?.status || '').toLowerCase();
  if (!['completed', 'failed', 'canceled'].includes(st)) {
    return { ok: false, reason: `服务端确认状态无效 (${st || 'empty'})` };
  }
  return { ok: true, status: st, record: rec };
}

export function renderReserveOutcomeBanner(container, outcome) {
  if (!container) return;
  clear(container);
  if (!outcome) {
    container.hidden = true;
    return;
  }
  container.hidden = false;
  const clsMap = {
    reused: 'c-blue',
    in_flight: 'c-orange',
    budget_cap: 'c-orange',
    error: 'c-red',
    proceed: 'c-green',
    resumed: 'c-green',
  };
  const head = el('div', 'row-between');
  head.appendChild(el('b', '', outcome.title || '处理结果'));
  head.appendChild(tagEl(outcome.kind || 'info', clsMap[outcome.kind] || 'c-muted'));
  container.appendChild(head);
  if (outcome.message) container.appendChild(el('span', 'lbl', outcome.message));

  if (outcome.existingRecord) {
    const rec = outcome.existingRecord;
    const bits = [
      rec.target_signature || rec.probe_kind || '—',
      rec.score != null ? `分 ${fmtNum(rec.score, 2)}` : null,
      rec.est_hid != null ? `隐 ${fmtNum(rec.est_hid, 2)}` : null,
      rec.status ? `状态 ${rec.status}` : null,
    ].filter(Boolean);
    container.appendChild(el('span', 'lbl mono', `历史记录：${bits.join(' · ')}`));
    if (rec.conclusion) container.appendChild(el('span', 'lbl', `历史结论：${rec.conclusion}`));
  }
  if (Array.isArray(outcome.existingFacts) && outcome.existingFacts.length) {
    for (const f of outcome.existingFacts.slice(0, 3)) {
      container.appendChild(el('span', 'lbl', `• [${f.status || 'verified'}] ${f.fact_text || ''}`));
    }
  }
  if (outcome.inFlightRecord) {
    const inf = outcome.inFlightRecord;
    container.appendChild(
      el(
        'span',
        'lbl mono',
        `在途：${inf.author_name || '未知'} · ${inf.target_signature || inf.probe_kind || ''} · ${inf.status || 'running'}`,
      ),
    );
  }
}

export function renderProtocolOverviewRail(container, overviewData, { onRefresh } = {}) {
  if (!container) return;
  clear(container);
  if (!overviewData?.budget?.attempts || !overviewData.budget.judge_submissions) {
    const err = el('div', 'soft-box');
    err.appendChild(el('b', '', '探针协议概览加载失败'));
    err.appendChild(el('span', 'lbl', '请检查网络和当前空间权限后重试。'));
    container.appendChild(err);
    return;
  }

  // Budget summary bar (unit-separated)
  const att = overviewData.budget?.attempts || {};
  const jdg = overviewData.budget?.judge_submissions || {};
  const bBox = el('div', 'soft-box');
  const bTop = el('div', 'row-between');
  bTop.appendChild(el('b', '', '探针预算与通道（服务端核算）'));
  bTop.appendChild(tagEl(channelText(jdg.channels), 'c-muted'));
  bBox.appendChild(bTop);
  const availTxt = att.available === null || att.available === undefined ? '未设硬顶' : String(att.available);
  bBox.appendChild(
    el(
      'span',
      'lbl mono',
      `尝试额度(${att.period || 'UTC'})：已用 ${att.consumed ?? 0} · 预留 ${(att.reserved ?? 0) + (att.claimed ?? 0)} · 待核 ${att.pending_reconciliation ?? 0} · 可用 ${availTxt}`,
    ),
  );
  bBox.appendChild(
    el(
      'span',
      'lbl mono',
      `提测通道(独立单位)：待对账 ${jdg.pending_reconciliation ?? '—'} · 历史复用 ${att.reused_count ?? '—'}`,
    ),
  );
  container.appendChild(bBox);

  const tasks = Array.isArray(overviewData.tasks) ? overviewData.tasks : [];
  if (!tasks.length) {
    container.appendChild(el('div', 'empty', '当前范围暂无协议化探针任务'));
    return;
  }

  for (const t of tasks.slice(0, 12)) {
    const card = el('div', 'rail-list-item');
    const head = el('div', 'row-between');
    head.appendChild(el('b', 'mono', `${t.op_slug} · rev ${t.revision} · ${t.execution_mode}`));
    const tags = el('div', 'toolbar-group');
    if (t.stopped) {
      tags.appendChild(tagEl('已停止', 'c-muted'));
    } else if (t.stop_requested) {
      tags.appendChild(tagEl('已请求停止(等待在途)', 'c-orange'));
    } else {
      const rSt = t.review?.status || 'pending';
      tags.appendChild(tagEl(rSt === 'accepted' ? '已验收' : rSt === 'partial' ? '部分通过' : '待核验', rSt === 'accepted' ? 'c-green' : 'c-blue'));
    }
    head.appendChild(tags);
    card.appendChild(head);

    if (t.title) card.appendChild(el('span', '', t.title));
    card.appendChild(
      el(
        'span',
        'lbl mono',
        `计划 ${t.plan_id} · Skill ${t.skill_version || '—'} · 授权 ${t.permits?.length || 0} · 在途尝试 ${t.open_attempts ?? 0}`,
      ),
    );

    // Per-question & claim breakdown
    for (const q of (t.questions || []).slice(0, 6)) {
      const qRow = el('div', 'row-between');
      qRow.appendChild(el('span', 'lbl mono', `${q.problem_type || 'P1'} · Q:${q.question_id} (${q.attribute || '—'})`));
      qRow.appendChild(
        tagEl(q.status || 'pending', ['accepted', 'confirmed'].includes(q.status) ? 'c-green' : 'c-blue'),
      );
      card.appendChild(qRow);
    }

    const pendingClaims = (t.claims || []).filter((c) => c.acceptance === 'pending');
    for (const c of pendingClaims.slice(0, 4)) {
      const cRow = el('div', 'soft-box');
      const cTop = el('div', 'row-between');
      cTop.appendChild(el('b', 'mono', `主张 ${c.claim_id}#${c.claim_revision || 1} · ${c.attribute || '—'}`));
      cTop.appendChild(
        tagEl(`${c.execution || 'unknown'} / ${c.validity || 'unknown'} / ${c.verdict || 'unknown'}`, 'c-blue'),
      );
      cRow.appendChild(cTop);
      if (state.isCaptain) {
        const acts = el('div', 'toolbar-group');
        for (const [dec, verdict, grade, vState, label, cls] of [
          ['returned', 'unknown', 'UNKNOWN', 'UNKNOWN', '退回待补证', 'btn-link c-orange'],
          ['unverifiable', 'unknown', 'UNKNOWN', 'UNKNOWN', '标无法复核', 'btn-link'],
        ]) {
          const btn = el('button', cls, label);
          btn.type = 'button';
          btn.addEventListener('click', async () => {
            btn.disabled = true;
            try {
              await apiFetch('/api/v1/command-center/probe-protocol', {
                method: 'POST',
                body: JSON.stringify({
                  protocol_version: '2',
                  action: 'review_claim',
                  task_id: t.task_id,
                  revision: t.revision,
                  claim_id: c.claim_id,
                  claim_revision: c.claim_revision || 1,
                  question_id: c.question_id,
                  acceptance: dec,
                  verdict,
                  grade,
                  value_state: vState,
                  reason: `web_${dec}`,
                }),
              });
              showToast(`主张 ${c.claim_id} 已处理：${label}`);
              if (onRefresh) await onRefresh();
            } catch (err) {
              showToast(err.message);
              btn.disabled = false;
            }
          });
          acts.appendChild(btn);
        }
        cRow.appendChild(acts);
      }
      card.appendChild(cRow);
    }

    // Separate stop request action (never reports "stopped" immediately if open_attempts > 0)
    if (state.isCaptain && !t.stop_requested) {
      const stopRow = el('div', 'form-end');
      const stopBtn = el('button', 'btn-link c-red', '发起停止请求');
      stopBtn.type = 'button';
      stopBtn.addEventListener('click', async () => {
        stopBtn.disabled = true;
        try {
          await apiFetch('/api/v1/command-center/probe-protocol', {
            method: 'POST',
            body: JSON.stringify({
              protocol_version: '2',
              action: 'stop',
              task_id: t.task_id,
              revision: t.revision,
              reason: 'cancelled',
            }),
          });
          showToast(
            t.open_attempts > 0
              ? '已记录停止请求，在途尝试将继续对账'
              : '已停止该探针计划',
          );
          if (onRefresh) await onRefresh();
        } catch (err) {
          showToast(err.message);
          stopBtn.disabled = false;
        }
      });
      stopRow.appendChild(stopBtn);
      card.appendChild(stopRow);
    }

    container.appendChild(card);
  }
}
