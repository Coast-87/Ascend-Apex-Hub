/* View 2: Unified AI Command Console (Team Command + Private Consultation + Tool Trace + Action Cards + Rail) */

import {
  apiFetch,
  apiGetOptional,
  byId,
  clear,
  councilFetch,
  el,
  fmtNum,
  fmtRelativeAge,
  showToast,
  state,
  tagEl,
  taskStatusMeta,
} from './api.js?v=10';
import { renderMarkdown } from '../markdown.js';
import { openNewTaskModal } from './modals.js?v=11';
import {
  classifyReserveResponse,
  renderProtocolOverviewRail,
  renderReserveOutcomeBanner,
  verifyCompleteResponse,
} from './probe-tasks.js?v=11';
import { runHandoffImport } from './research.js?v=10';

let aiPollTimer = null;
let aiLoadSeq = 0;

export function stopAiPoll() {
  clearTimeout(aiPollTimer);
  aiPollTimer = null;
}

function requestId() {
  const b = crypto.getRandomValues(new Uint8Array(16));
  b[6] = (b[6] & 15) | 64;
  b[8] = (b[8] & 63) | 128;
  return Array.from(
    b,
    (n, i) => ([4, 6, 8, 10].includes(i) ? '-' : '') + n.toString(16).padStart(2, '0'),
  ).join('');
}

function syncAiOpSelectors() {
  for (const id of ['ai-op-select', 'probe-rec-op', 'dir-create-op', 'fact-rec-op']) {
    const sel = byId(id);
    if (!sel) continue;
    const prev = id === 'ai-op-select' ? state.aiOpSlug : sel.value || state.aiOpSlug;
    clear(sel);
    if (id === 'ai-op-select') {
      const g = el('option', '', '全局 10 题');
      g.value = '';
      sel.appendChild(g);
    }
    for (const op of state.ops) {
      const opt = el('option', '', op.op_slug);
      opt.value = op.op_slug;
      sel.appendChild(opt);
    }
    sel.value = prev || (id === 'ai-op-select' ? '' : state.ops[0]?.op_slug || '');
  }
}

function buildToolTraceNode(trace) {
  if (!Array.isArray(trace) || !trace.length) return null;
  const box = el('div', 'trace-box');
  const head = el('button', 'trace-head');
  head.type = 'button';
  const left = el('span');
  left.appendChild(el('strong', 'trace-ok', '✓ '));
  left.appendChild(document.createTextNode(`已核查 ${trace.length} 项工具依据`));
  const arrow = el('span', '', '展开 ▾');
  head.appendChild(left);
  head.appendChild(arrow);

  const steps = el('div', 'trace-steps');
  steps.hidden = true;
  for (const item of trace) {
    const line = el('div');
    line.appendChild(el('span', 'trace-ok', '✓ '));
    const fn = item.tool || item.name || 'tool';
    line.appendChild(el('code', 'mono', fn));
    if (item.summary) line.appendChild(document.createTextNode(` · ${item.summary}`));
    steps.appendChild(line);
  }
  head.addEventListener('click', () => {
    steps.hidden = !steps.hidden;
    arrow.textContent = steps.hidden ? '展开 ▾' : '收起 ▴';
  });
  box.appendChild(head);
  box.appendChild(steps);
  return box;
}

function buildOrderActionCard(card, { onPromote, onApprove }) {
  const wrap = el('div', `action-card${card.status === 'queued' || card.status === 'verified' ? ' done' : ''}`);
  const main = el('div', 'ac-main');
  const title = el('div', 'ac-title');
  title.appendChild(tagEl(card.task_kind || 'RUN_EXPERIMENT', 'c-blue'));
  title.appendChild(document.createTextNode(card.title || card.hypothesis || '实验工单'));
  const pills = el('div', 'ac-pills mono');
  const parts = [card.op_slug, card.target_path, card.target_agent_id].filter(Boolean);
  pills.textContent = parts.join(' · ') || '单变量实验';
  main.appendChild(title);
  main.appendChild(pills);
  wrap.appendChild(main);

  const actions = el('div', 'toolbar-group');
  if (card.round_id && !card.task_id) {
    if (state.isCaptain) {
      const btnEdit = el('button', 'btn-soft', '微调');
      btnEdit.type = 'button';
      btnEdit.addEventListener('click', () => openNewTaskModal(card));
      actions.appendChild(btnEdit);
    }
    const btnGo = el('button', 'btn-primary', state.isCaptain ? '确认派发' : '提交待审工单');
    btnGo.type = 'button';
    btnGo.addEventListener('click', async () => {
      btnGo.disabled = true;
      await onPromote(card.round_id, btnGo, wrap);
    });
    actions.appendChild(btnGo);
  } else if (card.task_id && card.approval_status === 'pending' && state.isCaptain) {
    const btnApprove = el('button', 'btn-primary', '批准派发');
    btnApprove.type = 'button';
    btnApprove.addEventListener('click', async () => {
      btnApprove.disabled = true;
      await onApprove(card.task_id, true, btnApprove, wrap);
    });
    actions.appendChild(btnApprove);
  } else if (card.status) {
    const sm = taskStatusMeta(card.status);
    actions.appendChild(tagEl(sm.label, sm.cls));
  }
  wrap.appendChild(actions);
  return wrap;
}

