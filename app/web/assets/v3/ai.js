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
} from './api.js';
import { renderMarkdown } from '../markdown.js';
import { openNewTaskModal } from './modals.js';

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
  for (const id of ['ai-op-select', 'probe-rec-op']) {
    const sel = byId(id);
    if (!sel) continue;
    const prev = id === 'ai-op-select' ? state.aiOpSlug : sel.value;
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
    sel.value = prev || '';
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
  const qsOp = state.aiOpSlug ? `?op_slug=${encodeURIComponent(state.aiOpSlug)}&limit=25` : '?limit=25';
  const [tasksRes, probesRes] = await Promise.all([
    apiGetOptional(`/api/v1/command-center/tasks${qsOp}`),
    apiGetOptional(`/api/v1/probes${qsOp}`),
  ]);

  // Orders pane
  byId('btn-open-new-task').hidden = !state.isCaptain;
  const tasks = Array.isArray(tasksRes?.items) ? tasksRes.items : [];
  const activeTasks = tasks.filter((t) =>
    ['proposed', 'queued', 'acknowledged', 'running', 'waiting_evidence', 'blocked'].includes(t.status),
  );
  byId('rail-order-meta').textContent = `${activeTasks.length} 进行中`;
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
      if (t.approval_status === 'pending' && state.isCaptain) {
        const b = el('button', 'btn-link', '批准');
        b.type = 'button';
        b.addEventListener('click', async () => {
          try {
            await apiFetch(`/api/v1/command-center/tasks/${encodeURIComponent(t.id)}/approval`, {
              method: 'POST',
              body: JSON.stringify({ approved: true, reason: '批准执行' }),
            });
            showToast('工单已批准');
            await loadAiRail();
          } catch (err) {
            showToast(err.message);
          }
        });
        foot.appendChild(b);
      }
      row.appendChild(foot);
      oBox.appendChild(row);
    }
  }

  // Probes pane
  const probes = Array.isArray(probesRes?.records)
    ? probesRes.records
    : Array.isArray(probesRes?.items)
      ? probesRes.items
      : [];
  const pBox = byId('rail-probes-list');
  clear(pBox);
  if (!probes.length) {
    pBox.appendChild(el('div', 'empty', '暂无探针记录'));
  } else {
    for (const p of probes.slice(0, 15)) {
      const row = el('div', 'rail-list-item');
      row.appendChild(el('b', 'mono', `${p.op_slug || ''} · ${p.target_signature || p.probe_kind}`));
      row.appendChild(el('span', '', p.conclusion || `得分 ${fmtNum(p.score, 1)}`));
      pBox.appendChild(row);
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
  const dirRes = await apiGetOptional(
    `/api/v1/commander/directives${state.aiOpSlug ? `?op_slug=${encodeURIComponent(state.aiOpSlug)}` : ''}`,
  );
  const dirs = Array.isArray(dirRes?.items) ? dirRes.items : [];
  const info = el('div', 'rail-list-item');
  info.appendChild(el('b', '', 'MCP 实时注入上下文'));
  info.appendChild(el('span', '', `生效指令 ${dirs.length} 条 · 探针 ${probes.length} 条`));
  mBox.appendChild(info);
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

  byId('btn-toggle-probe-form').addEventListener('click', () => {
    const f = byId('probe-record-form');
    f.hidden = !f.hidden;
  });
  byId('btn-cancel-probe-form').addEventListener('click', () => {
    byId('probe-record-form').hidden = true;
  });
  byId('probe-record-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const opSlug = byId('probe-rec-op').value;
    const scoreRaw = byId('probe-rec-score').value;
    const estRaw = byId('probe-rec-est').value;
    try {
      const reserved = await apiFetch('/api/v1/probes/reserve', {
        method: 'POST',
        body: JSON.stringify({
          op_slug: opSlug,
          probe_kind: byId('probe-rec-kind').value,
          target_signature: byId('probe-rec-sig').value.trim(),
        }),
      });
      const pid = reserved.probe_id || reserved.probe?.id || reserved.existing_record?.id;
      if (pid) {
        await apiFetch('/api/v1/probes/complete', {
          method: 'POST',
          body: JSON.stringify({
            probe_id: pid,
            status: 'completed',
            score: scoreRaw ? Number(scoreRaw) : null,
            est_hid: estRaw ? Number(estRaw) : null,
            conclusion: byId('probe-rec-conclusion').value.trim(),
          }),
        });
      }
      byId('probe-record-form').hidden = true;
      byId('probe-record-form').reset();
      showToast('探针结果已写入本题账本');
      await loadAiRail();
    } catch (err) {
      showToast(err.message);
    }
  });
}
