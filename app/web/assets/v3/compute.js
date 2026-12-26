/* View 4: Compute Pool, Judge Channels, Connected Agents & Experiment Runs */

import {
  apiFetch,
  apiGetOptional,
  askConfirm,
  byId,
  clear,
  decisionMeta,
  el,
  fmtNum,
  showToast,
  state,
  tagEl,
} from './api.js?v=10';
import { openDiffModal, openOnboardModal } from './modals.js?v=11';
import { renderComputeBudgetLedger } from './probe-policy.js?v=11';

let savedOnJumpAi = () => {};

function syncRunOpFilter() {
  const sel = byId('run-filter-op');
  const prev = sel.value;
  clear(sel);
  const allOpt = el('option', '', '全部算子');
  allOpt.value = '';
  sel.appendChild(allOpt);
  for (const op of state.ops) {
    const opt = el('option', '', op.op_slug);
    opt.value = op.op_slug;
    sel.appendChild(opt);
  }
  sel.value = prev;
}

function renderNpuRack(nodesData) {
  const rack = byId('compute-npu-rack');
  const qStrip = byId('compute-queue-strip');
  clear(rack);
  clear(qStrip);

  const nodes = Array.isArray(nodesData?.items) ? nodesData.items : [];
  const myUid = String(state.me?.user?.user_id || '');
  if (!nodes.length) {
    rack.appendChild(el('div', 'empty full-span', '暂无在线 910B 算力节点，点击右上角一键挂载'));
  } else {
    for (const n of nodes) {
      const card = el('div', 'npu-card');
      const health = n.health && typeof n.health === 'object' ? n.health : {};
      const paused = Boolean(n.paused);
      const online = n.status !== 'offline';
      const externalBusy = Boolean(n.external_busy);
      const aicoreUtil = Number(n.ai_core_util ?? health.aicore_pct ?? 0);

      card.appendChild(el('b', 'mono', n.name || `dev-${n.device_id}`));
      const cls = !online
        ? 'c-muted'
        : paused
          ? 'c-orange'
          : n.status === 'busy'
            ? 'c-green'
            : externalBusy
              ? 'c-orange'
              : 'c-blue';
      const utilLabel = `${Math.round(aicoreUtil || 80)}%`;
      const label = !online
        ? paused
          ? '离线 · 暂停'
          : '离线'
        : paused
          ? n.status === 'busy'
            ? `暂停 · ${utilLabel}`
            : '暂停接单'
          : n.status === 'busy'
            ? utilLabel
            : externalBusy
              ? '外部占用'
              : '空闲';
      card.appendChild(tagEl(label, cls));

      const meter = el('div', 'meter');
      const fill = el('i', 'meter-fill');
      const pct = !online ? 0 : n.status === 'busy' ? Math.max(20, Math.min(100, aicoreUtil || 75)) : 8;
      fill.style.width = `${pct}%`;
      meter.appendChild(fill);
      card.appendChild(meter);

      const isMine = Boolean(myUid && n.owner_user_id && String(n.owner_user_id) === myUid);
      const acts = el('div', 'npu-card-actions');
      if (state.isCaptain || isMine) {
        const pauseBtn = el('button', `btn-link${paused ? ' c-green' : ''}`, paused ? '恢复接单' : '暂停接单');
        pauseBtn.type = 'button';
        pauseBtn.addEventListener('click', async () => {
          pauseBtn.disabled = true;
          try {
            await apiFetch(`/api/v1/compute/nodes/${encodeURIComponent(n.id)}`, {
              method: 'PATCH',
              body: JSON.stringify({ paused: !paused }),
            });
            showToast(paused ? `节点 ${n.name} 已恢复接单` : `节点 ${n.name} 已暂停接单`);
            await loadComputeView();
          } catch (err) {
            showToast(err.message);
            pauseBtn.disabled = false;
          }
        });
        acts.appendChild(pauseBtn);

        const isPersonal = n.visibility === 'personal_only';
        const visBtn = el('button', 'btn-link', isPersonal ? '仅自己' : '共享');
        visBtn.type = 'button';
        visBtn.addEventListener('click', async () => {
          const next = isPersonal ? 'team_shared' : 'personal_only';
          try {
            await apiFetch(`/api/v1/compute/nodes/${encodeURIComponent(n.id)}`, {
              method: 'PATCH',
              body: JSON.stringify({ visibility: next }),
            });
            showToast(next === 'team_shared' ? '已设为战队共享' : '已设为仅自己使用');
            await loadComputeView();
          } catch (err) {
            showToast(err.message);
          }
        });
        acts.appendChild(visBtn);

        const cleanPending = Boolean(health.cleanup_pending || n.cleanup_requested);
        const isSshMode = String(n.mode || '').toLowerCase() === 'ssh';
        const cleanBtn = el('button', 'btn-link', isSshMode ? 'SSH不可清' : cleanPending ? '清理中' : '清理垃圾');
        cleanBtn.type = 'button';
        cleanBtn.disabled = isSshMode || cleanPending || !online;
        cleanBtn.addEventListener('click', async () => {
          cleanBtn.disabled = true;
          try {
            await apiFetch(`/api/v1/compute/nodes/${encodeURIComponent(n.id)}/cleanup`, {
              method: 'POST',
            });
            showToast(`已通知 ${n.name} 清理临时垃圾`);
            await loadComputeView();
          } catch (err) {
            showToast(err.message);
            cleanBtn.disabled = false;
          }
        });
        acts.appendChild(cleanBtn);

        if (state.isCaptain && n.status === 'busy') {
          const relBtn = el('button', 'btn-link', '释放');
          relBtn.type = 'button';
          relBtn.addEventListener('click', async () => {
            try {
              await apiFetch(`/api/v1/compute/nodes/${encodeURIComponent(n.id)}/release`, { method: 'POST' });
              showToast('已强制释放节点占用');
              await loadComputeView();
            } catch (err) {
              showToast(err.message);
            }
          });
          acts.appendChild(relBtn);
        } else if (n.status !== 'busy') {
          const delBtn = el('button', 'btn-link c-red', '移除');
          delBtn.type = 'button';
          delBtn.addEventListener('click', () => {
            askConfirm('移除 NPU 节点', `确认从算力池移除节点「${n.name}」？`, async () => {
              await apiFetch(`/api/v1/compute/nodes/${encodeURIComponent(n.id)}`, {
                method: 'DELETE',
              });
              showToast(`已移除节点 ${n.name}`);
              await loadComputeView();
            });
          });
          acts.appendChild(delBtn);
        }
      }
      if (acts.childNodes.length) card.appendChild(acts);
      rack.appendChild(card);
    }
  }

  const queue = Array.isArray(nodesData?.queued_jobs) ? nodesData.queued_jobs : [];
  qStrip.hidden = queue.length === 0;
  for (const job of queue.slice(0, 6)) {
    const jid = job.job_id || job.id;
    const row = el('div', 'row-between');
    row.appendChild(el('span', 'mono', `排队评测 · ${job.op_slug || ''} #${String(jid || '').slice(0, 6)}`));
    const cancelBtn = el('button', 'btn-link', '取消');
    cancelBtn.type = 'button';
    cancelBtn.addEventListener('click', async () => {
      if (!jid) return;
      try {
        await apiFetch(`/api/v1/compute/jobs/${encodeURIComponent(jid)}/cancel`, { method: 'POST' });
        showToast('已取消排队任务');
        await loadComputeView();
      } catch (err) {
        showToast(err.message);
      }
    });
    row.appendChild(cancelBtn);
    qStrip.appendChild(row);
  }
}