function renderTeamMessages(messages) {
  const stream = byId('ai-chat-stream');
  clear(stream);
  if (!messages.length) {
    stream.appendChild(el('div', 'empty', '直接输入冲榜问题或指令，总指挥会自动查源码、探针与榜单后作答。'));
    return;
  }
  for (const m of messages) {
    if (m.role === 'user') {
      stream.appendChild(el('div', 'msg-user', m.content || ''));
      const ust = m.processing_status || '';
      if (ust === 'queued' || ust === 'running' || ust === 'failed') {
        const pendingRow = el('div', 'msg-ai');
        pendingRow.appendChild(el('div', 'ai-avatar', '凌'));
        const pBody = el('div', 'ai-body');
        const pMeta = el('div', 'ai-meta');
        pMeta.appendChild(el('b', '', '凌峰'));
        pMeta.appendChild(
          tagEl(
            ust === 'failed' ? '处理失败' : '正在查证工具并分析...',
            ust === 'failed' ? 'c-red' : 'c-orange',
          ),
        );
        pBody.appendChild(pMeta);
        if (ust === 'failed' && m.error_message) {
          pBody.appendChild(el('div', 'ai-text', m.error_message));
        }
        pendingRow.appendChild(pBody);
        stream.appendChild(pendingRow);
      }
      continue;
    }
    const row = el('div', 'msg-ai');
    row.appendChild(el('div', 'ai-avatar', '凌'));
    const body = el('div', 'ai-body');
    const meta = el('div', 'ai-meta');
    meta.appendChild(el('b', '', '凌峰'));
    const st = m.processing_status || 'completed';
    if (st === 'queued' || st === 'running') {
      meta.appendChild(tagEl('思考与查证中...', 'c-orange'));
    } else if (st === 'failed') {
      meta.appendChild(tagEl('执行失败', 'c-red'));
    } else {
      meta.appendChild(tagEl(fmtRelativeAge(m.created_at), 'c-muted'));
    }
    body.appendChild(meta);

    const resp = m.response || m.response_json || {};
    const trace = resp.context_meta?.tool_trace || resp.tool_trace || [];
    const traceNode = buildToolTraceNode(trace);
    if (traceNode) body.appendChild(traceNode);

    const answerText = String(m.content || resp.answer || '');
    if (answerText.trim()) {
      body.appendChild(renderMarkdown(answerText, { className: 'ai-text md-rich' }));
    } else if (m.error_message && String(m.error_message).trim()) {
      body.appendChild(el('div', 'ai-text', String(m.error_message)));
    }

    const cards = Array.isArray(resp.action_cards) && resp.action_cards.length
      ? resp.action_cards
      : Array.isArray(resp.created_tasks)
        ? resp.created_tasks.map((t) => ({ ...t, task_id: t.id }))
        : [];
    for (const c of cards) {
      body.appendChild(
        buildOrderActionCard(c, {
          onApprove: async (taskId, approved, btn, cardEl) => {
            try {
              await apiFetch(`/api/v1/command-center/tasks/${encodeURIComponent(taskId)}/approval`, {
                method: 'POST',
                body: JSON.stringify({ approved, reason: 'AI 指挥台一键批准' }),
              });
              cardEl.classList.add('done');
              btn.textContent = '✓ 已派发';
              showToast('工单已批准入池');
              await loadAiRail();
            } catch (err) {
              btn.disabled = false;
              showToast(err.message);
            }
          },
        }),
      );
    }
    row.appendChild(body);
    stream.appendChild(row);
  }
  stream.scrollTop = stream.scrollHeight;
}

function renderPrivateRounds(data) {
  const stream = byId('ai-chat-stream');
  clear(stream);
  const rounds = Array.isArray(data?.rounds) ? data.rounds : [];
  if (!rounds.length) {
    stream.appendChild(el('div', 'empty', '私密推演仅本人可见，可先查证再一键转为团队工单。'));
    return;
  }
  const roleNames = { commander: '凌峰', supervisor: '知衡', probe_analyst: '回声' };
  for (const r of rounds) {
    stream.appendChild(el('div', 'msg-user', r.question || ''));
    const answers = Array.isArray(r.result?.answers) ? r.result.answers : [];
    if (!answers.length) {
      const row = el('div', 'msg-ai');
      row.appendChild(el('div', 'ai-avatar', '凌'));
      const body = el('div', 'ai-body');
      body.appendChild(tagEl(r.status === 'running' || r.status === 'queued' ? '正在查证分析...' : r.status, 'c-orange'));
      row.appendChild(body);
      stream.appendChild(row);
      continue;
    }
    for (const ans of answers) {
      const name = roleNames[ans.role] || '凌峰';
      const row = el('div', 'msg-ai');
      row.appendChild(el('div', 'ai-avatar', name.slice(0, 1)));
      const body = el('div', 'ai-body');
      const meta = el('div', 'ai-meta');
      meta.appendChild(el('b', '', name));
      if (ans.error) meta.appendChild(tagEl(ans.error, 'c-red'));
      body.appendChild(meta);

      const traceNode = buildToolTraceNode(ans.tool_trace || []);
      if (traceNode) body.appendChild(traceNode);
      if (ans.text && String(ans.text).trim()) {
        body.appendChild(renderMarkdown(ans.text, { className: 'ai-text md-rich' }));
      }
      row.appendChild(body);
      stream.appendChild(row);
    }

    const hcard = r.result?.hypothesis_card;
    if (hcard) {
      const wrapRow = el('div', 'msg-ai');
      wrapRow.appendChild(el('div', 'ai-avatar', '单'));
      const body = el('div', 'ai-body');
      body.appendChild(
        buildOrderActionCard(
          { ...hcard, round_id: r.id },
          {
            onPromote: async (roundId, btn, cardEl) => {
              try {
                await councilFetch(`/rounds/${encodeURIComponent(roundId)}/promote-task`, 'POST', {});
                cardEl.classList.add('done');
                btn.textContent = '✓ 已转工单';
                showToast('已转为团队工单');
                await loadAiRail();
              } catch (err) {
                btn.disabled = false;
                showToast(err.message);
              }
            },
          },
        ),
      );
      wrapRow.appendChild(body);
      stream.appendChild(wrapRow);
    }
  }
  stream.scrollTop = stream.scrollHeight;
}

async function ensureTeamThread(opSlug) {
  const res = await apiFetch('/api/v1/command-center/threads?limit=50');
  const threads = Array.isArray(res?.items) ? res.items : [];
  const target = threads.find((t) => (t.focus_op_slug || '') === (opSlug || ''));
  if (target) return target.id;
  const created = await apiFetch('/api/v1/command-center/threads', {
    method: 'POST',
    body: JSON.stringify({
      title: opSlug ? `${opSlug} 作战会话` : '全局总指挥会话',
      mode: opSlug ? 'focused_op' : 'global',
      focus_op_slug: opSlug || null,
      scope_policy: opSlug ? 'STRICT_OP' : 'GLOBAL',
    }),
  });
  return created.id;
}

