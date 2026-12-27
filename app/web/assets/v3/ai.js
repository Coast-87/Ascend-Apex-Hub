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
  svgEl,
  tagEl,
  taskStatusMeta,
  updateTaskBadge,
} from './api.js?v=13';
import { renderMarkdown } from '../markdown.js';
import { openNewTaskModal } from './modals.js?v=13';
import {
  classifyReserveResponse,
  renderProtocolOverviewRail,
  renderReserveOutcomeBanner,
  verifyCompleteResponse,
} from './probe-tasks.js?v=13';
import { runHandoffImport } from './research.js?v=13';

let aiPollTimer = null;
let aiLoadSeq = 0;
let railSeq = 0;
let sending = false;

// No draft or verification choice is stored in the browser across sessions.
const drafts = new Map();
function draftKey() {
  return JSON.stringify([state.workspaceEpoch, state.aiOpSlug, state.aiMode,
    state.aiMode === 'private' ? state.councilThreadId : null]);
}

function changeConversation(change) {
  const input = byId('ai-input');
  if (input.value) drafts.set(draftKey(), input.value);
  else drafts.delete(draftKey());
  change();
  input.value = drafts.get(draftKey()) || '';
  byId('ai-request-command').checked = false;
}

const evidenceChoices = new Map();

function syncSendButton() {
  const privatePending = state.aiMode === 'private' && !state.councilData?.evidence;
  byId('btn-ai-send').disabled = sending || privatePending || state.activeWorkspace?.role === 'reader';
}

function renderPersonalNote() {
  const box = byId('rail-memory-list');
  box.querySelector('.personal-note')?.remove();
  if (state.aiMode !== 'private' || !state.councilData?.note) return;
  const row = el('div', 'rail-list-item personal-note');
  row.appendChild(el('b', '', state.councilData.note_current ? '个人约定' : '个人约定 · 证据已变更'));
  row.appendChild(el('span', '', state.councilData.note));
  box.prepend(row);
}

function modelError(message) {
  return String(message).includes('EXTERNAL_GATE_DISABLED')
    ? '当前空间暂停外部模型调用，未向模型发送材料。'
    : message;
}