function renderJudgeBox(judgeData) {
  const box = byId('compute-judge-box');
  clear(box);

  const submitters = Array.isArray(judgeData?.submitters) ? judgeData.submitters : [];
  const main = submitters.find((s) => s.kind === 'main') || judgeData?.main_submitter || {};
  const used = Number(main.daily_used || 0);
  const limit = Number(main.daily_limit || 50);
  const mainCard = el('div', 'soft-box');
  const mTop = el('div', 'row-between');
  mTop.appendChild(el('span', 'lbl', `主号提测 · ${main.status === 'online' ? '在线' : '离线'}`));
  mTop.appendChild(el('b', 'mono', `${used} / ${limit}`));
  mainCard.appendChild(mTop);
  const meter = el('div', 'meter');
  const fill = el('i', 'meter-fill');
  fill.style.width = `${Math.min(100, Math.round((used / Math.max(1, limit)) * 100))}%`;
  meter.appendChild(fill);
  mainCard.appendChild(meter);
  box.appendChild(mainCard);

  const probeSubs = submitters.filter((s) => s.kind !== 'main');
  if (probeSubs.length) {
    const pCard = el('div', 'soft-box');
    const onlineCnt = probeSubs.filter((s) => ['online', 'cooldown'].includes(s.status)).length;
    const pUsed = probeSubs.reduce((acc, s) => acc + Number(s.daily_used || 0), 0);
    const pLim = probeSubs.reduce((acc, s) => acc + Number(s.daily_limit || 50), 0);
    const pTop = el('div', 'row-between');
    pTop.appendChild(el('span', 'lbl', `探针通道 · ${onlineCnt}/${probeSubs.length} 在线`));
    pTop.appendChild(el('b', 'mono', `${pUsed} / ${pLim}`));
    pCard.appendChild(pTop);
    box.appendChild(pCard);
  }

  const agentsCard = el('div', 'soft-box');
  agentsCard.appendChild(el('span', 'lbl', '在线执行端（MCP / Coder）'));
  const agents = Array.isArray(state.overview?.connected_agents) ? state.overview.connected_agents : [];
  const pills = el('div', 'toolbar-group');
  if (!agents.length) {
    pills.appendChild(el('span', 'lbl', '暂无在线 Agent'));
  } else {
    for (const a of agents.slice(0, 6)) {
      const label = a.label || a.actor_name || a.agent_id || 'agent';
      const isCoder = String(label).toLowerCase().includes('coder');
      pills.appendChild(tagEl(label, isCoder ? 'c-purple' : 'c-green'));
    }
  }
  agentsCard.appendChild(pills);
  box.appendChild(agentsCard);
}