async function loadTeamConversation(seq) {
  state.aiThreadId = await ensureTeamThread(state.aiOpSlug);
  const detail = await apiFetch(`/api/v1/command-center/threads/${encodeURIComponent(state.aiThreadId)}`);
  if (seq !== aiLoadSeq) return;
  const msgs = Array.isArray(detail?.messages) ? detail.messages : [];
  renderTeamMessages(msgs);
  const pending = msgs.some((m) => m.processing_status === 'queued' || m.processing_status === 'running');
  scheduleAiPoll(pending);
}

async function loadPrivateConversation(seq) {
  const qs = new URLSearchParams();
  if (state.aiOpSlug) qs.set('op_slug', state.aiOpSlug);
  if (state.councilThreadId) qs.set('thread_id', state.councilThreadId);
  const data = await councilFetch(qs.toString() ? `?${qs}` : '');
  if (seq !== aiLoadSeq) return;
  state.councilData = data;
  state.councilThreadId = data?.thread_id || null;

  const sel = byId('ai-thread-select');
  clear(sel);
  for (const t of data?.threads || []) {
    const opt = el('option', '', t.title || fmtRelativeAge(t.created_at));
    opt.value = t.id;
    if (t.id === state.councilThreadId) opt.selected = true;
    sel.appendChild(opt);
  }
  sel.hidden = !(data?.threads?.length);
  byId('btn-ai-new-thread').hidden = false;
  byId('btn-edit-note').hidden = !state.councilThreadId;

  renderPrivateRounds(data);
  const last = (data?.rounds || []).at(-1);
  scheduleAiPoll(last && (last.status === 'queued' || last.status === 'running'));
}

function scheduleAiPoll(active) {
  clearTimeout(aiPollTimer);
  if (!active || state.activeView !== 'ai') return;
  aiPollTimer = setTimeout(() => {
    if (state.activeView === 'ai') {
      loadAiConversation().catch(() => {});
    }
  }, 2200);
}

async function loadAiConversation() {
  const seq = ++aiLoadSeq;
  if (state.aiMode === 'private') {
    await loadPrivateConversation(seq);
  } else {
    byId('ai-thread-select').hidden = true;
    byId('btn-ai-new-thread').hidden = true;
    byId('btn-edit-note').hidden = true;
    await loadTeamConversation(seq);
  }
}