export function stopAiPoll() {
  ++aiLoadSeq;
  ++railSeq;
  clearTimeout(aiPollTimer);
  aiPollTimer = null;
  byId('ai-request-command').checked = false;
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
    const prev = id === 'ai-op-select' ? state.aiOpSlug :
      sel.closest('form')?.hidden ? state.aiOpSlug : sel.value || state.aiOpSlug;
    clear(sel);
    if (id === 'ai-op-select') {
      const g = el('option', '', state.ops.length ? `全局 ${state.ops.length} 题` : '全局');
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
  if (card.round_id && !card.task_id && onPromote) {
    if (state.isCaptain) {
      const btnEdit = el('button', 'btn-soft', '微调');
      btnEdit.type = 'button';
      btnEdit.addEventListener('click', () => openNewTaskModal(card));
      actions.appendChild(btnEdit);
    }
    const btnGo = el('button', 'btn-primary', '转为团队工单');
    btnGo.type = 'button';
    btnGo.addEventListener('click', async () => {
      btnGo.disabled = true;
      await onPromote(card.round_id, btnGo, wrap);
    });
    actions.appendChild(btnGo);
  } else if (card.task_id && card.approval_status === 'pending' && state.isCaptain && onApprove) {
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
    stream.appendChild(el('div', 'empty', '还没有团队消息。选择算子后，可以在这里讨论实验方案。'));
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
          pBody.appendChild(el('div', 'ai-text', modelError(m.error_message)));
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
      body.appendChild(el('div', 'ai-text', modelError(m.error_message)));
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
      const statuses = { running: '查证中', queued: '已排队', stale: '证据已变更', cancelled: '已取消', failed: '推演失败' };
      body.appendChild(tagEl(statuses[r.status] || r.status, 'c-orange'));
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
      body.appendChild(meta);
      if (ans.error) body.appendChild(el('div', 'ai-text c-red', modelError(ans.error)));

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
                const result = await councilFetch(`/rounds/${encodeURIComponent(roundId)}/promote-task`, 'POST', {});
                cardEl.classList.add('done');
                btn.textContent = result.task?.approval_status === 'pending' ? '已提交待审' : '已转工单';
                showToast(btn.textContent);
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

async function findTeamThread(opSlug) {
  const res = await apiFetch('/api/v1/command-center/threads');
  const threads = Array.isArray(res?.items) ? res.items : [];
  const target = threads.find((t) => (t.focus_op_slug || '') === (opSlug || ''));
  return target?.id;
}

async function createTeamThread(opSlug) {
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
  // Reading the console should not create a new shared thread, especially for readers.
  const threadId = await findTeamThread(state.aiOpSlug);
  if (seq !== aiLoadSeq) return;
  const detail = threadId
    ? await apiFetch(`/api/v1/command-center/threads/${encodeURIComponent(threadId)}`)
    : null;
  if (seq !== aiLoadSeq) return;
  state.aiThreadId = threadId || null;
  const msgs = Array.isArray(detail?.messages) ? detail.messages : [];
  renderTeamMessages(msgs);
  const pending = msgs.some((m) => m.processing_status === 'queued' || m.processing_status === 'running');
  scheduleAiPoll(pending);
}

async function loadPrivateConversation(seq) {
  const qs = new URLSearchParams();
  if (state.aiOpSlug) qs.set('op_slug', state.aiOpSlug);
  if (state.councilThreadId) qs.set('thread_id', state.councilThreadId);
  const data = await councilFetch(`?${qs}`);
  if (seq !== aiLoadSeq) return;
  state.councilData = data;
  const id = data?.thread_id || null;
  if (id !== state.councilThreadId) {
    // A scope can resolve to an existing private thread on its first read.
    const unsaved = !state.councilThreadId && byId('ai-input').value;
    changeConversation(() => { state.councilThreadId = id; });
    if (unsaved) byId('ai-input').value = unsaved;
  }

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
  renderPersonalNote();
  scheduleAiPoll((data?.rounds || []).some((r) => r.status === 'queued' || r.status === 'running'));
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
  clearTimeout(aiPollTimer);
  try {
    if (state.aiMode === 'private') {
      await loadPrivateConversation(seq);
    } else {
      byId('ai-thread-select').hidden = true;
      byId('btn-ai-new-thread').hidden = true;
      byId('btn-edit-note').hidden = true;
      await loadTeamConversation(seq);
    }
  } catch (err) {
    if (seq !== aiLoadSeq) return;
    if (state.aiMode === 'private') {
      state.councilData = null;
      byId('btn-edit-note').hidden = true;
      renderPersonalNote();
    } else {
      state.aiThreadId = null;
    }
    byId('ai-chat-stream').replaceChildren(el('div', 'empty', `会话加载失败：${err.message}`));
    showToast(err.message);
  } finally {
    if (seq === aiLoadSeq) syncSendButton();
  }
}

function renderTaskEvidence(row, taskId, result, approveButton) {
  const key = `${state.workspaceEpoch}:${taskId}`;
  const previous = evidenceChoices.get(key);
  const refs = new Map();
  const add = (id, label, required = false) => {
    if (typeof id !== 'string' || !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(id)) return;
    if (!refs.has(id)) refs.set(id, { label, required });
  };
  // A task bound to a run or probe must include those anchors. The API verifies
  // all references against the workspace, operator, task and persisted results.
  add(result.probe_id, '探针', true);
  add(result.run_id, '实验', true);
  add(result.distillation_report_id, '蒸馏报告');
  if (Array.isArray(result.evidence_refs)) {
    for (const id of result.evidence_refs) add(id, '关联证据');
  }
  if (result.summary) row.appendChild(el('span', '', result.summary));
  if (!refs.size) {
    row.appendChild(el('span', 'lbl c-orange', '尚无可核验的关联证据，请等待回填或退回。'));
    approveButton.disabled = true;
    return () => [];
  }
  const details = el('details', 'task-evidence');
  const summary = el('summary', 'lbl');
  details.appendChild(summary);
  const checks = [];
  const selected = () => checks.filter((c) => c.checked).map((c) => c.value);
  const update = () => {
    const count = selected().length;
    approveButton.disabled = count === 0 || count > 30;
    summary.textContent = `验收证据 · 已选 ${count} / ${refs.size}${count > 30 ? '（最多 30 条）' : ''}`;
  };
  for (const [id, { label, required }] of refs) {
    const line = el('label', 'toolbar-group lbl');
    const check = el('input');
    check.type = 'checkbox';
    check.value = id;
    check.checked = required || !previous || previous.has(id);
    check.disabled = required;
    check.addEventListener('change', () => {
      evidenceChoices.set(key, new Set(selected()));
      update();
    });
    line.append(check, `${label}${required ? '（必选）' : ''} ${id}`);
    checks.push(check);
    details.appendChild(line);
  }
  update();
  row.appendChild(details);
  return selected;
}

const LANES = [
  { id: 'review', title: '待审批', statuses: ['proposed'], icon: 'clipboard-list', empty: '暂无待审工单' },
  { id: 'work', title: '排队与执行', statuses: ['queued', 'acknowledged', 'running'], icon: 'activity', empty: '暂无排队或执行中的工单' },
  { id: 'check', title: '核验与阻塞', statuses: ['waiting_evidence', 'blocked'], icon: 'shield-check', empty: '暂无待核验或阻塞的工单' },
];

function buildLanes(root, tasks) {
  const lanes = new Map();
  for (const lane of LANES) {
    const count = tasks.filter((t) => lane.statuses.includes(t.status)).length;
    const box = el('section', `order-lane lane-${lane.id}`);
    const heading = el('h2', '', lane.title);
    heading.append(el('span', 'order-count', count));
    box.append(heading);
    if (!count) {
      const empty = el('div', 'lane-empty');
      const icon = svgEl('svg', { class: 'ic', 'aria-hidden': 'true' });
      icon.append(svgEl('use', { href: `/manage/assets/apex-symbols.svg?v=2#${lane.icon}` }));
      empty.append(icon, lane.empty);
      box.append(empty);
    }
    for (const status of lane.statuses) lanes.set(status, box);
    root.append(box);
  }
  return lanes;
}

function taskSummary(t) {
  const row = el('article', 'rail-list-item order-card');
  const top = el('div', 'row-between');
  const sm = taskStatusMeta(t.status);
  top.append(el('span', 'mono order-op', t.op_slug), tagEl(sm.label, sm.cls));
  row.append(top, el('h3', '', t.title));
  if (t.goal && t.goal !== t.title) row.append(el('p', '', t.goal));
  const brief = el('details', 'order-details');
  brief.append(el('summary', '', '工单详情'));
  for (const [label, value] of [
    ['优先级', t.priority], ['创建人', t.created_by], ['类型', t.task_kind],
    ['验证假设', t.hypothesis], ['目标路径', t.target_path], ['预期信号', t.expected_signal],
    ['终止条件', t.abort_rule], ['阻塞原因', t.status === 'blocked' && t.result?.summary],
  ]) {
    if (!value) continue;
    const line = el('div');
    line.append(el('b', '', label), document.createTextNode(String(value)));
    brief.append(line);
  }
  row.append(brief);
  return row;
}

export async function loadAiRail() {
  const epoch = state.workspaceEpoch;
  const request = ++railSeq;
  const qsOp = state.aiOpSlug ? `&op_slug=${encodeURIComponent(state.aiOpSlug)}` : '';
  const overviewQs = state.aiOpSlug ? `?op_slug=${encodeURIComponent(state.aiOpSlug)}` : '';
  const dirPendingQs = state.aiOpSlug
    ? `?op_slug=${encodeURIComponent(state.aiOpSlug)}&status=pending_approval`
    : '?status=pending_approval';
  const dirActiveQs = state.aiOpSlug
    ? `?op_slug=${encodeURIComponent(state.aiOpSlug)}&status=active`
    : '?status=active';
  const [tasksRes, probesRes, pendingDirsRes, activeDirsRes, ticketsRes, dosRes, probeOvRes] = await Promise.all([
    apiGetOptional(`/api/v1/command-center/tasks?board_only=true&limit=150${qsOp}`),
    apiGetOptional(`/api/v1/probes${overviewQs}`),
    apiGetOptional(`/api/v1/commander/directives${dirPendingQs}`),
    apiGetOptional(`/api/v1/commander/directives${dirActiveQs}`),
    apiGetOptional('/api/v1/commander/tickets'),
    state.aiOpSlug
      ? apiGetOptional(`/api/v1/workflow/ops/${encodeURIComponent(state.aiOpSlug)}/dossier`)
      : Promise.resolve(null),
    apiGetOptional(`/api/v1/command-center/probe-overview${overviewQs}`),
  ]);
  if (epoch !== state.workspaceEpoch || request !== railSeq) return;
  state.probeOverview = probeOvRes;
  const policyNote = byId('ai-policy-note');
  policyNote.hidden = probeOvRes?.external_enabled !== false && state.activeWorkspace?.role !== 'reader';
  policyNote.textContent = state.activeWorkspace?.role === 'reader'
    ? '当前账号仅可查看团队消息。'
    : '外部模型调用已暂停，仍可查看会话、管理工单和复核探针。';

  // Orders pane
  byId('btn-open-new-task').hidden = !state.isCaptain;
  if (byId('btn-ai-scan-tickets')) byId('btn-ai-scan-tickets').hidden = !state.isCaptain;
  if (byId('btn-ai-manual-ticket')) byId('btn-ai-manual-ticket').hidden = !state.isCaptain;
  if (byId('btn-toggle-fact-form')) byId('btn-toggle-fact-form').hidden = !state.isCaptain;
  updateTaskBadge(tasksRes);
  const tasks = Array.isArray(tasksRes?.items) ? tasksRes.items : [];
  const pendingDirs = Array.isArray(pendingDirsRes?.items) ? pendingDirsRes.items : [];
  const activeDirs = Array.isArray(activeDirsRes?.items) ? activeDirsRes.items : [];
  const allTickets = Array.isArray(ticketsRes?.items) ? ticketsRes.items : [];
  const openTickets = allTickets.filter(
    (tk) =>
      ['open', 'running', 'pending_approval', 'failed'].includes(String(tk.status || '').toLowerCase()) &&
      (!state.aiOpSlug || tk.op_slug === state.aiOpSlug),
  );
  const metaParts = [
    tasksRes ? `${tasks.length === 150 ? '前 ' : ''}${tasks.length} 份工单` : '工单不可用',
    activeDirsRes ? `${activeDirs.length} 生效指令` : '指令不可用',
  ];
  if (pendingDirs.length) metaParts.push(`${pendingDirs.length} 待审`);
  if (!pendingDirsRes) metaParts.push('待审指令不可用');
  if (openTickets.length) metaParts.push(`${openTickets.length} 督察单`);
  if (!ticketsRes) metaParts.push('督察单不可用');
  byId('rail-order-meta').textContent = metaParts.join(' · ');
  const oBox = byId('rail-orders-list');
  const expanded = new Set(Array.from(oBox.querySelectorAll('details[open]'),
    (node) => node.closest('article').dataset.id + ':' + node.className));
  clear(oBox);
  if (!tasksRes) {
    oBox.appendChild(el('div', 'empty', '工单加载失败，请刷新重试'));
  } else {
    const lanes = buildLanes(oBox, tasks);
    for (const t of tasks) {
      const lane = lanes.get(t.status);
      if (!lane) continue;
      const row = taskSummary(t);
      row.dataset.id = t.id;
      const foot = el('footer', 'row-between');
      const owner = el('span', '', t.target_agent_id || '待分配');
      if (!t.target_agent_id) owner.title = t.task_kind;
      foot.append(owner, el('span', '', fmtRelativeAge(t.updated_at)));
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
        const selectedEvidence = renderTaskEvidence(row, t.id, t.result || {}, vOk);
        const vFail = el('button', 'btn-link c-red', '退回');
        vFail.type = 'button';
        const runVerify = async (passed) => {
          if (vFail.disabled) return;
          vOk.disabled = true;
          vFail.disabled = true;
          try {
            await apiFetch(`/api/v1/command-center/tasks/${encodeURIComponent(t.id)}/verify`, {
              method: 'POST',
              body: JSON.stringify({
                verified: passed,
                summary: passed ? '队长人工验收通过' : '证据不足，退回重验',
                evidence_refs: passed ? selectedEvidence() : [],
              }),
            });
            evidenceChoices.delete(`${epoch}:${t.id}`);
            showToast(passed ? '工单已验收通过' : '工单已退回');
            await loadAiRail();
          } catch (err) {
            showToast(err.message);
            vOk.disabled = selectedEvidence().length === 0 || selectedEvidence().length > 30;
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
      for (const detail of row.querySelectorAll('details')) {
        detail.open = expanded.has(t.id + ':' + detail.className);
      }
      lane.appendChild(row);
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
        const clearBtn = el('button', 'btn-link c-red', '驳回本批');
        clearBtn.type = 'button';
        clearBtn.addEventListener('click', () => {
          const scopeText = state.aiOpSlug ? `${state.aiOpSlug} 的` : '全空间';
          const ids = pendingDirs.map((d) => d.id).slice(0, 200);
          if (!window.confirm(`确定驳回${scopeText}当前列表中的 ${ids.length} 条待审批 AI 指令吗？`)) return;
          clearBtn.disabled = true;
          apiFetch('/api/v1/commander/directives/bulk-action', {
            method: 'POST',
            body: JSON.stringify({ action: 'reject', op_slug: state.aiOpSlug || null, directive_ids: ids }),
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
      for (const d of pendingDirs) {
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
      adBox.appendChild(el('div', 'empty', activeDirsRes ? '当前无生效中指令' : '生效指令加载失败'));
    } else {
      for (const d of activeDirs) {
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
      for (const tk of openTickets) {
        const row = el('div', 'rail-list-item');
        const top = el('div', 'row-between');
        top.appendChild(el('b', '', `${tk.op_slug || '全局'} · ${tk.trigger_kind || '异常'}`));
        top.appendChild(tagEl(tk.status || 'open', tk.status === 'failed' ? 'c-red' : 'c-blue'));
        row.appendChild(top);
        if (tk.resolution_summary) row.append(el('span', '', tk.resolution_summary));
        if (tk.summary) row.appendChild(el('span', '', tk.summary.slice(0, 140)));
        if (state.isCaptain) {
          const acts = el('div', 'toolbar-group');
          const disBtn = el('button', 'btn-link c-muted', '忽略');
          disBtn.type = 'button';
          if (['open', 'failed'].includes(tk.status)) {
            const runBtn = el('button', 'btn-link', '执行诊断');
            runBtn.type = 'button';
            runBtn.addEventListener('click', async () => {
              runBtn.disabled = true;
              disBtn.disabled = true;
              try {
                const result = await apiFetch(`/api/v1/commander/tickets/${encodeURIComponent(tk.id)}/run`, {
                  method: 'POST',
                  body: JSON.stringify({}),
                });
                showToast(result.stale_skipped ? '工单状态已变化，已跳过过期结果' : '督察诊断已完成');
                await loadAiRail();
              } catch (err) {
                showToast(modelError(err.message));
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
    pBox.replaceChildren(el('div', 'empty', '探针账本加载失败，请刷新重试'));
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
  renderPersonalNote();
  const info = el('div', 'rail-list-item');
  info.appendChild(el('b', '', 'MCP 实时注入上下文'));
  info.appendChild(
    el('span', '', `生效指令 ${activeDirsRes ? activeDirs.length : '—'} 条 · 待审 ${pendingDirsRes ? pendingDirs.length : '—'} 条 · 探针 ${probesRes ? probes.length : '—'} 条`),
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

function selectCommandPane(name) {
  state.aiRailTab = name;
  for (const button of document.querySelectorAll('#ai-rail-seg button')) {
    const selected = button.dataset.rail === name;
    button.setAttribute('aria-pressed', String(selected));
    byId(button.getAttribute('aria-controls')).hidden = !selected;
  }
  byId('view-ai').scrollTop = 0;
  if (name === 'chat') {
    const stream = byId('ai-chat-stream');
    stream.scrollTop = stream.scrollHeight;
  }
}

export async function loadAiView(opts = {}) {
  if (opts.chat || opts.prefillPrompt) selectCommandPane('chat');
  else if (opts.board) selectCommandPane('orders');
  if (opts.opSlug !== undefined && state.aiOpSlug !== opts.opSlug) {
    changeConversation(() => {
      state.aiOpSlug = opts.opSlug || '';
      state.aiThreadId = null;
      state.councilThreadId = null;
    });
    state.councilData = null;
    byId('ai-thread-select').hidden = true;
    byId('btn-edit-note').hidden = true;
    byId('ai-request-command').checked = false;
    clear(byId('rail-memory-list'));
    clear(byId('ai-chat-stream'));
  }
  const readOnly = state.activeWorkspace?.role === 'reader';
  byId('ai-input').disabled = readOnly;
  syncSendButton();
  byId('ai-command-label').hidden = !state.isCaptain || state.aiMode !== 'team';
  byId('ai-quick-prompts').hidden = readOnly;
  byId('btn-toggle-handoff-form').hidden = readOnly;
  byId('btn-toggle-probe-form').hidden = readOnly;
  byId('btn-ai-council').hidden = readOnly;
  byId('ai-mode-seg').querySelector('[data-mode="private"]').disabled = readOnly;
  syncAiOpSelectors();
  if (opts.prefillPrompt) {
    byId('ai-request-command').checked = false;
    byId('ai-input').value = opts.prefillPrompt;
  }
  await Promise.all([loadAiConversation(), loadAiRail()]);
  if (opts.prefillPrompt && state.activeView === 'ai') byId('ai-input').focus();
}

export function initAi() {
  const command = byId('ai-request-command');

  byId('ai-op-select').addEventListener('change', async (e) => {
    await loadAiView({ opSlug: e.target.value });
  });

  const switchMode = (mode) => {
    changeConversation(() => { state.aiMode = mode; });
    clear(byId('ai-chat-stream'));
    clear(byId('rail-memory-list'));
    if (mode === 'team') state.aiDeepCouncil = false;
    byId('btn-ai-council').classList.toggle('on', state.aiDeepCouncil);
    byId('btn-ai-council').setAttribute('aria-pressed', String(state.aiDeepCouncil));
    document.querySelectorAll('#ai-mode-seg button').forEach((x) => {
      x.classList.toggle('active', x.dataset.mode === mode);
    });
    return loadAiView();
  };
  document.querySelectorAll('#ai-mode-seg button').forEach((b) => {
    b.addEventListener('click', () => switchMode(b.dataset.mode));
  });

  byId('btn-ai-council').addEventListener('click', async () => {
    // The participants list belongs to private council rounds only.
    state.aiDeepCouncil = !state.aiDeepCouncil;
    await switchMode('private');
    showToast(state.aiDeepCouncil ? '已选择私密推演的三顾问模式' : '已切回单顾问模式');
  });

  byId('ai-thread-select').addEventListener('change', async (e) => {
    changeConversation(() => { state.councilThreadId = e.target.value; });
    state.councilData = null;
    syncSendButton();
    clear(byId('ai-chat-stream'));
    renderPersonalNote();
    await loadAiConversation();
  });

  byId('btn-ai-new-thread').addEventListener('click', async (e) => {
    const button = e.currentTarget;
    const seq = aiLoadSeq;
    button.disabled = true;
    try {
      const created = await councilFetch('/threads', 'POST', {
        op_slug: state.aiOpSlug || '',
        bucket_key: '',
      });
      if (seq !== aiLoadSeq || state.aiMode !== 'private') return;
      changeConversation(() => { state.councilThreadId = created.thread_id; });
      state.councilData = null;
      syncSendButton();
      clear(byId('ai-chat-stream'));
      await loadAiConversation();
      showToast('已创建新私密会话');
    } catch (err) {
      showToast(err.message);
    } finally {
      button.disabled = false;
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
      command.checked = false;
      byId('ai-input').value = b.dataset.q || '';
      byId('ai-input').focus();
    });
  });

  byId('ai-input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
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
    if (sendBtn.disabled) return;
    const opSlug = state.aiOpSlug;
    const mode = state.aiMode;
    const epoch = state.workspaceEpoch;
    let threadId = state.councilThreadId;
    const deep = state.aiDeepCouncil;
    const requestCommand = state.isCaptain && command.checked;
    const unchanged = () =>
      opSlug === state.aiOpSlug && mode === state.aiMode && epoch === state.workspaceEpoch &&
      (mode !== 'private' || threadId === state.councilThreadId);
    sending = true;
    syncSendButton();
    try {
      if (state.aiMode === 'private') {
        if (!state.councilThreadId) {
          const created = await councilFetch('/threads', 'POST', {
            op_slug: opSlug || '',
            bucket_key: '',
          });
          if (!unchanged()) return;
          threadId = created.thread_id;
          drafts.delete(draftKey());
          state.councilThreadId = threadId;
          state.councilData = null;
          await loadAiConversation();
          if (!unchanged() || !state.councilData?.evidence) return;
        }
        const participants = deep
          ? ['probe_analyst', 'supervisor', 'commander']
          : ['commander'];
        await councilFetch(`/threads/${encodeURIComponent(threadId)}/rounds`, 'POST', {
          question: content,
          participants,
          request_id: requestId(),
          revision: state.councilData?.revision || 0,
          evidence: state.councilData?.evidence || '',
        });
      } else {
        let tid = state.aiThreadId || (await findTeamThread(opSlug));
        if (!unchanged()) return;
        if (!tid) tid = await createTeamThread(opSlug);
        if (!unchanged()) return;
        await apiFetch(`/api/v1/command-center/threads/${encodeURIComponent(tid)}/messages`, {
          method: 'POST',
          body: JSON.stringify({
            content,
            focus_op_slug: opSlug || null,
            intent: 'ask_status',
            request_command: requestCommand,
          }),
        });
      }
      if (!unchanged()) return;
      command.checked = false;
      if (inp.value.trim() === content) {
        inp.value = '';
        drafts.delete(draftKey());
      }
      await loadAiConversation();
    } catch (err) {
      showToast(modelError(err.message));
    } finally {
      sending = false;
      syncSendButton();
    }
  });

  for (const button of document.querySelectorAll('#ai-rail-seg button')) {
    button.addEventListener('click', () => selectCommandPane(button.dataset.rail));
  }

  byId('btn-open-new-task').addEventListener('click', () => {
    openNewTaskModal({ op_slug: state.aiOpSlug || state.ops[0]?.op_slug || '' });
  });

  byId('btn-ai-manual-ticket')?.addEventListener('click', async () => {
    const btn = byId('btn-ai-manual-ticket');
    const targetOp = state.aiOpSlug;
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
      showToast(modelError(err.message));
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
      syncAiOpSelectors();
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
      syncAiOpSelectors();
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
      syncAiOpSelectors();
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
      syncAiOpSelectors();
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