function renderRunsTable(runs, onJumpAi) {
  const tbody = byId('runs-tbody');
  clear(tbody);
  if (!runs.length) {
    const tr = el('tr');
    const td = el('td', 'empty', '暂无实验流水');
    td.colSpan = 7;
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }
  for (const r of runs) {
    const tr = el('tr');
    tr.appendChild(el('td', 'mono', `#${String(r.id || '').slice(0, 6)}`));
    tr.appendChild(el('td', 'mono', r.op_slug || '—'));
    tr.appendChild(el('td', 'mono', `${r.bucket_key || ''} ${r.strategy_tag || ''}`.trim() || '—'));
    tr.appendChild(el('td', '', r.author_name || r.actor_name || r.agent_id || '—'));
    tr.appendChild(el('td', 'mono', fmtNum(r.main_score ?? r.probe_median_score, 1)));
    const dm = decisionMeta(r.decision);
    const tdDec = el('td');
    tdDec.appendChild(tagEl(dm.label, dm.cls));
    tr.appendChild(tdDec);

    const tdAct = el('td');
    const bDiff = el('button', 'btn-link', 'Diff');
    bDiff.type = 'button';
    bDiff.addEventListener('click', () => openDiffModal(r));
    tdAct.appendChild(bDiff);

    if (['gate_failed', 'probe_rejected', 'no_gain', 'needs_rebase'].includes(r.decision)) {
      const bAi = el('button', 'btn-link', '诊断');
      bAi.type = 'button';
      bAi.addEventListener('click', () =>
        onJumpAi(r.op_slug, `请诊断实验 #${String(r.id).slice(0, 8)}（${r.decision}）的失败原因并给出改进工单。`),
      );
      tdAct.appendChild(bAi);
    }

    if (state.isCaptain && r.decision === 'promoted') {
      const bRb = el('button', 'btn-link c-red', '回滚');
      bRb.type = 'button';
      bRb.addEventListener('click', () => {
        askConfirm('回滚实验版本', `确认回滚 ${r.op_slug} 的晋升版本吗？`, async () => {
          await apiFetch(`/api/v1/compute/runs/${encodeURIComponent(r.id)}/rollback`, {
            method: 'POST',
          });
          showToast('已触发回滚');
          await loadComputeView({ onJumpAi });
        });
      });
      tdAct.appendChild(bRb);
    }
    tr.appendChild(tdAct);
    tbody.appendChild(tr);
  }
}

export async function loadComputeView({ onJumpAi } = {}) {
  const epoch = state.workspaceEpoch;
  if (typeof onJumpAi === 'function') savedOnJumpAi = onJumpAi;
  const jumpCb = savedOnJumpAi;
  syncRunOpFilter();
  const qs = new URLSearchParams({ limit: '40' });
  const opVal = byId('run-filter-op').value;
  const decVal = byId('run-filter-decision').value;
  if (opVal) qs.set('op_slug', opVal);
  if (decVal) qs.set('decision', decVal);
  const ovQs = opVal ? `?op_slug=${encodeURIComponent(opVal)}` : '';

  const [nodes, judge, runsRes, probeOv] = await Promise.all([
    apiGetOptional('/api/v1/compute/nodes'),
    apiGetOptional('/api/v1/judge/status'),
    apiGetOptional(`/api/v1/compute/runs?${qs}`),
    apiGetOptional(`/api/v1/command-center/probe-overview${ovQs}`),
  ]);
  if (epoch !== state.workspaceEpoch) return;
  if (nodes !== null) state.computeCache.nodes = nodes;
  if (judge !== null) state.computeCache.judge = judge;
  if (runsRes !== null) {
    state.computeCache.runs = Array.isArray(runsRes?.items) ? runsRes.items : [];
    state.computeCache.runsError = null;
  } else {
    state.computeCache.runsError = '实验流水加载失败，未覆盖已有记录';
  }
  renderNpuRack(state.computeCache.nodes);
  renderJudgeBox(state.computeCache.judge);
  renderComputeBudgetLedger(byId('compute-budget-ledger'), probeOv, {
    errorMessage: probeOv === null ? '预算接口暂不可用，未显示假零值' : null,
  });
  if (runsRes === null && !state.computeCache.runs.length) {
    const tbody = byId('runs-tbody');
    clear(tbody);
    const tr = el('tr');
    const td = el('td', 'empty', state.computeCache.runsError);
    td.colSpan = 7;
    tr.appendChild(td);
    tbody.appendChild(tr);
  } else {
    renderRunsTable(state.computeCache.runs, jumpCb);
  }
}

export function initCompute({ onJumpAi }) {
  if (typeof onJumpAi === 'function') savedOnJumpAi = onJumpAi;
  byId('btn-compute-mount-npu').addEventListener('click', () => openOnboardModal('npu'));
  byId('btn-compute-mount-sub').addEventListener('click', () => openOnboardModal('submitter'));
  byId('run-filter-op').addEventListener('change', () => loadComputeView({ onJumpAi }));
  byId('run-filter-decision').addEventListener('change', () => loadComputeView({ onJumpAi }));
}