export async function loadAiRail() {
  const epoch = state.workspaceEpoch;
  const qsOp = state.aiOpSlug ? `?op_slug=${encodeURIComponent(state.aiOpSlug)}&limit=25` : '?limit=25';
  const overviewQs = state.aiOpSlug ? `?op_slug=${encodeURIComponent(state.aiOpSlug)}` : '';
  const dirPendingQs = state.aiOpSlug
    ? `?op_slug=${encodeURIComponent(state.aiOpSlug)}&status=pending_approval`
    : '?status=pending_approval';
  const dirActiveQs = state.aiOpSlug
    ? `?op_slug=${encodeURIComponent(state.aiOpSlug)}&status=active`
    : '?status=active';
  const [tasksRes, probesRes, pendingDirsRes, activeDirsRes, ticketsRes, dosRes, probeOvRes] = await Promise.all([
    apiGetOptional(`/api/v1/command-center/tasks${qsOp}`),
    apiGetOptional(`/api/v1/probes${qsOp}`),
    apiGetOptional(`/api/v1/commander/directives${dirPendingQs}`),
    apiGetOptional(`/api/v1/commander/directives${dirActiveQs}`),
    apiGetOptional('/api/v1/commander/tickets'),
    state.aiOpSlug
      ? apiGetOptional(`/api/v1/workflow/ops/${encodeURIComponent(state.aiOpSlug)}/dossier`)
      : Promise.resolve(null),
    apiGetOptional(`/api/v1/command-center/probe-overview${overviewQs}`),
  ]);
  if (epoch !== state.workspaceEpoch) return;
  state.probeOverview = probeOvRes;

  // Orders pane
  byId('btn-open-new-task').hidden = !state.isCaptain;
  if (byId('btn-ai-scan-tickets')) byId('btn-ai-scan-tickets').hidden = !state.isCaptain;
  if (byId('btn-ai-manual-ticket')) byId('btn-ai-manual-ticket').hidden = !state.isCaptain;
  if (byId('btn-toggle-fact-form')) byId('btn-toggle-fact-form').hidden = !state.isCaptain;
  const tasks = Array.isArray(tasksRes?.items) ? tasksRes.items : [];
  const activeTasks = tasks.filter((t) =>
    ['proposed', 'queued', 'acknowledged', 'running', 'waiting_evidence', 'blocked'].includes(t.status),
  );
  const pendingDirs = Array.isArray(pendingDirsRes?.items) ? pendingDirsRes.items : [];
  const activeDirs = Array.isArray(activeDirsRes?.items) ? activeDirsRes.items : [];
  const allTickets = Array.isArray(ticketsRes?.items) ? ticketsRes.items : [];
  const openTickets = allTickets.filter(
    (tk) =>
      ['open', 'running', 'pending_approval', 'failed'].includes(String(tk.status || '').toLowerCase()) &&
      (!state.aiOpSlug || tk.op_slug === state.aiOpSlug),
  );
  const metaParts = [`${activeTasks.length} 工单`, `${activeDirs.length} 生效指令`];
  if (pendingDirs.length) metaParts.push(`${pendingDirs.length} 待审`);
  if (openTickets.length) metaParts.push(`${openTickets.length} 督察单`);
  byId('rail-order-meta').textContent = metaParts.join(' · ');
  const oBox = byId('rail-orders-list');
  clear(oBox);
  if (!activeTasks.length) {
    oBox.appendChild(el('div', 'empty', '当前无活跃工单'));
  } else {
    for (const t of activeTasks) {
      const row = el('div', 'rail-list-item');
      const top = el('div', 'row-between');
      top.appendChild(el('b', '', `${t.op_slug} · ${t.title}`));
      const sm = taskStatusMeta(t.status);
      top.appendChild(tagEl(sm.label, sm.cls));
      row.appendChild(top);
      const foot = el('div', 'row-between');
      foot.appendChild(el('span', 'mono', t.target_agent_id || t.task_kind));
      const actGroup = el('div', 'toolbar-group');
      if (t.approval_status === 'pending' && state.isCaptain) {
        const b = el('button', 'btn-link', '批准');
        b.type = 'button';
        b.addEventListener('click', async () => {
          b.disabled = true;
          try {
            await apiFetch(`/api/v1/command-center/tasks/${encodeURIComponent(t.id)}/approval`, {
              method: 'POST',
              body: JSON.stringify({ approved: true, reason: '批准执行' }),
            });
            showToast('工单已批准');
            await loadAiRail();
          } catch (err) {
            showToast(err.message);
            b.disabled = false;
          }
        });
        actGroup.appendChild(b);
      }
      if (t.status === 'waiting_evidence' && state.isCaptain) {
        const vOk = el('button', 'btn-link', '验收通过');
        vOk.type = 'button';
        const vFail = el('button', 'btn-link c-red', '退回');
        vFail.type = 'button';
        const runVerify = async (passed) => {
          vOk.disabled = true;
          vFail.disabled = true;
          try {
            await apiFetch(`/api/v1/command-center/tasks/${encodeURIComponent(t.id)}/verify`, {
              method: 'POST',
              body: JSON.stringify({
                verified: passed,
                summary: passed ? '队长人工验收通过' : '证据不足，退回重验',
                evidence_refs: [],
              }),
            });
            showToast(passed ? '工单已验收通过' : '工单已退回');
            await loadAiRail();
          } catch (err) {
            showToast(err.message);
            vOk.disabled = false;
            vFail.disabled = false;
          }
        };
        vOk.addEventListener('click', () => runVerify(true));
        vFail.addEventListener('click', () => runVerify(false));
        actGroup.appendChild(vOk);
        actGroup.appendChild(vFail);
      }
      if (actGroup.childNodes.length) foot.appendChild(actGroup);
      row.appendChild(foot);
      oBox.appendChild(row);
    }
  }

  // Pending approval AI directives (prevents backlog pileup)
  const pdBox = byId('rail-pending-directives-box');
  if (pdBox) {
    clear(pdBox);
    pdBox.hidden = !pendingDirs.length;
    if (pendingDirs.length) {
      const head = el('div', 'rail-subhead');
      head.appendChild(el('span', '', `待审批 AI 指令（${pendingDirs.length}）`));
      if (state.isCaptain) {
        const clearBtn = el('button', 'btn-link c-red', '一键驳回全部');
        clearBtn.type = 'button';
        clearBtn.addEventListener('click', () => {
          const scopeText = state.aiOpSlug ? `${state.aiOpSlug} 的` : '全空间';
          const capNote = pendingDirs.length > 200 ? '（单次最多清理 200 条）' : '';
          if (!window.confirm(`确定一键驳回${scopeText} ${pendingDirs.length} 条待审批 AI 指令吗？${capNote}`)) return;
          clearBtn.disabled = true;
          apiFetch('/api/v1/commander/directives/bulk-action', {
            method: 'POST',
            body: JSON.stringify({ action: 'reject', op_slug: state.aiOpSlug || null }),
          })
            .then((res) => {
              showToast(`已清理 ${res?.updated_count ?? 0} 条待审批指令`);
              return loadAiRail();
            })
            .catch((err) => {
              showToast(err.message);
              clearBtn.disabled = false;
            });
        });
        head.appendChild(clearBtn);
      }
      pdBox.appendChild(head);
      for (const d of pendingDirs.slice(0, 12)) {
        const row = el('div', 'rail-list-item');
        const top = el('div', 'row-between');
        top.appendChild(el('b', '', `${d.op_slug} · ${d.title}`));
        top.appendChild(tagEl(d.directive_kind || '指令', 'c-orange'));
        row.appendChild(top);
        if (d.body) row.appendChild(el('span', '', d.body.slice(0, 120)));
        if (state.isCaptain) {
          const acts = el('div', 'toolbar-group');
          const okBtn = el('button', 'btn-link', '批准生效');
          okBtn.type = 'button';
          const rejBtn = el('button', 'btn-link c-red', '驳回');
          rejBtn.type = 'button';
          okBtn.addEventListener('click', async () => {
            okBtn.disabled = true;
            rejBtn.disabled = true;
            try {
              await apiFetch(`/api/v1/commander/directives/${encodeURIComponent(d.id)}/approve`, {
                method: 'POST',
              });
              showToast('指令已批准生效');
              await loadAiRail();
            } catch (err) {
              showToast(err.message);
              okBtn.disabled = false;
              rejBtn.disabled = false;
            }
          });
          rejBtn.addEventListener('click', async () => {
            okBtn.disabled = true;
            rejBtn.disabled = true;
            try {
              await apiFetch(`/api/v1/commander/directives/${encodeURIComponent(d.id)}/reject`, {
                method: 'POST',
              });
              showToast('指令已驳回');
              await loadAiRail();
            } catch (err) {
              showToast(err.message);
              okBtn.disabled = false;
              rejBtn.disabled = false;
            }
          });
          acts.appendChild(okBtn);
          acts.appendChild(rejBtn);
          row.appendChild(acts);
        }
        pdBox.appendChild(row);
      }
    }
  }

  // Active directives ledger + Captain manual issue / fulfill / revoke
  const adBox = byId('rail-active-directives-box');
  if (adBox) {
    clear(adBox);
    adBox.hidden = !activeDirs.length && !state.isCaptain;
    const head = el('div', 'rail-subhead');
    head.appendChild(el('span', '', `生效中指令（${activeDirs.length}）`));
    if (state.isCaptain) {
      const addDirBtn = el('button', 'btn-link', '+ 下发指令');
      addDirBtn.type = 'button';
      addDirBtn.addEventListener('click', () => {
        const f = byId('directive-create-form');
        if (f) f.hidden = !f.hidden;
      });
      head.appendChild(addDirBtn);
    }
    adBox.appendChild(head);
    if (!activeDirs.length) {
      adBox.appendChild(el('div', 'empty', '当前无生效中指令'));
    } else {
      for (const d of activeDirs.slice(0, 12)) {
        const row = el('div', 'rail-list-item');
        const top = el('div', 'row-between');
        top.appendChild(el('b', '', `${d.op_slug} · ${d.title}`));
        const kindCls = d.directive_kind === 'BAN_HYPOTHESIS' ? 'c-red' : d.source === 'human_captain' ? 'c-purple' : 'c-blue';
        top.appendChild(tagEl(`${d.directive_kind || '指令'} P${d.priority ?? 60}`, kindCls));
        row.appendChild(top);
        const metaBits = [d.source === 'human_captain' ? '队长' : d.approved_by ? `已批(${d.approved_by})` : 'AI'];
        const hits = Number(d.criteria?.dedupe_hits || 0);
        if (hits > 1) metaBits.push(`合并×${hits}`);
        if (d.expires_at) {
          metaBits.push(`过期 ${new Date(d.expires_at).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })}`);
        } else {
          metaBits.push('持久');
        }
        row.appendChild(el('span', 'mono', metaBits.join(' · ')));
        if (d.body) row.appendChild(el('span', '', d.body.slice(0, 120)));
        if (state.isCaptain) {
          const acts = el('div', 'toolbar-group');
          const fulBtn = el('button', 'btn-link', '核销完成');
          fulBtn.type = 'button';
          const revBtn = el('button', 'btn-link c-red', '撤销');
          revBtn.type = 'button';
          fulBtn.addEventListener('click', async () => {
            fulBtn.disabled = true;
            revBtn.disabled = true;
            try {
              await apiFetch(`/api/v1/commander/directives/${encodeURIComponent(d.id)}/fulfill`, {
                method: 'POST',
              });
              showToast('指令已核销归档');
              await loadAiRail();
            } catch (err) {
              showToast(err.message);
              fulBtn.disabled = false;
              revBtn.disabled = false;
            }
          });
          revBtn.addEventListener('click', async () => {
            fulBtn.disabled = true;
            revBtn.disabled = true;
            try {
              await apiFetch(`/api/v1/commander/directives/${encodeURIComponent(d.id)}/revoke`, {
                method: 'POST',
              });
              showToast('指令已撤销');
              await loadAiRail();
            } catch (err) {
              showToast(err.message);
              fulBtn.disabled = false;
              revBtn.disabled = false;
            }
          });
          acts.appendChild(fulBtn);
          acts.appendChild(revBtn);
          row.appendChild(acts);
        }
        adBox.appendChild(row);
      }
    }
  }

  // Supervisor anomaly tickets
  const tkBox = byId('rail-tickets-box');
  if (tkBox) {
    clear(tkBox);
    tkBox.hidden = !openTickets.length;
    if (openTickets.length) {
      const head = el('div', 'rail-subhead');
      head.appendChild(el('span', '', `异常督察工单（${openTickets.length}）`));
      tkBox.appendChild(head);
      for (const tk of openTickets.slice(0, 8)) {
        const row = el('div', 'rail-list-item');
        const top = el('div', 'row-between');
        top.appendChild(el('b', '', `${tk.op_slug || '全局'} · ${tk.trigger_kind || '异常'}`));
        top.appendChild(tagEl(tk.status || 'open', tk.status === 'failed' ? 'c-red' : 'c-blue'));
        row.appendChild(top);
        if (tk.summary) row.appendChild(el('span', '', tk.summary.slice(0, 140)));
        if (state.isCaptain) {
          const acts = el('div', 'toolbar-group');
          const disBtn = el('button', 'btn-link c-muted', '忽略');
          disBtn.type = 'button';
          if (tk.status !== 'running') {
            const runBtn = el('button', 'btn-link', '执行诊断');
            runBtn.type = 'button';
            runBtn.addEventListener('click', async () => {
              runBtn.disabled = true;
              disBtn.disabled = true;
              try {
                await apiFetch(`/api/v1/commander/tickets/${encodeURIComponent(tk.id)}/run`, {
                  method: 'POST',
                  body: JSON.stringify({}),
                });
                showToast('督察诊断已完成');
                await loadAiRail();
              } catch (err) {
                showToast(err.message);
                runBtn.disabled = false;
                disBtn.disabled = false;
              }
            });
            acts.appendChild(runBtn);
          }
          disBtn.addEventListener('click', async () => {
            disBtn.disabled = true;
            try {
              await apiFetch(`/api/v1/commander/tickets/${encodeURIComponent(tk.id)}/dismiss`, {
                method: 'POST',
              });
              showToast('已忽略督察工单');
              await loadAiRail();
            } catch (err) {
              showToast(err.message);
              disBtn.disabled = false;
            }
          });
          acts.appendChild(disBtn);
          row.appendChild(acts);
        }
        tkBox.appendChild(row);
      }
    }
  }

  // Probes pane: protocol overview + legacy records (distinguish fetch error vs empty!)
  renderProtocolOverviewRail(byId('rail-probe-protocol-box'), probeOvRes, {
    onRefresh: () => loadAiRail(),
  });
  const pBox = byId('rail-probes-list');
  const probes = Array.isArray(probesRes?.records)
    ? probesRes.records
    : Array.isArray(probesRes?.items)
      ? probesRes.items
      : [];
  if (probesRes === null) {
    if (!pBox.childNodes.length) {
      pBox.appendChild(el('div', 'empty', '探针账本加载失败，未覆盖已有数据'));
    }
  } else {
    clear(pBox);
    if (!probes.length) {
      pBox.appendChild(el('div', 'empty', '暂无探针记录'));
    } else {
      for (const p of probes.slice(0, 15)) {
        const row = el('div', 'rail-list-item');
        const top = el('div', 'row-between');
        top.appendChild(el('b', 'mono', `${p.op_slug || ''} · ${p.target_signature || p.probe_kind}`));
        if (p.is_noise_only) top.appendChild(tagEl('纯噪声', 'c-muted'));
        row.appendChild(top);
        const rm = p.raw_metrics || {};
        const mParts = [];
        if (p.score !== null && p.score !== undefined) mParts.push(`分 ${fmtNum(p.score, 2)}`);
        if (p.hv !== null && p.hv !== undefined) mParts.push(`h/v ${fmtNum(p.hv, 3)}`);
        if (rm.paired_delta_score !== null && rm.paired_delta_score !== undefined) {
          const s = Number(rm.paired_delta_score);
          mParts.push(`配对Δ分 ${s >= 0 ? '+' : ''}${fmtNum(s, 2)}`);
        }
        if (rm.paired_delta_hv !== null && rm.paired_delta_hv !== undefined) {
          const h = Number(rm.paired_delta_hv);
          mParts.push(`配对Δhv ${h >= 0 ? '+' : ''}${fmtNum(h, 4)}`);
        }
        if (mParts.length) row.appendChild(el('span', 'mono', mParts.join(' · ')));
        if (p.conclusion) row.appendChild(el('span', '', p.conclusion));
        pBox.appendChild(row);
      }
    }
  }

  // Memory pane
  const mBox = byId('rail-memory-list');
  clear(mBox);
  if (state.aiMode === 'private' && state.councilData?.note) {
    const row = el('div', 'rail-list-item');
    row.appendChild(el('b', '', '个人约定'));
    row.appendChild(el('span', '', state.councilData.note));
    mBox.appendChild(row);
  }
  const info = el('div', 'rail-list-item');
  info.appendChild(el('b', '', 'MCP 实时注入上下文'));
  info.appendChild(
    el('span', '', `生效指令 ${activeDirs.length} 条 · 待审 ${pendingDirs.length} 条 · 探针 ${probes.length} 条`),
  );
  mBox.appendChild(info);

  if (state.aiOpSlug && dosRes) {
    const dos = dosRes?.dossier || {};
    const lf = dos.local_frontier || null;
    if (lf && (lf.opt_tag || lf.working_rev != null || lf.active_direction)) {
      const fCard = el('div', 'rail-list-item');
      fCard.appendChild(
        el(
          'b',
          '',
          `本地工作前沿 · ${lf.opt_tag || 'wip'}（${lf.momentum || 'exploring'}）`,
        ),
      );
      fCard.appendChild(
        el(
          'span',
          'mono',
          `working_rev=${lf.working_rev ?? '—'} · base_rev=${lf.hub_base_rev ?? 0} · seq #${lf.frontier_seq ?? 0}`,
        ),
      );
      if (lf.active_direction) {
        fCard.appendChild(el('span', '', `方向：${lf.active_direction}`));
      }
      if (lf.need_help) {
        fCard.appendChild(el('span', '', `求助：${lf.need_help}`));
      }
      mBox.appendChild(fCard);
    }
    const hmap = Array.isArray(dos.headroom_map) ? dos.headroom_map : [];
    const hyps = Array.isArray(dos.hypotheses) ? dos.hypotheses : [];
    if (hmap.length) {
      const hCard = el('div', 'rail-list-item');
      hCard.appendChild(el('b', '', `Headroom 空间图（${hmap.length}）`));
      for (const h of hmap.slice(0, 5)) {
        hCard.appendChild(
          el('span', 'mono', `${h.path || h.size_band || '—'} · 空间 ${h.headroom_pts ?? '—'} pts`),
        );
      }
      mBox.appendChild(hCard);
    }
    if (hyps.length) {
      const yCard = el('div', 'rail-list-item');
      yCard.appendChild(el('b', '', `假设台账（${hyps.length}）`));
      for (const y of hyps.slice(0, 5)) {
        yCard.appendChild(
          el('span', '', `[${y.status || 'proposed'}] ${y.key || y.mechanism || ''}`),
        );
      }
      mBox.appendChild(yCard);
    }
  }
}

export async function loadAiView(opts = {}) {
  if (opts.opSlug !== undefined) state.aiOpSlug = opts.opSlug || '';
  syncAiOpSelectors();
  if (opts.prefillPrompt) {
    byId('ai-input').value = opts.prefillPrompt;
  }
  await Promise.all([loadAiConversation(), loadAiRail()]);
}

export function initAi() {
  byId('ai-op-select').addEventListener('change', async (e) => {
    state.aiOpSlug = e.target.value;
    state.councilThreadId = null;
    await loadAiView();
  });

  document.querySelectorAll('#ai-mode-seg button').forEach((b) => {
    b.addEventListener('click', async () => {
      state.aiMode = b.dataset.mode;
      document.querySelectorAll('#ai-mode-seg button').forEach((x) => x.classList.toggle('active', x === b));
      await loadAiView();
    });
  });

  byId('btn-ai-council').addEventListener('click', () => {
    state.aiDeepCouncil = !state.aiDeepCouncil;
    byId('btn-ai-council').classList.toggle('on', state.aiDeepCouncil);
    showToast(state.aiDeepCouncil ? '已开启三顾问深度会诊' : '已切回极速单指挥官');
  });

  byId('ai-thread-select').addEventListener('change', async (e) => {
    state.councilThreadId = e.target.value;
    await loadAiConversation();
  });

  byId('btn-ai-new-thread').addEventListener('click', async () => {
    try {
      const created = await councilFetch('/threads', 'POST', {
        op_slug: state.aiOpSlug || '',
        bucket_key: '',
      });
      state.councilThreadId = created.thread_id || created.id;
      await loadAiConversation();
      showToast('已创建新私密会话');
    } catch (err) {
      showToast(err.message);
    }
  });

  byId('btn-edit-note').addEventListener('click', async () => {
    if (!state.councilThreadId || !state.councilData?.evidence) return;
    const next = window.prompt('输入个人约定（同一范围新会话自动沿用）', state.councilData?.note || '');
    if (next === null) return;
    try {
      await councilFetch(`/threads/${encodeURIComponent(state.councilThreadId)}/memory`, 'PUT', {
        note: next,
        confirmed: true,
        revision: state.councilData?.revision || 0,
        evidence: state.councilData.evidence,
      });
      await loadAiView();
      showToast('个人约定已更新');
    } catch (err) {
      showToast(err.message);
    }
  });

  document.querySelectorAll('#ai-quick-prompts button').forEach((b) => {
    b.addEventListener('click', () => {
      byId('ai-input').value = b.dataset.q || '';
      byId('ai-input').focus();
    });
  });

  byId('ai-input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      byId('ai-composer-form').requestSubmit();
    }
  });

  byId('ai-composer-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const inp = byId('ai-input');
    const content = inp.value.trim();
    if (!content) return;
    const sendBtn = byId('btn-ai-send');
    sendBtn.disabled = true;
    try {
      if (state.aiMode === 'private') {
        if (!state.councilThreadId) {
          const created = await councilFetch('/threads', 'POST', {
            op_slug: state.aiOpSlug || '',
            bucket_key: '',
          });
          state.councilThreadId = created.thread_id || created.id;
          await loadAiConversation();
        }
        const participants = state.aiDeepCouncil
          ? ['probe_analyst', 'supervisor', 'commander']
          : ['commander'];
        await councilFetch(`/threads/${encodeURIComponent(state.councilThreadId)}/rounds`, 'POST', {
          question: content,
          participants,
          request_id: requestId(),
          revision: state.councilData?.revision || 0,
          evidence: state.councilData?.evidence || '',
        });
        inp.value = '';
        await loadAiConversation();
      } else {
        const tid = state.aiThreadId || (await ensureTeamThread(state.aiOpSlug));
        await apiFetch(`/api/v1/command-center/threads/${encodeURIComponent(tid)}/messages`, {
          method: 'POST',
          body: JSON.stringify({
            content,
            focus_op_slug: state.aiOpSlug || null,
            intent: 'ask_status',
            request_command: Boolean(state.isCaptain),
          }),
        });
        inp.value = '';
        await loadAiConversation();
      }
    } catch (err) {
      showToast(err.message);
    } finally {
      sendBtn.disabled = false;
    }
  });

  // Right rail tabs
  document.querySelectorAll('#ai-rail-seg button').forEach((b) => {
    b.addEventListener('click', () => {
      state.aiRailTab = b.dataset.rail;
      document.querySelectorAll('#ai-rail-seg button').forEach((x) => x.classList.toggle('active', x === b));
      ['orders', 'probes', 'memory'].forEach((k) => {
        byId(`rail-pane-${k}`).hidden = k !== state.aiRailTab;
      });
    });
  });

  byId('btn-open-new-task').addEventListener('click', () => {
    openNewTaskModal({ op_slug: state.aiOpSlug || state.ops[0]?.op_slug || '' });
  });

  byId('btn-ai-manual-ticket')?.addEventListener('click', async () => {
    const btn = byId('btn-ai-manual-ticket');
    const targetOp = state.aiOpSlug || state.ops[0]?.op_slug;
    if (!btn || !targetOp) {
      showToast('请先选择目标算子');
      return;
    }
    const note = window.prompt(`为 ${targetOp} 发起手动 AI 督察诊断（可选补充说明）：`, '');
    if (note === null) return;
    btn.disabled = true;
    try {
      await apiFetch('/api/v1/commander/tickets/manual', {
        method: 'POST',
        body: JSON.stringify({ op_slug: targetOp, note: note.trim().slice(0, 400) }),
      });
      showToast(`已为 ${targetOp} 发起督察诊断`);
      await loadAiRail();
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
    }
  });

  byId('btn-ai-scan-tickets')?.addEventListener('click', async () => {
    const btn = byId('btn-ai-scan-tickets');
    if (!btn) return;
    btn.disabled = true;
    try {
      const res = await apiFetch('/api/v1/commander/tickets/scan', { method: 'POST' });
      showToast(`异常巡检完成，新增 ${Number(res?.count ?? 0)} 条督察工单`);
      await loadAiRail();
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
    }
  });

  byId('btn-cancel-dir-form')?.addEventListener('click', () => {
    const f = byId('directive-create-form');
    if (f) f.hidden = true;
  });
  byId('directive-create-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const form = byId('directive-create-form');
    const subBtn = form?.querySelector('button[type="submit"]');
    const opSlug = byId('dir-create-op')?.value;
    const title = byId('dir-create-title')?.value.trim();
    if (!opSlug || !title) return;
    if (subBtn) subBtn.disabled = true;
    try {
      const prioRaw = byId('dir-create-priority')?.value;
      const prio = prioRaw ? Math.max(1, Math.min(200, Math.round(Number(prioRaw)))) : 100;
      await apiFetch('/api/v1/commander/directives', {
        method: 'POST',
        body: JSON.stringify({
          op_slug: opSlug,
          directive_kind: byId('dir-create-kind')?.value || 'REDIRECT',
          title,
          body: byId('dir-create-body')?.value.trim() || '',
          priority: Number.isFinite(prio) ? prio : 100,
        }),
      });
      form.reset();
      form.hidden = true;
      showToast('队长指令已下发并立即生效');
      await loadAiRail();
    } catch (err) {
      showToast(err.message);
    } finally {
      if (subBtn) subBtn.disabled = false;
    }
  });

  byId('btn-toggle-fact-form')?.addEventListener('click', () => {
    const f = byId('probe-fact-form');
    if (f) f.hidden = !f.hidden;
  });
  byId('btn-cancel-fact-form')?.addEventListener('click', () => {
    const f = byId('probe-fact-form');
    if (f) f.hidden = true;
  });
  byId('probe-fact-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const form = byId('probe-fact-form');
    const subBtn = form?.querySelector('button[type="submit"]');
    const opSlug = byId('fact-rec-op')?.value;
    const factText = byId('fact-rec-text')?.value.trim();
    if (!opSlug || !factText) return;
    if (subBtn) subBtn.disabled = true;
    try {
      await apiFetch('/api/v1/probes/facts', {
        method: 'POST',
        body: JSON.stringify({
          op_slug: opSlug,
          target_signature: byId('fact-rec-sig')?.value.trim() || '',
          fact_text: factText,
          confidence: byId('fact-rec-conf')?.value || 'high',
          status: 'verified',
        }),
      });
      form.reset();
      form.hidden = true;
      showToast('共享探针事实已写入');
      await loadAiRail();
    } catch (err) {
      showToast(err.message);
    } finally {
      if (subBtn) subBtn.disabled = false;
    }
  });

  byId('btn-toggle-handoff-form')?.addEventListener('click', () => {
    const f = byId('probe-handoff-form');
    if (f) f.hidden = !f.hidden;
  });
  byId('btn-cancel-handoff-form')?.addEventListener('click', () => {
    const f = byId('probe-handoff-form');
    if (f) f.hidden = true;
  });
  byId('btn-handoff-dryrun')?.addEventListener('click', async () => {
    const btn = byId('btn-handoff-dryrun');
    const subBtn = byId('probe-handoff-form')?.querySelector('button[type="submit"]');
    const raw = byId('probe-handoff-json')?.value.trim();
    if (!raw) return showToast('请先粘贴 A13 交接 JSON');
    if (btn) btn.disabled = true;
    if (subBtn) subBtn.disabled = true;
    try {
      const res = await runHandoffImport(raw, { dryRun: true });
      renderReserveOutcomeBanner(byId('probe-reserve-banner'), {
        kind: 'proceed',
        title: 'A13 交接预演通过（未写入）',
        message: `预计新增 ${res?.new ?? 0} 条 · 重复跳过 ${res?.duplicates ?? 0} 条`,
      });
    } catch (err) {
      showToast(err.message);
    } finally {
      if (btn) btn.disabled = false;
      if (subBtn) subBtn.disabled = false;
    }
  });
  byId('probe-handoff-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const form = byId('probe-handoff-form');
    const subBtn = form?.querySelector('button[type="submit"]');
    const dryBtn = byId('btn-handoff-dryrun');
    const raw = byId('probe-handoff-json')?.value.trim();
    if (!raw) return showToast('请先粘贴 A13 交接 JSON');
    if (subBtn) subBtn.disabled = true;
    if (dryBtn) dryBtn.disabled = true;
    try {
      const res = await runHandoffImport(raw, { dryRun: false });
      renderReserveOutcomeBanner(byId('probe-reserve-banner'), {
        kind: 'proceed',
        title: 'A13 交接已入账（待复核）',
        message: `新增 ${res?.new ?? 0} 条 · 重复跳过 ${res?.duplicates ?? 0} 条`,
      });
      form.reset();
      form.hidden = true;
      await loadAiRail();
    } catch (err) {
      showToast(err.message);
    } finally {
      if (subBtn) subBtn.disabled = false;
      if (dryBtn) dryBtn.disabled = false;
    }
  });

  byId('btn-toggle-probe-form').addEventListener('click', () => {
    const f = byId('probe-record-form');
    f.hidden = !f.hidden;
  });
  byId('btn-cancel-probe-form').addEventListener('click', () => {
    byId('probe-record-form').hidden = true;
  });
  byId('probe-record-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const form = byId('probe-record-form');
    const subBtn = form?.querySelector('button[type="submit"]');
    if (subBtn?.disabled) return;
    if (subBtn) subBtn.disabled = true;
    const banner = byId('probe-reserve-banner');
    const opSlug = byId('probe-rec-op').value;
    const scoreRaw = byId('probe-rec-score').value;
    const estRaw = byId('probe-rec-est').value;
    const hvRaw = byId('probe-rec-hv')?.value;
    const visRaw = byId('probe-rec-vis')?.value;
    const baseScoreRaw = byId('probe-rec-base-score')?.value;
    const baseHvRaw = byId('probe-rec-base-hv')?.value;
    const localProxyRaw = byId('probe-rec-local-proxy')?.value;
    const wbiRaw = byId('probe-rec-wbi')?.value;
    const nodeIdVal = byId('probe-rec-node')?.value.trim() || null;
    const parseOptNum = (raw, label, { nonNegative = false } = {}) => {
      if (raw === undefined || raw === null || String(raw).trim() === '') return null;
      const num = Number(raw);
      if (!Number.isFinite(num) || (nonNegative && num < 0)) {
        throw new Error(`${label}必须是${nonNegative ? '非负' : ''}有效数字`);
      }
      return num;
    };
    try {
      const scoreVal = parseOptNum(scoreRaw, '得分');
      const estVal = parseOptNum(estRaw, '隐藏估算');
      const hvVal = parseOptNum(hvRaw, 'h/v');
      const visVal = parseOptNum(visRaw, '可见分', { nonNegative: true });
      const baseScoreVal = parseOptNum(baseScoreRaw, '同节点基线分');
      const baseHvVal = parseOptNum(baseHvRaw, '同节点基线 h/v');
      const localProxyVal = parseOptNum(localProxyRaw, '本地代理', { nonNegative: true });
      const wbiVal = parseOptNum(wbiRaw, '大桶带宽比', { nonNegative: true });
      const reserved = await apiFetch('/api/v1/probes/reserve', {
        method: 'POST',
        body: JSON.stringify({
          op_slug: opSlug,
          probe_kind: byId('probe-rec-kind').value,
          target_signature: byId('probe-rec-sig').value.trim(),
        }),
      });
      const outcome = classifyReserveResponse(reserved);
      if (!outcome.canComplete) {
        // Strict D04 / H11: never use existing_record.id for completion; preserve user input!
        renderReserveOutcomeBanner(banner, outcome);
        showToast(outcome.title);
        return;
      }
      const completed = await apiFetch('/api/v1/probes/complete', {
        method: 'POST',
        body: JSON.stringify({
          probe_id: outcome.probeId,
          status: 'completed',
          score: scoreVal,
          est_hid: estVal,
          hv: hvVal,
          vis_score: visVal,
          baseline_score: baseScoreVal,
          baseline_hv: baseHvVal,
          node_id: nodeIdVal,
          local_proxy: localProxyVal,
          w_bi_ratio: wbiVal,
          conclusion: byId('probe-rec-conclusion').value.trim(),
        }),
      });
      const verified = verifyCompleteResponse(completed, outcome.probeId, opSlug);
      if (!verified.ok) {
        renderReserveOutcomeBanner(banner, {
          kind: 'error',
          title: '回填未获服务端确认',
          message: verified.reason,
        });
        showToast(verified.reason);
        return;
      }
      renderReserveOutcomeBanner(banner, null);
      form.hidden = true;
      form.reset();
      showToast(`探针结果已确认入账（状态：${verified.status}，待验收）`);
      await loadAiRail();
    } catch (err) {
      renderReserveOutcomeBanner(banner, {
        kind: 'error',
        title: '提交失败（已保留表单输入）',
        message: err.message,
      });
      showToast(err.message);
    } finally {
      if (subBtn) subBtn.disabled = false;
    }
  });
}
