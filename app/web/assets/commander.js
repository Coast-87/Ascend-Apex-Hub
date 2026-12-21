import { initCouncil } from './council.js?v=3';
/* Ascend Apex Platform — Codex Harness Style 3-Pane Command Center & Unified Probe Ledger */

const SVG_NS = 'http://www.w3.org/2000/svg';

const ARCHETYPE_OPTIONS = [
  { value: 'MEMORY_BOUND', label: '访存 / 重排型 (MEMORY_BOUND)', short: 'MEM' },
  { value: 'REDUCTION_FUSED', label: '归约 / 融合计算型 (REDUCTION_FUSED)', short: 'RED' },
  { value: 'SERIAL_DP_BRANCH', label: '串行 DP / 分支密集型 (SERIAL_DP_BRANCH)', short: 'DP' },
  { value: 'SCATTER_CONFLICT', label: '离散写 / 冲突型 (SCATTER_CONFLICT)', short: 'SCT' },
];

const ARCHETYPE_SHORT = Object.fromEntries(ARCHETYPE_OPTIONS.map((a) => [a.value, a.short]));
const ARCHETYPE_LABEL = Object.fromEntries(ARCHETYPE_OPTIONS.map((a) => [a.value, a.label]));

const DEFAULT_OP_ARCH = {
  '01-concatd': 'MEMORY_BOUND',
  '02-confusiontransposed': 'MEMORY_BOUND',
  '03-ctclossv2': 'SERIAL_DP_BRANCH',
  '04-layernormv3': 'REDUCTION_FUSED',
  '05-multilabelmarginloss': 'SERIAL_DP_BRANCH',
  '06-padv3grad': 'SCATTER_CONFLICT',
  '07-prelugradupdate': 'REDUCTION_FUSED',
  '08-quantupdatescatter': 'SCATTER_CONFLICT',
  '09-stridedslicegrad': 'MEMORY_BOUND',
  '10-syncbatchnormgatherstats': 'REDUCTION_FUSED',
};

const DIRECTIVE_KIND_ZH = {
  REDIRECT: '切方向任务卡',
  BAN_HYPOTHESIS: '拉黑死胡同',
  FORCE_HANDOFF: '强制换班清上下文',
  REQUEST_PROBE: '精准探针建议',
  ESCALATE_HUMAN: '高危人工拍板',
};

const TRIGGER_KIND_ZH = {
  STUCK_NO_GAIN: '连败无收益',
  CONTEXT_BLOAT: '租约过长防幻觉',
  CORR_MISMATCH: '代理与线上失配',
  SKILL_PLATEAU: 'Skill 深水区撞墙',
  PRE_MAIN_REVIEW: '主号提交前复核',
  MANUAL_CALL: '手动呼叫总指挥',
};

const PROBE_KIND_ZH = {
  shape_bisect: '二分探形状',
  cold_scalar: '冷热标量差',
  hidden_score: '隐藏分摸底',
  node_noise: '节点噪声校准',
  ab_verify: '平台 A/B 对照',
  custom: '自定义探针',
  xray_summary: 'X-Ray 自动归纳',
  analyst_summary: '分析师归纳',
  pre_main_review: '主号前复核',
  general: '通用事实',
};

function isXrayProbeRecord(probeKind, targetSig) {
  const kind = String(probeKind || '').trim().toLowerCase();
  if (kind === 'shape_bisect' || kind === 'node_noise') return true;
  const sig = String(targetSig || '').trim().toLowerCase();
  return sig.startsWith('xray_') || sig.startsWith('xray:') || sig.includes('_100ms');
}

const INTERACTION_KIND_ZH = {
  'lease.claimed': ['Agent 领桶', 'cobalt'],
  'lease.progress': ['Agent 进度', 'cobalt'],
  'lease.released': ['Agent 交接释放', 'neutral'],
  'lease.expired': ['租约超时回收', 'amber'],
  'run.submitted': ['提交候选', 'cobalt'],
  'run.needs_rebase': ['需重基线', 'amber'],
  'eval.passed': ['本地评测通过', 'emerald'],
  'eval.failed': ['门禁失败', 'crimson'],
  'eval.no_gain': ['无显著增益', 'neutral'],
  'eval.veto': ['验证驳回', 'crimson'],
  'eval.ab_verify_completed': ['A/B 仲裁完成', 'emerald'],
  'probe.reserved': ['探针预约', 'cobalt'],
  'probe.completed': ['探针回流', 'emerald'],
  'probe.fact_created': ['沉淀探针事实', 'emerald'],
  'probe.fact_added': ['沉淀探针事实', 'emerald'],
  'probe.fact_updated': ['探针事实更新', 'neutral'],
  'op.promoted': ['主号晋升破顶', 'emerald'],
  'op.rebase_required': ['触发 Rebase', 'amber'],
  'op.halted': ['等待人工', 'crimson'],
  'bench.calibrated': ['标尺已校准', 'emerald'],
  'bench.calibration_required': ['需校准标尺', 'amber'],
  'strategy.blacklisted': ['策略拉黑', 'crimson'],
  'judge.auto_promote_queued': ['入队自动冲榜', 'emerald'],
  'judge.probe_rejected': ['探针未过', 'crimson'],
  'judge.auto_rollback_triggered': ['自动回滚', 'crimson'],
};

const AUTO_MODE_ZH = {
  tiered_auto: '分级自动',
  full_auto: '全自动',
  manual_approval: '全人工审批',
};

const ROLE_KIND_ZH = {
  commander: '总指挥',
  supervisor: '督察',
  probe_analyst: '探针分析师',
};

function resolveProfileBinding(prof, providers) {
  const list = Array.isArray(providers) ? providers : [];
  const activeWithKey = list.filter((p) => p.is_active && p.has_api_key);
  const explicitProv = prof?.provider_id ? list.find((p) => p.id === prof.provider_id) || null : null;
  const prov = explicitProv || activeWithKey[0] || null;
  const explicitModel = String(prof?.model_name || '').trim();
  const model = explicitModel || String(prov?.default_model || '').trim();
  return {
    prov,
    explicitProv: Boolean(explicitProv),
    model,
    explicitModel: Boolean(explicitModel),
    missingProvider: !prov || !prov.is_active || !prov.has_api_key,
  };
}

const TICKET_STATUS_ZH = {
  open: '待处理',
  running: '分析中',
  resolved: '已解决',
  pending_approval: '待队长审批',
  dismissed: '已忽略',
  failed: '调用失败',
};

const PROBE_STATUS_ZH = {
  reserved: '已预约',
  running: '运行中',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消',
};

const RANGE_TYPE_ZH = {
  global: '全局 10 题',
  archetype: '瓶颈家族',
  op: '单题专属',
};

const REASONING_ZH = {
  '': '默认',
  none: '关闭',
  minimal: '极简',
  low: '低',
  medium: '中',
  high: '高',
  xhigh: '超高',
};

const DEFAULT_OP_SLUGS = Object.keys(DEFAULT_OP_ARCH);

export function parseDialogueMarkdown(value) {
  const text = String(value ?? '');
  const parts = [];
  const bold = /\*\*([^*\n]+)\*\*/g;
  let cursor = 0;
  let match;
  while ((match = bold.exec(text))) {
    if (match.index > cursor) parts.push({ text: text.slice(cursor, match.index), strong: false });
    parts.push({ text: match[1], strong: true });
    cursor = bold.lastIndex;
  }
  if (cursor < text.length || parts.length === 0) {
    parts.push({ text: text.slice(cursor), strong: false });
  }
  return parts;
}

function makeSvgIcon(pathD, cls = 'harness-svg') {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.85');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');
  svg.classList.add(cls);
  const p = document.createElementNS(SVG_NS, 'path');
  p.setAttribute('d', pathD);
  svg.appendChild(p);
  return svg;
}

const ICONS = {
  bolt: 'M13 2 4 14h7l-1 8 9-12h-7l1-8z',
  shield: 'M12 3 5 6v6c0 4.5 3 7.8 7 9 4-1.2 7-4.5 7-9V6l-7-3z',
  flag: 'M5 21V4m0 0h11l-2 4 2 4H5',
  probe: 'M12 2v4m0 12v4M2 12h4m12 0h4M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8z',
  alert: 'M12 9v4m0 4h.01M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z',
};

export function initCommanderModule(ctx) {
  const {
    state,
    apiFetch,
    showToast,
    askConfirm,
    byId,
    makeEl,
    makeBadge,
    clearChildren,
    fmtRelativeAge,
    fmtNum,
  } = ctx;

  const makeDialogueContent = (value) => {
    const content = makeEl('div', 'command-dialogue-content');
    for (const part of parseDialogueMarkdown(String(value || '').slice(0, 8000))) {
      if (part.strong) {
        const strong = document.createElement('strong');
        strong.textContent = part.text;
        content.appendChild(strong);
      } else {
        content.appendChild(document.createTextNode(part.text));
      }
    }
    return content;
  };

  const hState = {
    selectedOp: '', // '' = all 10 ops
    railQuery: '',
    stageTab: 'council',
    settingsTab: 'providers', // providers | profiles | templates
    tplFilter: 'all', // all | prompt | archetype | dossier
    composerMode: 'call', // call | directive | fact
    providers: [],
    profiles: [],
    templates: [],
    tickets: [],
    directives: [],
    interactions: [],
    probes: { records: [], facts: [], stats_by_op: {} },
    dossierCache: new Map(),
    dossierReqSeq: 0,
    editingProviderId: null,
    fetchedModels: [],
    editingProfileId: null,
    editingTemplateId: null,
    editingTemplateKey: null,
    composerBusy: false,
    gatesOpen: false,
    probeKindFilter: 'all', // all | xray | candidate | noise
    commandCenterRefreshTimer: null,
    commandCenterRefreshInFlight: false,
    commandCenterRefreshPending: false,
    commanderDirectivesDirty: false,
    commandCenterRequestSeq: 0,
    commandThreadsLoading: null,
    commandThreadPending: new Map(),
    commandThreadRequestSeq: 0,
    commandFocusRevision: 0,
    commandThreads: [],
    activeThreadId: null,
    activeThread: null,
    dialoguePollTimer: null,
    dialoguePollMessageId: null,
    commandCenterEventSource: null,
    commandCenterSseRetryTimer: null,
    commandCenter: {
      available: false,
      status: 'observing',
      focusOp: '',
      currentDecision: '',
      opSnapshot: null,
      ops: [],
      agents: [],
      tasks: [],
      events: [],
    },
  };

  async function withBusyButton(btn, fn) {
    if (btn && btn.disabled) return;
    if (btn) btn.disabled = true;
    try {
      await fn();
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function isContributorOrAbove() {
    const role = String(state.activeWorkspace?.role || '').toLowerCase();
    return state.isCaptain || role === 'contributor' || role === 'maintainer';
  }

  function getOpSlugs() {
    const fromState = (state.ops || [])
      .map((o) => String(o.op_slug || '').trim())
      .filter(Boolean);
    const merged = Array.from(new Set([...DEFAULT_OP_SLUGS, ...fromState]));
    merged.sort((a, b) => a.localeCompare(b));
    return merged;
  }

  function activeOpOrDefault() {
    return hState.selectedOp || '03-ctclossv2';
  }

  const COMMAND_CENTER_STATUS_ZH = {
    idle: ['待命', 'neutral'],
    observing: ['观察中', 'cobalt'],
    evaluating: ['判断中', 'cobalt'],
    planning: ['规划中', 'amber'],
    issuing_command: ['下发指令', 'amber'],
    waiting_user: ['等待你确认', 'amber'],
    reporting: ['已汇报', 'cobalt'],
    blocked: ['已阻塞', 'crimson'],
    degraded: ['降级运行', 'amber'],
    offline: ['离线', 'crimson'],
    stale: ['心跳超时', 'neutral'],
  };

  const AGENT_STATUS_ZH = {
    idle: ['空闲', 'neutral'],
    observing: ['观察中', 'cobalt'],
    summarizing: ['汇总中', 'cobalt'],
    analyzing: ['分析中', 'cobalt'],
    planning: ['规划中', 'amber'],
    running: ['执行中', 'emerald'],
    waiting_probe: ['等待探针', 'amber'],
    waiting_eval: ['等待评测', 'amber'],
    waiting_evidence: ['等待证据', 'amber'],
    blocked: ['已阻塞', 'crimson'],
    reporting: ['回报中', 'cobalt'],
    offline: ['离线', 'crimson'],
    stale: ['心跳超时', 'crimson'],
  };

  const TASK_STATUS_ZH = {
    proposed: ['待确认', 'neutral'],
    queued: ['排队中', 'neutral'],
    acknowledged: ['已接受', 'cobalt'],
    running: ['执行中', 'emerald'],
    waiting_evidence: ['等待证据', 'amber'],
    verifying: ['验收中', 'cobalt'],
    verified: ['已验证', 'emerald'],
    failed: ['失败', 'crimson'],
    blocked: ['阻塞', 'crimson'],
    superseded: ['已替代', 'neutral'],
    expired: ['已过期', 'neutral'],
    cancelled: ['已取消', 'neutral'],
  };

  const TERMINAL_TASK_STATUSES = new Set([
    'verified',
    'failed',
    'cancelled',
    'expired',
    'superseded',
  ]);

  function normalizeCommandCenterPayload(raw) {
    const root = raw?.data && typeof raw.data === 'object' ? raw.data : (raw || {});
    const stateBox = root.state || root.commander || root.global_state || {};
    const listOr = (keys) => {
      for (const key of keys) {
        if (Array.isArray(root[key])) return root[key];
        if (Array.isArray(stateBox[key])) return stateBox[key];
      }
      return [];
    };
    const commanderBox = root.commander && typeof root.commander === 'object' ? root.commander : {};
    const status = String(root.status || commanderBox.status || stateBox.status || 'observing').toLowerCase();
    const focusOp = String(
      root.focus_op_slug || root.focusOp || stateBox.focus_op_slug || stateBox.focusOp || ''
    ).trim();
    const currentDecision = String(
      root.current_decision || root.decision || commanderBox.current_decision || commanderBox.last_report || stateBox.current_decision || stateBox.decision || ''
    ).trim();
    return {
      available: true,
      status,
      focusOp,
      currentDecision,
      decisionOpSlug: String(root.decision_op_slug || '').trim(),
      releaseSeq: root.release_seq ?? null,
      invalidationEpoch: root.invalidation_epoch ?? null,
      teamInfra: root.team_infra && typeof root.team_infra === 'object' ? root.team_infra : null,
      contextComplete: root.context_complete !== false,
      missingSections: Array.isArray(root.missing_sections) ? root.missing_sections : [],
      opSnapshot: null,
      ops: listOr(['ops', 'op_states', 'battle', 'battle_matrix']),
      agents: listOr(['agents', 'agent_states', 'presence']),
      tasks: listOr(['tasks', 'active_tasks', 'work_orders']),
      events: listOr(['events', 'recent_events', 'timeline', 'recent_reports']),
    };
  }

  async function loadCommandCenterState() {
    const selectedOp = hState.selectedOp;
    const seq = ++hState.commandCenterRequestSeq;
    try {
      const [raw, opSnapshot] = await Promise.all([
        apiFetch('/api/v1/command-center/overview'),
        selectedOp
          ? apiFetch(`/api/v1/command-center/ops/${encodeURIComponent(selectedOp)}`).catch(() => null)
          : Promise.resolve(null),
      ]);
      const normalized = normalizeCommandCenterPayload(raw);
      if (selectedOp && opSnapshot?.op_slug === selectedOp) normalized.opSnapshot = opSnapshot;
      // Older or partial endpoints may return only a summary. Fill missing slices
      // through read-only endpoints without making the commander tab unusable.
      const fallbackEndpoints = [
        ['agents', '/api/v1/command-center/agents'],
        ['tasks', '/api/v1/command-center/tasks'],
        ['events', '/api/v1/command-center/events?limit=12'],
      ];
      const missing = fallbackEndpoints.filter(([field]) => normalized[field].length === 0);
      const fallbackResults = await Promise.all(missing.map(async ([field, path]) => {
        try {
          const part = await apiFetch(path);
          const source = part?.items || part?.[field] || part?.events || part?.tasks || part?.agents;
          return [field, Array.isArray(source) ? source : []];
        } catch (_err) {
          // The command-center module is an additive feature. Keep legacy UI alive
          // while its server endpoints are being rolled out.
          return [field, []];
        }
      }));
      for (const [field, source] of fallbackResults) normalized[field] = source;
      if (seq !== hState.commandCenterRequestSeq) return;
      hState.commandCenter = normalized;
    } catch (_err) {
      if (seq !== hState.commandCenterRequestSeq) return;
      hState.commandCenter = {
        ...hState.commandCenter,
        available: false,
        opSnapshot: null,
        ops: [],
        agents: [],
        tasks: [],
        events: [],
      };
    }
    renderTopBar();
    renderCommandCenter();
    renderStream();
  }

  function stopCommandCenterSse() {
    if (hState.commandCenterEventSource) {
      hState.commandCenterEventSource.close();
      hState.commandCenterEventSource = null;
    }
    if (hState.commandCenterSseRetryTimer) {
      window.clearTimeout(hState.commandCenterSseRetryTimer);
      hState.commandCenterSseRetryTimer = null;
    }
  }

  function refreshCommandCenterFromEvent(event) {
    if (state.activeTab !== 'commander') return;
    if (event?.type === 'hello') hState.commanderDirectivesDirty = true;
    if (event?.type === 'command_center') {
      try {
        if (JSON.parse(event.data)?.kind?.startsWith('commander.directive_')) {
          hState.commanderDirectivesDirty = true;
        }
      } catch (_err) {}
    }
    if (hState.commandCenterRefreshInFlight) {
      hState.commandCenterRefreshPending = true;
      return;
    }
    hState.commandCenterRefreshInFlight = true;
    const reloadDirectives = hState.commanderDirectivesDirty;
    hState.commanderDirectivesDirty = false;
    Promise.all([
      loadCommandCenterState(),
      hState.activeThreadId ? loadCommandThread().catch(() => null) : Promise.resolve(),
      reloadDirectives
        ? apiFetch('/api/v1/commander/directives').then((result) => {
          if (Array.isArray(result?.items)) {
            hState.directives = result.items;
            renderStream();
          }
        }).catch(() => { hState.commanderDirectivesDirty = true; })
        : Promise.resolve(),
    ]).catch(() => {}).finally(() => {
      hState.commandCenterRefreshInFlight = false;
      if (hState.commandCenterRefreshPending) {
        hState.commandCenterRefreshPending = false;
        refreshCommandCenterFromEvent();
      }
    });
  }

  function startCommandCenterSse() {
    if (typeof window.EventSource !== 'function' || hState.commandCenterEventSource) return;
    const source = new window.EventSource('/api/v1/command-center/events/stream');
    hState.commandCenterEventSource = source;
    source.addEventListener('hello', refreshCommandCenterFromEvent);
    source.addEventListener('command_center', refreshCommandCenterFromEvent);
    source.onerror = () => {
      if (source !== hState.commandCenterEventSource) return;
      stopCommandCenterSse();
      if (state.activeTab === 'commander') {
        hState.commandCenterSseRetryTimer = window.setTimeout(() => {
          hState.commandCenterSseRetryTimer = null;
          startCommandCenterSse();
        }, 3000);
      }
    };
  }

  function commandThreadKey(mode, focusOp) {
    return `${mode || 'global'}:${focusOp || ''}`;
  }

  function activeDialogueFocus() {
    return hState.selectedOp || '';
  }

  async function loadCommandThreads() {
    if (!hState.commandThreadsLoading) {
      hState.commandThreadsLoading = apiFetch('/api/v1/command-center/threads')
        .then((result) => {
          const known = new Map(hState.commandThreads.map((item) => [item.id, item]));
          for (const item of result?.items || []) known.set(item.id, item);
          hState.commandThreads = [...known.values()];
        })
        .finally(() => { hState.commandThreadsLoading = null; });
    }
    await hState.commandThreadsLoading;
  }

  async function findCommandThread(focusOp) {
    const mode = focusOp ? 'focused_op' : 'global';
    const key = commandThreadKey(mode, focusOp);
    const find = () => hState.commandThreads.find(
      (thread) => commandThreadKey(thread.mode, thread.focus_op_slug) === key
    );
    const existing = find();
    if (existing) return existing;
    if (!hState.commandThreadPending.has(key)) {
      const pending = loadCommandThreads().then(async () => {
        const found = find();
        if (found || !isContributorOrAbove()) return found || null;
        const created = await apiFetch('/api/v1/command-center/threads', {
          method: 'POST',
          body: JSON.stringify({
            title: focusOp ? `总指挥 · ${focusOp}` : '总指挥 · 全局会话',
            mode,
            focus_op_slug: focusOp || null,
            scope_policy: focusOp ? 'STRICT_OP' : 'GLOBAL',
          }),
        });
        hState.commandThreads = [created, ...hState.commandThreads];
        return created;
      }).finally(() => { hState.commandThreadPending.delete(key); });
      hState.commandThreadPending.set(key, pending);
    }
    return hState.commandThreadPending.get(key);
  }

  async function ensureCommandThread(focusOp = activeDialogueFocus()) {
    const revision = hState.commandFocusRevision;
    const thread = await findCommandThread(focusOp);
    if (thread && revision === hState.commandFocusRevision && focusOp === activeDialogueFocus()) {
      hState.activeThreadId = thread.id;
      return loadCommandThread(thread.id);
    }
    return thread;
  }

  async function loadCommandThread(threadId = hState.activeThreadId) {
    if (!threadId) return null;
    const isActive = threadId === hState.activeThreadId;
    const seq = isActive ? ++hState.commandThreadRequestSeq : null;
    const revision = hState.commandFocusRevision;
    const thread = await apiFetch(
      `/api/v1/command-center/threads/${encodeURIComponent(threadId)}`
    );
    if (seq !== null && seq === hState.commandThreadRequestSeq
      && revision === hState.commandFocusRevision && thread.id === hState.activeThreadId
      && (thread.focus_op_slug || '') === activeDialogueFocus()) {
      hState.activeThread = thread;
      renderStream();
    }
    return thread;
  }

  function stopDialoguePolling() {
    if (hState.dialoguePollTimer) {
      window.clearTimeout(hState.dialoguePollTimer);
      hState.dialoguePollTimer = null;
    }
    hState.dialoguePollMessageId = null;
  }

  function startDialoguePolling(threadId, messageId) {
    if (threadId !== hState.activeThreadId) return;
    stopDialoguePolling();
    hState.dialoguePollMessageId = messageId;
    const poll = async () => {
      if (hState.dialoguePollMessageId !== messageId || threadId !== hState.activeThreadId) return;
      try {
        const thread = await loadCommandThread(threadId);
        if (hState.dialoguePollMessageId !== messageId || threadId !== hState.activeThreadId) return;
        const message = (thread?.messages || []).find((item) => item.id === messageId);
        if (!message || ['completed', 'cancelled'].includes(message.processing_status)
          || (message.processing_status === 'failed' && !message.response?.retryable)) {
          stopDialoguePolling();
          return;
        }
      } catch (_err) {
        // The next refresh can recover a transient read failure.
      }
      if (hState.dialoguePollMessageId === messageId && threadId === hState.activeThreadId) {
        hState.dialoguePollTimer = window.setTimeout(poll, 1000);
      }
    };
    poll();
  }

  function renderDialogueTask(task, messageId) {
    const row = makeEl('div', 'command-dialogue-task');
    const head = makeEl('div', 'command-dialogue-task-head');
    head.appendChild(makeEl('strong', '', String(task.title || task.goal || '未命名任务').slice(0, 120)));
    const taskStatus = String(task.status || task.execution_status || 'proposed').toLowerCase();
    const approval = String(task.approval_status || '').toLowerCase();
    let label = TASK_STATUS_ZH[taskStatus]?.[0] || '待处理';
    let variant = TASK_STATUS_ZH[taskStatus]?.[1] || 'neutral';
    if (taskStatus === 'proposed' && approval === 'pending') {
      label = '等待维护者审批';
      variant = 'amber';
    }
    head.appendChild(makeBadge(label, variant));
    row.appendChild(head);
    const risk = task.risk || task.risk_level;
    const riskLabel = risk === 'high' ? '高风险' : risk === 'low' ? '低风险' : '';
    const meta = [task.op_slug, task.task_kind, riskLabel, task.target_agent_id]
      .filter(Boolean)
      .join(' · ');
    if (meta) row.appendChild(makeEl('div', 'command-dialogue-task-meta mono', meta));
    if (task.goal) row.appendChild(makeEl('div', 'command-dialogue-task-body', String(task.goal).slice(0, 500)));
    if (task.expected_signal) {
      row.appendChild(makeEl('div', 'command-dialogue-task-meta', `验收信号：${String(task.expected_signal).slice(0, 260)}`));
    }
    const resultNote = task.result?.failure_reason || task.result?.summary;
    if (resultNote) row.appendChild(makeEl('div', 'command-dialogue-task-meta', String(resultNote).slice(0, 260)));
    if (taskStatus === 'proposed' && approval === 'pending' && task.id && state.isCaptain) {
      const actions = makeEl('div', 'node-controls command-dialogue-task-actions');
      const approve = makeEl('button', 'btn btn-emerald btn-xs', '批准执行');
      approve.type = 'button';
      approve.addEventListener('click', () => reviewCommandTask(task.id, true, approve));
      const reject = makeEl('button', 'btn btn-danger btn-xs', '驳回');
      reject.type = 'button';
      reject.addEventListener('click', () => reviewCommandTask(task.id, false, reject));
      actions.append(approve, reject);
      row.appendChild(actions);
    } else if (['running', 'waiting_evidence'].includes(taskStatus) && task.id && state.isCaptain) {
      const actions = makeEl('div', 'node-controls command-dialogue-task-actions');
      const verifyBtn = makeEl('button', 'btn btn-ghost btn-xs', '验收');
      verifyBtn.type = 'button';
      verifyBtn.addEventListener('click', () => openVerifyTaskModal(task));
      actions.appendChild(verifyBtn);
      row.appendChild(actions);
    }
    row.dataset.messageId = messageId || '';
    return row;
  }

  let verifyingTask = null;

  function closeCreateTaskModal() {
    const modal = byId('cc-create-task-modal');
    if (modal) modal.hidden = true;
  }

  function openCreateTaskModal() {
    if (!state.isCaptain) return;
    const modal = byId('cc-create-task-modal');
    if (!modal) return;
    const opSel = byId('cc-task-op');
    populateOpSelect(opSel, hState.selectedOp || activeOpOrDefault(), activeOpOrDefault(), false);
    if (opSel && hState.selectedOp) opSel.disabled = true;
    else if (opSel) opSel.disabled = false;
    if (byId('cc-task-title')) byId('cc-task-title').value = '';
    if (byId('cc-task-goal')) byId('cc-task-goal').value = '';
    if (byId('cc-task-signal')) byId('cc-task-signal').value = '';
    if (byId('cc-task-agent')) byId('cc-task-agent').value = '';
    if (byId('cc-task-priority')) byId('cc-task-priority').value = '50';
    modal.hidden = false;
    byId('cc-task-title')?.focus();
  }

  function closeVerifyTaskModal() {
    verifyingTask = null;
    const modal = byId('cc-verify-task-modal');
    if (modal) modal.hidden = true;
  }

  function openVerifyTaskModal(task) {
    if (!state.isCaptain || !task?.id) return;
    verifyingTask = task;
    const modal = byId('cc-verify-task-modal');
    if (!modal) return;
    const sub = byId('cc-verify-task-sub');
    if (sub) sub.textContent = `${task.op_slug || '--'} · ${String(task.title || '').slice(0, 60)}`;
    const sumInput = byId('cc-verify-summary');
    if (sumInput) sumInput.value = '';
    const listEl = byId('cc-verify-evidence-list');
    clearChildren(listEl);
    const refs = Array.isArray(task.result?.evidence_refs) ? task.result.evidence_refs : [];
    const passBtn = byId('btn-cc-verify-pass');
    if (refs.length === 0) {
      listEl?.appendChild(
        makeEl('div', 'empty-state', '该任务暂无关联证据引用；验收通过须先由执行者回传证据，当前仅可标记验收不通过。')
      );
      if (passBtn) passBtn.disabled = true;
    } else {
      for (const ref of refs) {
        const label = makeEl('label', 'cc-verify-evidence-item mono');
        const cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.value = String(ref);
        cb.checked = true;
        label.append(cb, makeEl('span', '', String(ref)));
        listEl?.appendChild(label);
      }
      if (passBtn) passBtn.disabled = false;
    }
    modal.hidden = false;
  }

  async function submitVerifyTask(verified, button) {
    if (!state.isCaptain || !verifyingTask?.id) return;
    const summary = (byId('cc-verify-summary')?.value || '').trim();
    const checkedRefs = Array.from(
      byId('cc-verify-evidence-list')?.querySelectorAll('input[type="checkbox"]:checked') || []
    ).map((el) => el.value);
    if (verified && checkedRefs.length === 0) {
      showToast('验收通过前请至少勾选一条关联证据', 'warn');
      return;
    }
    const targetId = verifyingTask.id;
    await withBusyButton(button, async () => {
      try {
        await apiFetch(`/api/v1/command-center/tasks/${encodeURIComponent(targetId)}/verify`, {
          method: 'POST',
          body: JSON.stringify({
            verified,
            summary,
            evidence_refs: verified ? checkedRefs : [],
          }),
        });
        showToast(verified ? '任务已标记验收通过' : '任务已标记验收不通过', 'success');
        closeVerifyTaskModal();
        await loadCommanderTab({ refreshDossier: false });
      } catch (err) {
        showToast(`验收提交失败：${err.message}`, 'error');
      }
    });
  }

  async function reviewCommandTask(taskId, approved, button) {
    if (!state.isCaptain) return;
    await withBusyButton(button, async () => {
      try {
        await apiFetch(`/api/v1/command-center/tasks/${encodeURIComponent(taskId)}/approval`, {
          method: 'POST',
          body: JSON.stringify({ approved, reason: approved ? '用户在总指挥窗口批准' : '用户在总指挥窗口驳回' }),
        });
        showToast(approved ? '任务已批准并进入执行队列' : '任务已驳回', 'success');
        await loadCommanderTab({ refreshDossier: false });
      } catch (err) {
        showToast(`任务审批失败：${err.message}`, 'error');
      }
    });
  }

  function ccStatusMeta(status) {
    return COMMAND_CENTER_STATUS_ZH[String(status || '').toLowerCase()] || ['观察中', 'cobalt'];
  }

  function agentStatusMeta(status) {
    return AGENT_STATUS_ZH[String(status || '').toLowerCase()] || ['工作中', 'cobalt'];
  }

  function taskStatusMeta(status) {
    return TASK_STATUS_ZH[String(status || '').toLowerCase()] || ['处理中', 'cobalt'];
  }

  function ccOpRecord(slug) {
    const found = (hState.commandCenter.ops || []).find(
      (item) => String(item.op_slug || item.opSlug || item.slug || '') === slug
    );
    const focused = hState.commandCenter.opSnapshot;
    const focusedSlug = String(focused?.op_slug || focused?.opSlug || focused?.slug || '');
    const focusedState = focusedSlug === slug && focused?.state && typeof focused.state === 'object'
      ? focused.state
      : {};
    const legacy = (state.ops || []).find((item) => String(item.op_slug || '') === slug) || {};
    return { ...legacy, ...(found || {}), ...focusedState, ...(focusedSlug === slug ? focused : {}) };
  }

  const PASSIVE_AGENT_STATUSES = new Set([
    '',
    'idle',
    'observing',
    'reporting',
    'blocked',
    'offline',
    'stale',
  ]);

  function isAgentStale(agent) {
    return Boolean(agent?.is_stale) || ['offline', 'stale'].includes(String(agent?.status || '').toLowerCase());
  }

  function isWorkingAgent(agent) {
    if (isAgentStale(agent)) return false;
    if (typeof agent?.is_working === 'boolean') return agent.is_working;
    const status = String(agent?.status || '').toLowerCase();
    if (status === 'idle') return false;
    return Boolean(agent?.current_task_id) || !PASSIVE_AGENT_STATUSES.has(status);
  }

  function hasActiveOpAgent(cc, slug) {
    const agents = Array.isArray(cc?.agents) ? cc.agents : [];
    return agents.some((a) => {
      if (String(a.op_slug || a.opSlug || '') !== slug) return false;
      return isWorkingAgent(a);
    });
  }

  function ccOpStatus(record, task = null, hasActiveAgent = false) {
    const benchMode = String(record.bench_mode || '').toUpperCase();
    const raw = String(record.status || record.state || record.phase || '').toLowerCase();
    if (benchMode === 'HALT_FOR_HUMAN' || raw === 'blocked' || raw === 'halted') return 'blocked';
    if (raw === 'waiting' || raw === 'waiting_evidence') return 'waiting_evidence';
    if (raw === 'paused') return 'paused';
    if (task && task.status) return String(task.status).toLowerCase();
    if (raw === 'running' || raw === 'active' || raw === 'executing'
      || Number(record.active_task_count || 0) > 0
      || hasActiveAgent) {
      return 'running';
    }
    return 'idle';
  }

  function selectedCommandSnapshot() {
    const snapshot = hState.commandCenter.opSnapshot;
    return hState.selectedOp && snapshot?.op_slug === hState.selectedOp ? snapshot : null;
  }

  function renderCommandCenter() {
    const cc = hState.commandCenter || {};
    const selectedOp = hState.selectedOp;
    const snapshot = selectedCommandSnapshot();
    const [statusLabel, statusVariant] = ccStatusMeta(cc.status);
    const statusPill = byId('cc-status-pill');
    if (statusPill) {
      statusPill.textContent = cc.available ? statusLabel : '状态接口未接入';
      statusPill.className = `badge ${cc.available ? `badge-${statusVariant}` : 'badge-neutral'}`;
    }
    const focusEl = byId('cc-focus-op');
    if (focusEl) {
      focusEl.hidden = Boolean(selectedOp);
      focusEl.textContent = '全局 10 题';
    }
    const decisionEl = byId('cc-current-decision');
    if (decisionEl) {
      const decision = selectedOp
        ? snapshot?.current_decision || snapshot?.reports?.[0]?.summary || '本题暂无决策或报告'
        : cc.currentDecision || '当前没有新的战略决策';
      decisionEl.textContent = cc.available ? decision : '等待总指挥状态接口';
    }
    const warnEl = byId('cc-context-warning');
    if (warnEl) {
      const missing = Array.isArray(cc.missingSections) ? cc.missingSections : [];
      const incomplete = cc.available && (!cc.contextComplete || missing.length > 0);
      warnEl.hidden = !incomplete;
      if (incomplete) {
        const labelMap = { ops: '题目状态', release: '知识发布' };
        const parts = missing.map((item) => labelMap[item] || item);
        warnEl.textContent = parts.length > 0
          ? `上下文不完整：缺少 ${parts.join('、')}，决策结果仅供参考`
          : '上下文不完整，决策结果仅供参考';
      }
    }
    const metaEl = byId('cc-snapshot-meta');
    if (metaEl) {
      const bits = [];
      if (cc.decisionOpSlug) bits.push(`决策题目 ${cc.decisionOpSlug}`);
      if (cc.releaseSeq != null) bits.push(`知识版本 r${cc.releaseSeq}`);
      if (cc.invalidationEpoch != null) bits.push(`失效纪元 e${cc.invalidationEpoch}`);
      metaEl.hidden = !cc.available || bits.length === 0;
      metaEl.textContent = bits.join(' · ');
    }

    const inFocus = (item) => !selectedOp || String(item.op_slug || item.opSlug || '') === selectedOp;
    const focusedAgents = (snapshot?.agents || cc.agents || []).filter(inFocus);
    const focusedTasks = (snapshot?.tasks || cc.tasks || []).filter(inFocus);
    const focusedEvents = (snapshot?.events || cc.events || []).filter(inFocus);
    const isObservingAgent = (agent) =>
      !isAgentStale(agent) && !isWorkingAgent(agent) && String(agent.status || '').toLowerCase() === 'observing';
    const agentRank = (agent) => {
      if (isWorkingAgent(agent)) return 0;
      if (!isAgentStale(agent) && String(agent.status || '').toLowerCase() === 'blocked') return 1;
      if (!isAgentStale(agent)) return 2;
      return 3;
    };
    const sortedAgents = [...focusedAgents].sort((a, b) => agentRank(a) - agentRank(b));
    const activeAgents = focusedAgents.filter(isWorkingAgent);
    const observingAgents = focusedAgents.filter(isObservingAgent);
    const staleAgents = focusedAgents.filter(isAgentStale);
    const activeTasks = focusedTasks.filter((task) => !TERMINAL_TASK_STATUSES.has(String(task.status || '').toLowerCase()));
    const agentCountEl = byId('cc-agent-count');
    const taskCountEl = byId('cc-task-count');
    if (agentCountEl) agentCountEl.textContent = String(activeAgents.length);
    if (taskCountEl) taskCountEl.textContent = String(activeTasks.length);
    const agentSummary = byId('cc-agent-summary');
    if (agentSummary) {
      const parts = [`${activeAgents.length} 个工作中`];
      if (observingAgents.length) parts.push(`${observingAgents.length} 个观察中`);
      if (staleAgents.length) parts.push(`${staleAgents.length} 个超时`);
      parts.push(`${focusedAgents.length} 个已登记`);
      agentSummary.textContent = parts.join(' · ');
    }
    const taskSummary = byId('cc-battle-summary');
    if (taskSummary) taskSummary.textContent = `${hState.selectedOp ? hState.selectedOp : `${getOpSlugs().length} 题`} · ${activeTasks.length} 个进行中`;
    const eventSummary = byId('cc-event-summary');
    if (eventSummary) eventSummary.textContent = `${focusedEvents.length} 条`;

    const lock = byId('cc-focus-lock');
    if (lock) lock.hidden = !hState.selectedOp;
    const lockLabel = byId('cc-focus-lock-label');
    if (lockLabel) lockLabel.textContent = hState.selectedOp ? `已锁定 ${hState.selectedOp}` : '已锁定单题';

    const infra = cc.teamInfra;
    const npuVal = byId('cc-infra-npu-val');
    const bladesBox = byId('cc-infra-blades');
    const judgeVal = byId('cc-infra-judge-val');
    const evalVal = byId('cc-infra-eval-val');
    clearChildren(bladesBox);
    if (infra) {
      const total = Number(infra.npu_total || 0);
      const online = Number(infra.npu_online || 0);
      const busy = Number(infra.npu_busy || 0);
      const idle = Math.max(0, online - busy);
      const offline = Math.max(0, total - online);
      if (npuVal) npuVal.textContent = total > 0 ? `${idle} 空闲 · ${online}/${total} 在线` : '暂无节点';
      if (bladesBox) {
        const slots = Math.min(12, Math.max(total, 0));
        if (slots === 0) {
          bladesBox.appendChild(makeEl('span', 'cc-blade-empty', '待接入 NPU 节点'));
        } else {
          for (let i = 0; i < slots; i += 1) {
            const cls = i < idle ? 'is-idle' : i < idle + busy ? 'is-busy' : 'is-offline';
            const seg = makeEl('span', `cc-blade-seg ${cls}`);
            seg.title = cls === 'is-idle' ? `NPU #${i + 1} 空闲可用` : cls === 'is-busy' ? `NPU #${i + 1} 独占评测中` : `NPU #${i + 1} 离线`;
            bladesBox.appendChild(seg);
          }
          if (offline > 0 && slots < total) {
            bladesBox.appendChild(makeEl('span', 'cc-blade-more mono', `+${total - slots}`));
          }
        }
      }
      if (judgeVal) judgeVal.textContent = `Judge ${Number(infra.judge_submitters_online || 0)} 在线 · ${Number(infra.judge_queue_depth || 0)} 排队`;
      if (evalVal) evalVal.textContent = `评测队列 ${Number(infra.eval_queue_depth || 0)}`;
    } else {
      if (npuVal) npuVal.textContent = '等待同步';
      if (judgeVal) judgeVal.textContent = 'Judge --';
      if (evalVal) evalVal.textContent = '评测队列 --';
    }

    const opGrid = byId('cc-op-grid');
    clearChildren(opGrid);
    const slugs = getOpSlugs();
    if (!cc.available && slugs.length === 0) {
      opGrid?.appendChild(makeEl('div', 'empty-state', '暂无题目状态'));
    } else {
      for (const slug of slugs) {
        const record = ccOpRecord(slug);
        const task = (cc.tasks || []).find((item) => String(item.op_slug || item.opSlug || '') === slug && !TERMINAL_TASK_STATUSES.has(String(item.status || '').toLowerCase()));
        const activeAgent = hasActiveOpAgent(cc, slug);
        const status = ccOpStatus(record, task, activeAgent);
        const [label, variant] = status === 'idle'
          ? ['空闲', 'neutral']
          : status === 'paused'
            ? ['已暂停', 'neutral']
            : taskStatusMeta(status);
        const scoreRaw = record.main_best_score ?? record.score ?? record.best_score;
        const scoreNum = scoreRaw != null && Number.isFinite(Number(scoreRaw)) ? Number(scoreRaw) : null;
        const roiNum = record.estimated_roi != null && Number.isFinite(Number(record.estimated_roi)) ? Number(record.estimated_roi) : null;
        const streak = Number(record.no_gain_streak || 0);
        const rankNum = record.online_rank != null && Number.isFinite(Number(record.online_rank)) ? Number(record.online_rank) : null;
        const isLive = Number(record.active_task_count || 0) > 0 || activeAgent || Boolean(task);
        const isTop3 = rankNum != null && rankNum >= 1 && rankNum <= 3;
        const tone = scoreNum == null ? 'neutral' : scoreNum >= 85 ? 'emerald' : scoreNum >= 78 ? 'cobalt' : scoreNum >= 70 ? 'amber' : 'crimson';

        const card = makeEl('button', `cc-battle-card is-${variant}${isTop3 ? ' is-top3' : ''}${isLive ? ' is-live' : ''}${hState.selectedOp === slug ? ' is-selected' : ''}`);
        card.type = 'button';
        card.title = `点击进入 ${slug} 对话`;

        const top = makeEl('div', 'cc-battle-card-top');
        const slugWrap = makeEl('span', 'cc-battle-slug-wrap');
        if (isLive) slugWrap.appendChild(makeEl('span', 'cc-live-pulse'));
        slugWrap.appendChild(makeEl('span', 'cc-battle-slug mono', slug));
        top.appendChild(slugWrap);
        if (isTop3) {
          top.appendChild(makeEl('span', 'cc-battle-rank-gold mono', `#${rankNum}`));
        } else {
          top.appendChild(makeBadge(label, variant));
        }
        card.appendChild(top);

        const mid = makeEl('div', 'cc-battle-score-row');
        mid.appendChild(makeEl('span', 'cc-battle-score mono num', scoreNum != null ? fmtNum(scoreNum, 1) : '--'));
        if (roiNum != null && roiNum > 0) {
          mid.appendChild(makeEl('span', `cc-battle-roi mono num${roiNum >= 2.5 ? ' is-hot' : ''}`, `ROI ${fmtNum(roiNum, 1)}`));
        }
        card.appendChild(mid);

        const barTrack = makeEl('div', 'cc-battle-bar-track');
        const barFill = makeEl('div', `cc-battle-bar-fill is-${tone}`);
        barFill.style.width = `${scoreNum != null ? Math.max(4, Math.min(100, scoreNum)) : 0}%`;
        barTrack.appendChild(barFill);
        card.appendChild(barTrack);

        const foot = makeEl('div', 'cc-battle-foot');
        const detail = task?.title || record.current_task || record.bottleneck || (scoreNum != null ? `第 ${record.online_rank ?? '--'} 名` : '等待状态');
        foot.appendChild(makeEl('span', 'cc-battle-note', String(detail).slice(0, 26)));
        if (streak >= 2) {
          foot.appendChild(makeEl('span', `cc-battle-streak${streak >= 3 ? ' is-crit' : ''}`, `连败 ${streak}`));
        }
        card.appendChild(foot);

        card.addEventListener('click', () => {
          selectOp(slug);
          setStageTab('stream');
        });
        opGrid?.appendChild(card);
      }
    }

    const agentList = byId('cc-agent-list');
    clearChildren(agentList);
    if (focusedAgents.length === 0) {
      agentList?.appendChild(makeEl('div', 'empty-state', cc.available ? '暂无 Agent 状态' : '等待 Agent 状态接口'));
    } else {
      for (const agent of sortedAgents) {
        const status = String(agent.status || 'idle').toLowerCase();
        const [label, variant] = agentStatusMeta(status);
        const row = makeEl('div', 'command-center-agent-row');
        const left = makeEl('div', 'command-center-agent-main');
        left.appendChild(makeEl('span', `dot ${variant === 'emerald' ? 'dot-emerald' : variant === 'crimson' ? 'dot-crimson' : variant === 'amber' ? 'dot-amber' : 'dot-cobalt'}`));
        left.appendChild(makeEl('strong', 'mono', String(agent.agent_id || agent.id || agent.name || 'Agent').slice(0, 34)));
        const roleKey = String(agent.role || agent.role_kind || '');
        const roleLabel = ROLE_KIND_ZH[roleKey] || roleKey || (agent.op_slug ? '单题 Agent' : 'Agent');
        left.appendChild(makeEl('span', 'command-center-agent-role', roleLabel));
        row.appendChild(left);
        const right = makeEl('div', 'command-center-agent-meta');
        right.appendChild(makeBadge(label, variant));
        const op = agent.op_slug || agent.opSlug;
        if (op) right.appendChild(makeEl('span', 'mono panel-subtitle', String(op)));
        row.appendChild(right);
        const currentTask = focusedTasks.find((task) => task.id === agent.current_task_id);
        if (currentTask) row.appendChild(makeEl('div', 'command-center-agent-note', `当前任务 ${currentTask.title}`));
        if (agent.last_heartbeat_at) row.appendChild(makeEl('span', 'command-center-agent-note', `心跳 ${fmtRelativeAge(agent.last_heartbeat_at)}`));
        const note = agent.blocked_reason || agent.last_report || agent.current_task || agent.progress_note;
        if (note) row.appendChild(makeEl('div', 'command-center-agent-note', String(note).slice(0, 110)));
        agentList?.appendChild(row);
      }
    }

    const taskList = byId('cc-task-list');
    clearChildren(taskList);
    if (focusedTasks.length === 0) {
      taskList?.appendChild(makeEl('div', 'empty-state', cc.available ? '暂无任务状态' : '等待任务接口'));
    } else {
      for (const task of focusedTasks.slice(0, 6)) {
        const status = String(task.status || 'proposed').toLowerCase();
        const [label, variant] = taskStatusMeta(status);
        const row = makeEl('div', 'command-center-task-row');
        const head = makeEl('div', 'command-center-task-head');
        head.appendChild(makeEl('strong', '', String(task.title || task.goal || '未命名任务').slice(0, 80)));
        head.appendChild(makeBadge(label, variant));
        row.appendChild(head);
        const op = task.op_slug || task.opSlug;
        const taskTime = task.started_at || task.updated_at || task.created_at;
        const meta = [op, task.target_agent_id || task.owner_agent_id || task.target_agent, taskTime ? fmtRelativeAge(taskTime) : ''].filter(Boolean);
        if (meta.length) row.appendChild(makeEl('div', 'command-center-task-meta mono', meta.join(' · ')));
        const note = task.result?.failure_reason || task.result?.summary;
        if (note) row.appendChild(makeEl('div', 'command-center-task-meta', String(note).slice(0, 160)));
        const approval = String(task.approval_status || '').toLowerCase();
        if (status === 'proposed' && approval === 'pending' && task.id && state.isCaptain) {
          const actions = makeEl('div', 'node-controls command-center-task-actions');
          const approve = makeEl('button', 'btn btn-emerald btn-xs', '批准执行');
          approve.type = 'button';
          approve.addEventListener('click', () => reviewCommandTask(task.id, true, approve));
          const reject = makeEl('button', 'btn btn-danger btn-xs', '驳回');
          reject.type = 'button';
          reject.addEventListener('click', () => reviewCommandTask(task.id, false, reject));
          actions.append(approve, reject);
          row.appendChild(actions);
        } else if (['running', 'waiting_evidence'].includes(status) && task.id && state.isCaptain) {
          const actions = makeEl('div', 'node-controls command-center-task-actions');
          const verifyBtn = makeEl('button', 'btn btn-ghost btn-xs', '验收');
          verifyBtn.type = 'button';
          verifyBtn.addEventListener('click', () => openVerifyTaskModal(task));
          actions.appendChild(verifyBtn);
          row.appendChild(actions);
        }
        taskList?.appendChild(row);
      }
    }

    const eventList = byId('cc-event-list');
    clearChildren(eventList);
    if (focusedEvents.length === 0) {
      eventList?.appendChild(makeEl('div', 'empty-state', cc.available ? '暂无结构化事件' : '等待事件接口'));
    } else {
      for (const event of focusedEvents.slice(0, 8)) {
        const row = makeEl('div', 'command-center-event-row');
        const sev = String(event.severity || 'info').toLowerCase();
        const sevCls = sev === 'success' ? 'is-success' : sev === 'warn' || sev === 'warning' ? 'is-warn' : sev === 'error' ? 'is-error' : '';
        row.appendChild(makeEl('span', `command-center-event-dot ${sevCls}`.trim()));
        const body = makeEl('div', 'command-center-event-body');
        body.appendChild(makeEl('strong', '', String(event.summary || event.title || event.kind || '状态更新').slice(0, 100)));
        const evTime = event.created_at || event.at;
        const meta = [event.op_slug || event.opSlug, event.actor_name || event.actor, evTime ? fmtRelativeAge(evTime) : ''].filter(Boolean);
        if (meta.length) body.appendChild(makeEl('span', 'command-center-event-meta mono', meta.join(' · ')));
        row.appendChild(body);
        eventList?.appendChild(row);
      }
    }
  }

  function opArchetype(slug) {
    const cached = hState.dossierCache.get(slug);
    if (cached?.archetype) return cached.archetype;
    const opObj = (state.ops || []).find((o) => o.op_slug === slug);
    if (opObj?.archetype) return opObj.archetype;
    return DEFAULT_OP_ARCH[slug] || 'MEMORY_BOUND';
  }

  function populateOpSelect(
    selectEl,
    preferred = '',
    fallback = '03-ctclossv2',
    includeGlobal = false
  ) {
    if (!selectEl) return;
    const prev = includeGlobal && preferred === '' ? '' : preferred || selectEl.value || fallback;
    clearChildren(selectEl);
    if (includeGlobal) {
      const all = document.createElement('option');
      all.value = '';
      all.textContent = '全局 10 题';
      selectEl.appendChild(all);
    }
    for (const slug of getOpSlugs()) {
      const opt = document.createElement('option');
      opt.value = slug;
      opt.textContent = slug;
      selectEl.appendChild(opt);
    }
    if (prev && Array.from(selectEl.options).some((o) => o.value === prev)) {
      selectEl.value = prev;
    } else if (includeGlobal && !preferred) {
      selectEl.value = '';
    }
  }

  function applyRoleVisibility() {
    const isCap = Boolean(state.isCaptain);
    const canWrite = isContributorOrAbove();

    // Composer mode permissions
    const callBtn = document.querySelector('[data-composer-mode="call"]');
    const dirBtn = document.querySelector('[data-composer-mode="directive"]');
    const factBtn = document.querySelector('[data-composer-mode="fact"]');
    if (callBtn) callBtn.hidden = !canWrite;
    if (dirBtn) dirBtn.hidden = !isCap;
    if (factBtn) factBtn.hidden = !isCap;
    const composer = byId('harness-composer');
    if (composer) composer.hidden = !canWrite;
    if (!isCap && (hState.composerMode === 'directive' || hState.composerMode === 'fact')) {
      setComposerMode('call');
    }

    const createTaskBtn = byId('btn-cc-open-create-task');
    if (createTaskBtn) createTaskBtn.hidden = !isCap;

    const captainForms = [
      'cmd-provider-form',
      'cmd-profile-form',
      'cmd-template-form',
      'cmd-dossier-save-row',
    ];
    for (const id of captainForms) {
      const el = byId(id);
      if (el) el.hidden = !isCap;
    }
    const readonlyHint = byId('cmd-dossier-readonly-hint');
    if (readonlyHint) readonlyHint.hidden = isCap;

    // Disable dossier inputs for non-captains so they can read comfortably
    for (const id of [
      'cmd-dossier-arch',
      'cmd-dossier-constraints',
      'cmd-dossier-focus',
      'cmd-dossier-deadends',
      'cmd-dossier-notes',
    ]) {
      const el = byId(id);
      if (el) el.disabled = !isCap;
    }

    const contribEls = ['btn-cmd-scan-tickets', 'cmd-probe-record-fold'];
    for (const id of contribEls) {
      const el = byId(id);
      if (el) el.hidden = !canWrite;
    }
  }

  /* ================================
     Top Harness Bar & Left Thread Rail
     ================================ */
  function renderTopBar() {
    const dot = byId('harness-status-dot');
    const statusText = byId('harness-status-text');
    const modePill = byId('harness-mode-pill');
    const pendingEl = byId('harness-kpi-pending');

    const activeProf =
      hState.profiles.find((p) => p.is_enabled && p.role_kind === 'commander') ||
      hState.profiles.find((p) => p.is_enabled) ||
      hState.profiles[0];
    const binding = resolveProfileBinding(activeProf, hState.providers);
    const activeProv = binding.missingProvider ? null : binding.prov;
    const modelName = binding.model;
    const effort = String(activeProf?.context_config?.reasoning_effort || '').trim();
    const effortTag = effort ? ` · 思考:${REASONING_ZH[effort] || effort}` : '';

    if (dot) {
      dot.className = `dot ${activeProv ? 'dot-emerald' : 'dot-amber'}`;
    }
    if (statusText) {
      statusText.textContent = activeProv
        ? `总指挥就绪 · ${modelName || activeProv.name}${effortTag}`
        : '总指挥待接入模型 API（0-LLM 守门已运行）';
    }
    if (modePill) {
      modePill.textContent = AUTO_MODE_ZH[activeProf?.auto_mode] || '分级自动';
    }

    const pendingTasks = (hState.commandCenter.tasks || []).filter(
      (t) => String(t.status || '').toLowerCase() === 'proposed' && String(t.approval_status || '').toLowerCase() === 'pending'
    );
    const mirroredIds = new Set(pendingTasks.map((t) => t.result?.legacy_directive_id).filter(Boolean));
    const pendingDirs = hState.directives.filter((d) => d.status === 'pending_approval' && !mirroredIds.has(d.id));
    const pendingCount = pendingTasks.length + pendingDirs.length;

    if (pendingEl) {
      pendingEl.hidden = pendingCount === 0;
      pendingEl.textContent = `待审 ${pendingCount}`;
      pendingEl.className = 'badge badge-amber mono num';
    }
  }

  function renderRail() {
    const list = byId('harness-rail-list');
    clearChildren(list);
    const q = hState.railQuery.trim().toLowerCase();

    const pendingByOp = new Map();
    const activeByOp = new Map();
    const openTicketsByOp = new Map();
    const factsByOp = new Map();

    for (const d of hState.directives) {
      if (d.status === 'pending_approval') {
        pendingByOp.set(d.op_slug, (pendingByOp.get(d.op_slug) || 0) + 1);
      } else if (d.status === 'active') {
        activeByOp.set(d.op_slug, (activeByOp.get(d.op_slug) || 0) + 1);
      }
    }
    for (const t of hState.tickets) {
      if (['open', 'running', 'pending_approval'].includes(t.status)) {
        openTicketsByOp.set(t.op_slug, (openTicketsByOp.get(t.op_slug) || 0) + 1);
      }
    }
    for (const f of hState.probes.facts || []) {
      factsByOp.set(f.op_slug, (factsByOp.get(f.op_slug) || 0) + 1);
    }

    // "All 10 ops" root thread item
    if (!q) {
      const allBtn = makeEl(
        'button',
        `harness-rail-item${hState.selectedOp === '' ? ' is-selected' : ''}`
      );
      allBtn.type = 'button';
      const totalAlerts = hState.directives.filter((d) => d.status === 'pending_approval').length
        + hState.tickets.filter((t) => ['open', 'pending_approval'].includes(t.status)).length;
      const dot = makeEl('span', `dot ${totalAlerts > 0 ? 'dot-amber' : 'dot-emerald'}`);
      const label = makeEl('span', 'harness-rail-name', '全部 10 题总览');
      allBtn.append(dot, label);
      if (totalAlerts > 0) {
        allBtn.appendChild(makeEl('span', 'harness-rail-count is-warn mono num', String(totalAlerts)));
      }
      allBtn.addEventListener('click', () => selectOp(''));
      list?.appendChild(allBtn);
    }

    for (const slug of getOpSlugs()) {
      if (q && !slug.toLowerCase().includes(q)) continue;
      const pend = pendingByOp.get(slug) || 0;
      const openT = openTicketsByOp.get(slug) || 0;
      const actD = activeByOp.get(slug) || 0;
      const factsN = factsByOp.get(slug) || 0;

      const btn = makeEl(
        'button',
        `harness-rail-item${hState.selectedOp === slug ? ' is-selected' : ''}`
      );
      btn.type = 'button';
      const dotCls =
        pend > 0
          ? 'dot-crimson'
          : openT > 0
            ? 'dot-amber'
            : actD > 0 || factsN > 0
              ? 'dot-emerald'
              : 'dot-muted';
      btn.appendChild(makeEl('span', `dot ${dotCls}`));
      btn.appendChild(makeEl('span', 'harness-rail-name mono', slug));
      const archShort = ARCHETYPE_SHORT[opArchetype(slug)] || 'MEM';
      btn.appendChild(makeEl('span', 'harness-rail-arch mono', archShort));
      if (pend > 0) {
        btn.appendChild(makeEl('span', 'harness-rail-count is-crit mono num', `审${pend}`));
      } else if (actD + factsN > 0) {
        btn.appendChild(makeEl('span', 'harness-rail-count mono num', String(actD + factsN)));
      }
      btn.addEventListener('click', () => selectOp(slug));
      list?.appendChild(btn);
    }
  }

  function selectOp(slug) {
    if (slug !== hState.selectedOp) {
      hState.commandFocusRevision += 1;
      hState.activeThreadId = null;
      hState.activeThread = null;
      stopDialoguePolling();
    }
    hState.selectedOp = slug;
    renderRail();
    renderCommandCenter();
    renderStageHeader();
    renderStream();
    renderProbes();
    renderInspector();
    const targetOp = activeOpOrDefault();
    if (byId('harness-composer-op')) byId('harness-composer-op').value = slug;
    if (byId('cmd-probe-rec-op')) byId('cmd-probe-rec-op').value = targetOp;
    if (byId('cmd-dossier-op')) byId('cmd-dossier-op').value = targetOp;
    loadDossier(targetOp);
    // Refresh the focused-op snapshot without blocking the existing workbench.
    loadCommandCenterState();
    ensureCommandThread(slug).catch((err) => {
      if (slug === activeDialogueFocus()) showToast(`切换总指挥线程失败：${err.message}`, 'error');
    });
  }

  function renderStageHeader() {
    const titleEl = byId('harness-stage-title');
    const subEl = byId('harness-stage-sub');
    if (hState.selectedOp) {
      const arch = opArchetype(hState.selectedOp);
      if (titleEl) titleEl.textContent = hState.selectedOp;
      if (subEl) subEl.textContent = `${ARCHETYPE_LABEL[arch] || arch} · 当前请求仅限本题`;
    } else {
      if (titleEl) titleEl.textContent = '全局指挥线程 · 10 题总览';
      if (subEl) subEl.textContent = '从左侧任选一道算子，即可聚焦该题指挥流、探针事实与单题档案。全局模式允许比较题目，但不会自动改派你的任务';
    }
  }

  const council = initCouncil(ctx);
  function setStageTab(tab) {
    byId('council').hidden = tab !== 'council';
    byId('harness-main-grid').hidden = tab === 'council';
    if (tab === 'council') council.open();
    hState.stageTab = tab;
    document.querySelectorAll('[data-stage-tab]').forEach((btn) => {
      const active = btn.dataset.stageTab === tab;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
    });
    for (const k of ['stream', 'ops', 'probes', 'dossier', 'settings']) {
      const pane = byId(`harness-pane-${k}`);
      if (pane) pane.hidden = k !== tab;
    }
    const showRail = tab === 'stream' || tab === 'dossier' || tab === 'probes';
    const rail = byId('harness-rail');
    const grid = byId('harness-main-grid');
    if (rail) rail.hidden = !showRail;
    if (grid) grid.classList.toggle('is-full-width', !showRail);
    const stageHead = document.querySelector('#panel-commander .cc-stage-head-v2');
    if (stageHead) stageHead.hidden = tab === 'ops' || tab === 'settings';
    if (tab === 'probes') {
      const subEl = byId('harness-stage-sub');
      if (subEl) {
        subEl.textContent = hState.selectedOp
          ? `${hState.selectedOp} 专属探针规则、X-Ray 权重策略与共享事实（与其他题目严格隔离）`
          : '按题目分卡展示各自独立的探针规则、X-Ray 权重分布与共享事实';
      }
      renderProbes();
      if (hState.selectedOp) loadDossier(hState.selectedOp);
    } else if (tab === 'stream' || tab === 'dossier') {
      renderStageHeader();
    }
    if (tab === 'dossier') {
      const dossierOp = hState.selectedOp || byId('cmd-dossier-op')?.value || activeOpOrDefault();
      loadDossier(dossierOp);
    }
  }

  function setSettingsTab(tab) {
    hState.settingsTab = tab;
    document.querySelectorAll('[data-settings-tab]').forEach((btn) => {
      const active = btn.dataset.settingsTab === tab;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
    });
    for (const k of ['providers', 'profiles', 'templates']) {
      const pane = byId(`harness-set-${k}`);
      if (pane) pane.hidden = k !== tab;
    }
  }

  function setComposerMode(mode) {
    hState.composerMode = mode;
    document.querySelectorAll('[data-composer-mode]').forEach((btn) => {
      btn.classList.toggle('is-active', btn.dataset.composerMode === mode);
    });
    const extraDir = byId('harness-comp-dir-opts');
    const extraFact = byId('harness-comp-fact-opts');
    const titleInput = byId('harness-comp-title');
    const textInput = byId('harness-comp-text');
    const sendBtn = byId('harness-comp-send');

    if (extraDir) extraDir.hidden = mode !== 'directive';
    if (extraFact) extraFact.hidden = mode !== 'fact';
    if (titleInput) titleInput.hidden = mode !== 'directive';

    if (textInput) {
      if (mode === 'call') {
        textInput.placeholder = '直接问总指挥，例如：现在战队状况如何？（Enter 发送，Shift+Enter 换行）';
      } else if (mode === 'directive') {
        textInput.placeholder = '写明执行要求、约束和验收条件。需要审批的指令将先生成预览';
      } else {
        textInput.placeholder = '写下本发探针确认的客观事实（如：隐藏集含 T=512 N=64；同版波动 ±1.6 分），全队永久共享...';
      }
    }
    if (sendBtn) {
      const label = mode === 'call' ? '发送 (Enter)' : mode === 'directive' ? '提交指令' : '记录事实';
      sendBtn.title = label;
      sendBtn.setAttribute('aria-label', label);
    }
  }

  /* ================================
     Center Pane 1: Codex Thread Stream + Approval Gateways
     ================================ */
  function renderStream() {
    const gateBox = byId('harness-approval-gates');
    const streamBox = byId('harness-thread-stream');
    const legacyBox = byId('harness-legacy-stream');
    const legacyCount = byId('cc-legacy-count');
    clearChildren(gateBox);
    clearChildren(streamBox);
    clearChildren(legacyBox);

    const filterOp = hState.selectedOp;
    const dirs = hState.directives.filter((d) => !filterOp || d.op_slug === filterOp);
    const tks = hState.tickets.filter((t) => !filterOp || t.op_slug === filterOp);
    const acts = (hState.interactions || []).filter((a) => {
      if (!filterOp) return true;
      return (a.op_slug || a.payload?.op_slug) === filterOp;
    });
    const activeThread = hState.activeThread;
    const dialogueMessages = Array.isArray(activeThread?.messages)
      && activeThread.id === hState.activeThreadId
      && (activeThread?.focus_op_slug || '') === filterOp
      ? activeThread.messages
      : [];
    const currentTasks = new Map(
      (selectedCommandSnapshot()?.tasks || hState.commandCenter.tasks || []).map((task) => [task.id, task])
    );
    const mirroredDirectiveIds = new Set();

    // The human-facing commander thread is rendered before the legacy ticket
    // stream so the latest question and its structured preview stay visible.
    for (const message of dialogueMessages) {
      const isUser = message.role === 'user';
      const stateKey = String(message.processing_status || 'completed').toLowerCase();
      const isPending = stateKey === 'queued' || stateKey === 'running';
      const row = makeEl(
        'div',
        `harness-stream-row command-dialogue-row ${isUser ? 'is-user' : 'is-assistant'}${isPending ? ' is-thinking' : ''}`
      );
      if (isUser) {
        row.appendChild(makeEl('div', 'command-dialogue-content', String(message.content || '').slice(0, 8000)));
        const meta = makeEl('div', 'cc-msg-foot');
        if (message.focus_op_slug) meta.appendChild(makeBadge(message.focus_op_slug, 'cobalt', true));
        if (stateKey !== 'completed') {
          const stateMap = { queued: ['排队中', 'amber'], running: ['分析中…', 'cobalt'], failed: ['失败', 'crimson'], cancelled: ['已取消', 'neutral'] };
          const [msgLabel, msgVariant] = stateMap[stateKey] || ['处理中', 'neutral'];
          meta.appendChild(makeBadge(msgLabel, msgVariant));
        }
        meta.appendChild(makeEl('span', 'cc-msg-time mono', fmtRelativeAge(message.created_at)));
        row.appendChild(meta);
        if (message.error_message) {
          row.appendChild(makeEl('div', 'command-dialogue-error', message.error_message));
        }
        streamBox?.appendChild(row);
        continue;
      }

      const avatar = makeEl('img', 'cc-ai-avatar');
      const face = { running: 'focus', failed: 'paused', cancelled: 'paused', completed: 'smile' }[stateKey] || 'ling';
      avatar.src = '/manage/assets/' + face + '.png?v=1';
      avatar.setAttribute('aria-hidden', 'true');
      const bodyWrap = makeEl('div', 'cc-ai-body');
      const head = makeEl('div', 'cc-ai-head');
      const left = makeEl('div', 'op-tags-row');
      left.appendChild(makeEl('span', 'cc-ai-name', '凌峰 · 总指挥'));
      if (message.focus_op_slug) left.appendChild(makeBadge(message.focus_op_slug, 'cobalt', true));
      if (stateKey !== 'completed') {
        const stateMap = { queued: ['排队中', 'amber'], running: ['思考中…', 'cobalt'], failed: ['失败', 'crimson'], cancelled: ['已取消', 'neutral'] };
        const [msgLabel, msgVariant] = stateMap[stateKey] || ['处理中', 'neutral'];
        left.appendChild(makeBadge(msgLabel, msgVariant));
      }
      head.appendChild(left);
      head.appendChild(makeEl('span', 'cc-msg-time mono', fmtRelativeAge(message.created_at)));
      bodyWrap.appendChild(head);
      bodyWrap.appendChild(makeDialogueContent(message.content));
      if (message.error_message) {
        bodyWrap.appendChild(makeEl('div', 'command-dialogue-error', message.error_message));
      }
      const response = message.response && typeof message.response === 'object' ? message.response : {};
      if (response.decision) {
        const decBox = makeEl('div', 'command-dialogue-decision');
        decBox.appendChild(makeEl('span', 'cc-decision-kicker', '✦ 核心判断'));
        decBox.appendChild(makeEl('span', 'cc-decision-text', String(response.decision).slice(0, 1200)));
        bodyWrap.appendChild(decBox);
      }
      const previews = Array.isArray(response.task_previews) ? response.task_previews : [];
      const taskItems = Array.isArray(response.created_tasks) && response.created_tasks.length
        ? response.created_tasks.map((task) => {
          const live = currentTasks.get(task.id);
          const preview = previews.find((item) =>
            item.op_slug === task.op_slug && item.task_kind === task.task_kind && item.title === task.title
          );
          const isLiveNewer = live?.op_slug === task.op_slug
            && Date.parse(live.updated_at || '') >= Date.parse(task.updated_at || '');
          return { ...preview, ...task, ...(isLiveNewer ? live : {}) };
        })
        : previews;
      if (taskItems.length) {
        const previewBox = makeEl('div', 'command-dialogue-preview-box');
        previewBox.appendChild(makeEl('div', 'command-dialogue-preview-title', '可执行任务提案'));
        for (const task of taskItems) {
          if (filterOp && task.op_slug !== filterOp) continue;
          if (task.result?.legacy_directive_id) mirroredDirectiveIds.add(task.result.legacy_directive_id);
          previewBox.appendChild(renderDialogueTask(task, message.id));
        }
        bodyWrap.appendChild(previewBox);
      }
      const directives = Array.isArray(response.directive_previews) ? response.directive_previews : [];
      if (directives.length) {
        const directiveBox = makeEl('div', 'command-dialogue-preview-box');
        directiveBox.appendChild(makeEl('div', 'command-dialogue-preview-title', '指令预览'));
        for (const directive of directives) {
          if (filterOp && directive.op_slug !== filterOp) continue;
          const item = makeEl('div', 'command-dialogue-directive');
          item.appendChild(makeEl('strong', '', String(directive.title || directive.kind || '指令').slice(0, 120)));
          item.appendChild(makeEl('span', 'command-dialogue-task-meta', String(directive.body || '').slice(0, 500)));
          directiveBox.appendChild(item);
        }
        bodyWrap.appendChild(directiveBox);
      }
      for (const rejection of response.rejected_items || []) {
        bodyWrap.appendChild(makeEl('div', 'command-dialogue-error', rejection.message || '预览未通过校验'));
      }
      row.append(avatar, bodyWrap);
      streamBox?.appendChild(row);
    }

    // 1. Collapsible Approval Tray (pending_approval directives, Apple Pro / Claude editorial style)
    const pendingDirs = dirs.filter((d) => d.status === 'pending_approval' && !mirroredDirectiveIds.has(d.id));
    if (gateBox) {
      gateBox.className = 'harness-approval-gates cc-gate-tray';
      gateBox.hidden = pendingDirs.length === 0;
    }
    if (pendingDirs.length > 0 && gateBox) {
      const firstDir = pendingDirs[0];
      const bar = makeEl('button', `cc-gate-bar${hState.gatesOpen ? ' is-open' : ''}`);
      bar.type = 'button';
      bar.setAttribute('aria-expanded', String(Boolean(hState.gatesOpen)));

      const barLeft = makeEl('span', 'cc-gate-bar-left');
      barLeft.appendChild(makeEl('span', 'cc-gate-dot'));
      barLeft.appendChild(makeEl('span', 'cc-gate-label', '待队长审批'));
      barLeft.appendChild(makeEl('span', 'cc-gate-count mono num', String(pendingDirs.length)));
      const previewTxt = firstDir
        ? `${firstDir.op_slug} · ${String(firstDir.title || '').slice(0, 32)}${pendingDirs.length > 1 ? ` 等 ${pendingDirs.length} 项` : ''}`
        : '';
      if (previewTxt) barLeft.appendChild(makeEl('span', 'cc-gate-preview', previewTxt));

      const barRight = makeEl('span', 'cc-gate-toggle');
      const toggleText = makeEl('span', '', hState.gatesOpen ? '收起' : '展开处理');
      const chevron = makeEl('span', 'cc-gate-chevron');
      chevron.setAttribute('aria-hidden', 'true');
      barRight.append(toggleText, chevron);
      bar.append(barLeft, barRight);

      const list = makeEl('div', 'cc-gate-list');
      list.hidden = !hState.gatesOpen;
      bar.addEventListener('click', () => {
        hState.gatesOpen = !hState.gatesOpen;
        bar.classList.toggle('is-open', hState.gatesOpen);
        bar.setAttribute('aria-expanded', String(hState.gatesOpen));
        toggleText.textContent = hState.gatesOpen ? '收起' : '展开处理';
        list.hidden = !hState.gatesOpen;
      });

      for (const d of pendingDirs) {
        const isHigh = d.directive_kind === 'BAN_HYPOTHESIS' || d.directive_kind === 'FORCE_HANDOFF';
        const gate = makeEl('div', `cc-gate-card${isHigh ? ' is-high' : ''}`);
        const head = makeEl('div', 'cc-gate-card-head');
        const tags = makeEl('div', 'cc-gate-tags');
        tags.appendChild(makeEl('span', 'cc-gate-op mono', d.op_slug));
        tags.appendChild(
          makeEl(
            'span',
            `cc-gate-kind${isHigh ? ' is-high' : ' is-warn'}`,
            DIRECTIVE_KIND_ZH[d.directive_kind] || d.directive_kind,
          ),
        );
        head.append(
          tags,
          makeEl('span', 'cc-gate-meta mono', `${d.created_by || 'AI 总指挥'} · ${fmtRelativeAge(d.created_at)}`),
        );
        gate.appendChild(head);
        gate.appendChild(makeEl('div', 'cc-gate-title', d.title));
        if (d.body) gate.appendChild(makeEl('div', 'cc-gate-body', d.body));
        if (state.isCaptain) {
          const actions = makeEl('div', 'cc-gate-actions');
          const okBtn = makeEl('button', 'cc-gate-btn is-approve', '批准生效并注入 MCP');
          okBtn.type = 'button';
          okBtn.addEventListener('click', () =>
            withBusyButton(okBtn, async () => {
              try {
                await apiFetch(`/api/v1/commander/directives/${encodeURIComponent(d.id)}/approve`, { method: 'POST' });
                showToast('高危指令已批准并自动注入全队 MCP', 'success');
                await loadCommanderTab();
              } catch (err) {
                showToast(`批准失败：${err.message}`, 'error');
              }
            }),
          );
          const rejBtn = makeEl('button', 'cc-gate-btn is-reject', '驳回');
          rejBtn.type = 'button';
          rejBtn.addEventListener('click', () =>
            withBusyButton(rejBtn, async () => {
              try {
                await apiFetch(`/api/v1/commander/directives/${encodeURIComponent(d.id)}/reject`, { method: 'POST' });
                showToast('已驳回该建议指令', 'success');
                await loadCommanderTab();
              } catch (err) {
                showToast(`驳回失败：${err.message}`, 'error');
              }
            }),
          );
          actions.append(okBtn, rejBtn);
          gate.appendChild(actions);
        }
        list.appendChild(gate);
      }
      gateBox.append(bar, list);
    }

    // 2. Unified Chronological Stream (Tickets + Directives + Agent/Eval Interactions)
    const events = [
      ...dirs
        .filter((d) => d.status !== 'pending_approval')
        .map((d) => ({ kind: 'directive', ts: d.created_at || '', item: d })),
      ...tks.map((t) => ({ kind: 'ticket', ts: t.created_at || '', item: t })),
      ...acts.map((a) => ({ kind: 'interaction', ts: a.created_at || '', item: a })),
    ].sort((a, b) => String(b.ts).localeCompare(String(a.ts)));

    const composerChips = byId('cc-composer-chips');
    if (composerChips) {
      composerChips.hidden = dialogueMessages.length === 0 || !isContributorOrAbove();
    }
    if (dialogueMessages.length === 0) {
      const welcome = makeEl('div', 'cc-welcome-card');
      welcome.appendChild(makeEl('div', 'cc-welcome-title', filterOp ? `向 ${filterOp} 单题总指挥提问` : '向全局总指挥提问'));
      welcome.appendChild(
        makeEl(
          'p',
          'cc-welcome-sub',
          filterOp
            ? '当前已锁定本题上下文，仅会分析与生成本题任务。旧工单与督战卡片已收纳至「任务与督战」。'
            : '可直接询问战队得分、卡点、NPU 算力与提测队列状况。旧工单与督战卡片已收纳至「任务与督战」。'
        )
      );
      if (isContributorOrAbove()) {
        const starters = makeEl('div', 'cc-welcome-starters');
        const prompts = filterOp
          ? [
            ['诊断本题瓶颈', `请诊断 ${filterOp} 当前核心瓶颈与下一步单变量实验。`],
            ['评估是否换方向', `请结合 ${filterOp} 近期连败与踩坑墓地，评估是否切换方向。`],
            ['推荐下一发探针', `请核对 ${filterOp} 已共享探针事实，给出最省配额的下一发签名。`],
          ]
          : [
            ['现在战队状况', '现在战队状况怎么样？NPU 算力和提测队列有没有堵住？'],
            ['找最值得突破的题', '对比当前 10 道题的分数、ROI 和连败情况，建议优先推进哪两道？'],
            ['排查风险与卡点', '当前有没有阻塞任务、待审批指令或需要人工介入的算子？'],
          ];
        for (const [label, prompt] of prompts) {
          const chip = makeEl('button', 'harness-qchip cc-starter-btn', label);
          chip.type = 'button';
          chip.addEventListener('click', () => {
            const ta = byId('harness-comp-text');
            if (ta) {
              ta.value = prompt;
              ta.focus();
            }
          });
          starters.appendChild(chip);
        }
        welcome.appendChild(starters);
      }
      streamBox?.appendChild(welcome);
    }

    if (legacyCount) legacyCount.textContent = `${events.length} 条`;
    if (events.length === 0) {
      legacyBox?.appendChild(makeEl('div', 'empty-state', '当前无历史工单或旧指令记录'));
      return;
    }

    for (const ev of events) {
      const row = makeEl('div', 'harness-stream-row');
      if (ev.kind === 'directive') {
        row.classList.add('is-directive');
        const d = ev.item;
        if (d.status === 'active') row.classList.add('is-dir-active');
        const head = makeEl('div', 'harness-row-head');
        const left = makeEl('div', 'op-tags-row');
        left.appendChild(makeSvgIcon(ICONS.flag, d.status === 'active' ? 'harness-svg-ok' : 'harness-svg'));
        if (!filterOp) left.appendChild(makeBadge(d.op_slug, 'cobalt', true));
        left.appendChild(
          makeBadge(
            DIRECTIVE_KIND_ZH[d.directive_kind] || d.directive_kind,
            d.directive_kind === 'FORCE_HANDOFF' ? 'crimson' : 'amber'
          )
        );
        const autoReason = d.criteria?.auto_fulfilled_reason || '';
        const stMap = {
          active: ['生效中 · 已注入 MCP', 'emerald'],
          fulfilled: [autoReason ? '已自动完成' : '已完成', 'neutral'],
          revoked: ['已撤回', 'neutral'],
          rejected: ['已驳回', 'neutral'],
        };
        const [stLabel, stVar] = stMap[d.status] || [d.status, 'neutral'];
        left.appendChild(makeBadge(stLabel, stVar));
        left.appendChild(makeBadge(d.source === 'human_captain' ? '队长人工' : 'AI 总指挥', 'neutral'));
        head.appendChild(left);
        head.appendChild(makeEl('span', 'panel-subtitle mono', `${d.created_by || '--'} · ${fmtRelativeAge(d.created_at)}`));
        row.appendChild(head);
        row.appendChild(makeEl('div', 'harness-row-title', d.title));
        if (d.body) row.appendChild(makeEl('div', 'harness-row-body', d.body));
        if (d.status === 'fulfilled' && autoReason) {
          row.appendChild(makeEl('div', 'harness-diagnosis-line', `自动完成：${autoReason}`));
        }

        if (state.isCaptain && d.status === 'active') {
          const actions = makeEl('div', 'node-controls');
          const doneBtn = makeEl('button', 'btn btn-ghost btn-xs', '标记已完成');
          doneBtn.type = 'button';
          doneBtn.addEventListener('click', () =>
            withBusyButton(doneBtn, async () => {
              try {
                await apiFetch(`/api/v1/commander/directives/${encodeURIComponent(d.id)}/fulfill`, { method: 'POST' });
                await loadCommanderTab();
              } catch (err) {
                showToast(`更新失败：${err.message}`, 'error');
              }
            })
          );
          const revBtn = makeEl('button', 'btn btn-ghost btn-xs', '撤回');
          revBtn.type = 'button';
          revBtn.addEventListener('click', () =>
            withBusyButton(revBtn, async () => {
              try {
                await apiFetch(`/api/v1/commander/directives/${encodeURIComponent(d.id)}/revoke`, { method: 'POST' });
                showToast('指令已撤回', 'success');
                await loadCommanderTab();
              } catch (err) {
                showToast(`撤回失败：${err.message}`, 'error');
              }
            })
          );
          actions.append(doneBtn, revBtn);
          row.appendChild(actions);
        }
      } else if (ev.kind === 'interaction') {
        row.classList.add('is-interaction');
        const a = ev.item;
        const head = makeEl('div', 'harness-row-head');
        const left = makeEl('div', 'op-tags-row');
        const isProbe = String(a.kind || '').startsWith('probe.');
        const isWarn = a.severity === 'warn' || a.severity === 'error';
        left.appendChild(
          makeSvgIcon(
            isProbe ? ICONS.probe : isWarn ? ICONS.alert : ICONS.shield,
            isWarn ? 'harness-svg-warn' : a.severity === 'success' ? 'harness-svg-ok' : 'harness-svg'
          )
        );
        const actOp = a.op_slug || a.payload?.op_slug;
        if (!filterOp && actOp) left.appendChild(makeBadge(actOp, 'cobalt', true));
        const [kLabel, kVar] = INTERACTION_KIND_ZH[a.kind] || [a.kind || '交互记录', 'neutral'];
        left.appendChild(makeBadge(kLabel, kVar));
        head.appendChild(left);
        head.appendChild(makeEl('span', 'panel-subtitle mono', `${a.actor_name || 'Agent'} · ${fmtRelativeAge(a.created_at)}`));
        row.appendChild(head);
        row.appendChild(makeEl('div', 'harness-row-body', a.summary || ''));
        const note = a.payload?.reason || a.payload?.hypothesis || a.payload?.fail_reason;
        if (note && !String(a.summary || '').includes(String(note).slice(0, 24))) {
          row.appendChild(makeEl('div', 'harness-diagnosis-line', String(note)));
        }
      } else {
        row.classList.add('is-ticket');
        const t = ev.item;
        if (t.llm_response || t.resolution_summary) {
          row.classList.add('is-ai-hero');
        }
        const head = makeEl('div', 'harness-row-head');
        const left = makeEl('div', 'op-tags-row');
        left.appendChild(makeSvgIcon(ICONS.bolt, t.severity === 'critical' ? 'harness-svg-crit' : 'harness-svg-warn'));
        if (!filterOp) left.appendChild(makeBadge(t.op_slug, 'cobalt', true));
        left.appendChild(makeBadge(TRIGGER_KIND_ZH[t.trigger_kind] || t.trigger_kind, t.severity === 'critical' ? 'crimson' : 'amber'));
        const stVar = t.status === 'resolved' ? 'emerald' : t.status === 'failed' ? 'crimson' : 'neutral';
        left.appendChild(makeBadge(TICKET_STATUS_ZH[t.status] || t.status, stVar));
        head.appendChild(left);
        head.appendChild(makeEl('span', 'panel-subtitle mono', fmtRelativeAge(t.created_at)));
        row.appendChild(head);

        row.appendChild(makeEl('div', 'harness-row-body', t.summary || ''));
        if (t.resolution_summary) {
          row.appendChild(makeEl('div', 'harness-diagnosis-line', `诊断结论：${t.resolution_summary}`));
        }
        if (t.brief_snapshot && Object.keys(t.brief_snapshot).length > 0) {
          const briefFold = document.createElement('details');
          briefFold.className = 'harness-fold';
          const briefSum = makeEl('summary', 'harness-fold-summary mono', '展开总指挥收到的战报快照 (JSON)');
          const briefPre = makeEl('pre', 'code-pre mono', JSON.stringify(t.brief_snapshot, null, 2));
          briefFold.append(briefSum, briefPre);
          row.appendChild(briefFold);
        }
        if (t.llm_response) {
          const fold = document.createElement('details');
          fold.className = 'harness-fold';
          const sum = makeEl('summary', 'harness-fold-summary mono', '展开总指挥结构化输出 (JSON)');
          const pre = makeEl('pre', 'code-pre mono', JSON.stringify(t.llm_response, null, 2));
          fold.append(sum, pre);
          row.appendChild(fold);
        }
        if (state.isCaptain && ['open', 'failed'].includes(t.status)) {
          const actions = makeEl('div', 'node-controls');
          const runBtn = makeEl('button', 'btn btn-primary btn-xs', '呼叫总指挥诊断');
          runBtn.type = 'button';
          runBtn.addEventListener('click', async () => {
            runBtn.disabled = true;
            runBtn.textContent = '诊断中...';
            try {
              await apiFetch(`/api/v1/commander/tickets/${encodeURIComponent(t.id)}/run`, {
                method: 'POST',
                body: JSON.stringify({}),
              });
              showToast(`总指挥已完成 ${t.op_slug} 诊断`, 'success');
              await loadCommanderTab();
            } catch (err) {
              showToast(`调用失败：${err.message}`, 'error');
              runBtn.disabled = false;
              runBtn.textContent = '呼叫总指挥诊断';
            }
          });
          const disBtn = makeEl('button', 'btn btn-ghost btn-xs', '忽略');
          disBtn.type = 'button';
          disBtn.addEventListener('click', () =>
            withBusyButton(disBtn, async () => {
              try {
                await apiFetch(`/api/v1/commander/tickets/${encodeURIComponent(t.id)}/dismiss`, { method: 'POST' });
                await loadCommanderTab();
              } catch (err) {
                showToast(`关闭失败：${err.message}`, 'error');
              }
            })
          );
          actions.append(runBtn, disBtn);
          row.appendChild(actions);
        }
      }
      legacyBox?.appendChild(row);
    }
  }

  /* ================================
     Center Pane 2: Per-Op Probe Rules, Strategy & Ledger
     ================================ */
  function appendProbeFactRow(container, f, { showOpBadge = false } = {}) {
    const row = makeEl('div', 'harness-stream-row cc-probe-fact-row');
    const head = makeEl('div', 'harness-row-head');
    const left = makeEl('div', 'op-tags-row');
    const isXrayFact = f.category === 'xray_summary' || isXrayProbeRecord('', f.target_signature);
    left.appendChild(makeSvgIcon(ICONS.probe, f.status === 'pinned' ? 'harness-svg-ok' : 'harness-svg'));
    if (showOpBadge) left.appendChild(makeBadge(f.op_slug, 'cobalt', true));
    left.appendChild(makeBadge(PROBE_KIND_ZH[f.category] || f.category, isXrayFact ? 'amber' : 'neutral'));
    if (f.status === 'pinned') left.appendChild(makeBadge('置顶核心事实', 'emerald'));
    if (f.target_signature) left.appendChild(makeBadge(f.target_signature, 'neutral', true));
    head.appendChild(left);
    head.appendChild(makeEl('span', 'panel-subtitle mono', `${f.created_by || '--'} · ${fmtRelativeAge(f.created_at)}`));
    row.appendChild(head);
    row.appendChild(makeEl('div', 'harness-row-body', f.fact_text));

    if (isContributorOrAbove()) {
      const actions = makeEl('div', 'node-controls');
      if (state.isCaptain) {
        const pinBtn = makeEl('button', 'btn btn-ghost btn-xs', f.status === 'pinned' ? '取消置顶' : '标星置顶');
        pinBtn.type = 'button';
        pinBtn.addEventListener('click', () =>
          withBusyButton(pinBtn, async () => {
            try {
              await apiFetch(`/api/v1/probes/facts/${encodeURIComponent(f.id)}`, {
                method: 'PATCH',
                body: JSON.stringify({ status: f.status === 'pinned' ? 'verified' : 'pinned' }),
              });
              await loadCommanderTab({ refreshDossier: false });
            } catch (err) {
              showToast(`更新失败：${err.message}`, 'error');
            }
          })
        );
        actions.appendChild(pinBtn);
      }
      if (state.isCaptain || f.status !== 'pinned') {
        const depBtn = makeEl('button', 'btn btn-ghost btn-xs', '作废');
        depBtn.type = 'button';
        depBtn.addEventListener('click', () =>
          withBusyButton(depBtn, async () => {
            try {
              await apiFetch(`/api/v1/probes/facts/${encodeURIComponent(f.id)}`, {
                method: 'PATCH',
                body: JSON.stringify({ status: 'deprecated' }),
              });
              showToast('已作废该探针事实', 'success');
              await loadCommanderTab({ refreshDossier: false });
            } catch (err) {
              showToast(`作废失败：${err.message}`, 'error');
            }
          })
        );
        actions.appendChild(depBtn);
      }
      if (actions.childNodes.length > 0) row.appendChild(actions);
    }
    container?.appendChild(row);
  }

  function renderProbeOpTabs(allSlugs, factsByOp, recordsByOp) {
    const tabsEl = byId('cmd-probe-op-tabs');
    if (!tabsEl) return;
    clearChildren(tabsEl);

    const totalCount = (hState.probes.records || []).length;
    const allBtn = makeEl('button', `cc-probe-op-pill${!hState.selectedOp ? ' is-active' : ''}`);
    allBtn.type = 'button';
    allBtn.setAttribute('role', 'tab');
    allBtn.setAttribute('aria-selected', String(!hState.selectedOp));
    allBtn.append(makeEl('span', '', '全部题目分卡'), makeEl('span', 'cc-probe-op-cnt mono num', String(totalCount)));
    allBtn.addEventListener('click', () => selectOp(''));
    tabsEl.appendChild(allBtn);

    const sorted = [...allSlugs].sort((a, b) => {
      const ca = (recordsByOp.get(a)?.length || 0) * 10 + (factsByOp.get(a)?.length || 0);
      const cb = (recordsByOp.get(b)?.length || 0) * 10 + (factsByOp.get(b)?.length || 0);
      return cb - ca || a.localeCompare(b);
    });
    for (const slug of sorted) {
      const recN = recordsByOp.get(slug)?.length || 0;
      const factN = factsByOp.get(slug)?.length || 0;
      const isSelected = hState.selectedOp === slug;
      const pill = makeEl('button', `cc-probe-op-pill${isSelected ? ' is-active' : ''}${recN === 0 && factN === 0 ? ' is-empty' : ''}`);
      pill.type = 'button';
      pill.setAttribute('role', 'tab');
      pill.setAttribute('aria-selected', String(isSelected));
      pill.appendChild(makeEl('span', 'mono', slug));
      if (recN > 0 || factN > 0) {
        pill.appendChild(makeEl('span', 'cc-probe-op-cnt mono num', String(recN)));
      }
      pill.addEventListener('click', () => selectOp(slug));
      tabsEl.appendChild(pill);
    }
  }

  function renderProbeStrategyCard(opSlug, opFacts, opRecords) {
    const card = byId('cmd-probe-strategy-card');
    if (!card) return;
    clearChildren(card);

    const xrayCount = opRecords.filter((r) => isXrayProbeRecord(r.probe_kind, r.target_signature)).length;
    const noiseCount = opRecords.filter((r) => Boolean(r.is_noise_only)).length;
    const candCount = Math.max(0, opRecords.length - xrayCount);
    const activeRules = (hState.directives || []).filter(
      (d) => d.op_slug === opSlug && d.status === 'active'
        && (d.directive_kind === 'BAN_HYPOTHESIS' || d.directive_kind === 'REQUEST_PROBE')
    );
    const banCount = activeRules.filter((d) => d.directive_kind === 'BAN_HYPOTHESIS').length;
    const archShort = ARCHETYPE_SHORT[opArchetype(opSlug)] || 'MEM';
    const dos = hState.dossierCache.get(opSlug)?.dossier || {};
    const headroom = Array.isArray(dos.headroom_map) ? dos.headroom_map : [];
    const hardConstraints = String(dos.hard_constraints || '').trim();

    const head = makeEl('div', 'cc-probe-strat-head');
    const titleWrap = makeEl('div', 'cc-probe-strat-title-wrap');
    titleWrap.appendChild(makeEl('span', 'cc-probe-strat-op mono', opSlug));
    titleWrap.appendChild(makeBadge(archShort, 'cobalt', true));
    titleWrap.appendChild(makeBadge('规则独立隔离', 'neutral'));
    titleWrap.appendChild(makeBadge('X-Ray 不设门禁', 'amber'));
    titleWrap.appendChild(makeBadge('自动总结已开启', 'emerald'));
    head.appendChild(titleWrap);

    const backBtn = makeEl('button', 'btn btn-ghost btn-xs', '返回全部题目');
    backBtn.type = 'button';
    backBtn.addEventListener('click', () => selectOp(''));
    head.appendChild(backBtn);
    card.appendChild(head);

    const stats = makeEl('div', 'cc-probe-strat-stats');
    const statItems = [
      ['X-Ray 权重探针', `${xrayCount}`, 'amber'],
      ['普通 / 候选探针', `${candCount}`, 'cobalt'],
      ['共享事实 / 归纳', `${opFacts.length}`, 'emerald'],
      ['活跃禁令 / 噪声过滤', `${banCount} / ${noiseCount}`, banCount > 0 ? 'crimson' : 'neutral'],
    ];
    for (const [k, v, tone] of statItems) {
      const box = makeEl('div', `cc-probe-stat-box is-${tone}`);
      box.appendChild(makeEl('span', 'cc-probe-stat-label', k));
      box.appendChild(makeEl('strong', 'mono num', v));
      stats.appendChild(box);
    }
    card.appendChild(stats);

    const policyGrid = makeEl('div', 'cc-probe-policy-grid');

    // Left: per-op probe rules, bans, and hard constraints
    const ruleCol = makeEl('div', 'cc-probe-policy-col');
    ruleCol.appendChild(makeEl('div', 'cc-probe-col-title', '本题专属探针规则与禁令'));
    if (hardConstraints) {
      const hc = makeEl('div', 'cc-probe-constraint-note');
      hc.appendChild(makeBadge('硬约束', 'cobalt'));
      hc.appendChild(makeEl('span', '', hardConstraints.slice(0, 220)));
      ruleCol.appendChild(hc);
    }
    if (activeRules.length === 0) {
      ruleCol.appendChild(makeEl('div', 'harness-insp-empty', `${opSlug} 当前无生效中的探针禁令或专项探针指令；仅防重签名与本题噪声基线生效。`));
    } else {
      for (const d of activeRules.slice(0, 6)) {
        const line = makeEl('div', 'cc-probe-rule-row');
        const isBan = d.directive_kind === 'BAN_HYPOTHESIS';
        line.appendChild(makeBadge(isBan ? '禁令' : '探针', isBan ? 'crimson' : 'amber'));
        const txt = makeEl('div', 'cc-probe-rule-text');
        txt.appendChild(makeEl('strong', '', d.title));
        const tags = d.criteria?.work_order?.mechanism_tags || [];
        if (tags.length > 0) {
          txt.appendChild(makeEl('span', 'panel-subtitle mono', `标签：${tags.join(', ')}`));
        }
        line.appendChild(txt);
        ruleCol.appendChild(line);
      }
    }
    policyGrid.appendChild(ruleCol);

    // Right: per-op X-Ray weight / headroom map
    const wtCol = makeEl('div', 'cc-probe-policy-col');
    wtCol.appendChild(makeEl('div', 'cc-probe-col-title', '本题 X-Ray 权重 / Headroom 方向图'));
    if (headroom.length === 0) {
      wtCol.appendChild(makeEl('div', 'harness-insp-empty', '暂无自动归纳的权重条目。下一条有效 X-Ray 探针回流后，探针分析师会自动更新本题权重图。'));
    } else {
      for (const h of headroom.slice(0, 6)) {
        const row = makeEl('div', 'cc-probe-headroom-row');
        const top = makeEl('div', 'cc-probe-headroom-top');
        top.appendChild(makeEl('span', 'mono', h.path || '--'));
        const ptsTxt = h.headroom_pts != null ? `空间 ${fmtNum(h.headroom_pts, 1)} pts` : (h.earned_pts != null ? `已得 ${fmtNum(h.earned_pts, 1)} pts` : '--');
        top.appendChild(makeEl('span', 'cc-probe-headroom-pts mono num', ptsTxt));
        row.appendChild(top);
        const metaParts = [];
        if (h.status) metaParts.push(h.status);
        if (h.confidence) metaParts.push(`置信 ${h.confidence}`);
        if (h.evidence_sig) metaParts.push(h.evidence_sig);
        if (metaParts.length > 0) row.appendChild(makeEl('div', 'panel-subtitle mono', metaParts.join(' · ')));
        wtCol.appendChild(row);
      }
    }
    policyGrid.appendChild(wtCol);
    card.appendChild(policyGrid);
  }

  function renderProbeGroupedOverview(allSlugs, factsByOp, recordsByOp) {
    const box = byId('cmd-probe-grouped-view');
    if (!box) return;
    clearChildren(box);

    const activeSlugs = [];
    const emptySlugs = [];
    for (const slug of allSlugs) {
      const recN = recordsByOp.get(slug)?.length || 0;
      const factN = factsByOp.get(slug)?.length || 0;
      const ruleN = (hState.directives || []).filter(
        (d) => d.op_slug === slug && d.status === 'active'
          && (d.directive_kind === 'BAN_HYPOTHESIS' || d.directive_kind === 'REQUEST_PROBE')
      ).length;
      if (recN > 0 || factN > 0 || ruleN > 0) activeSlugs.push({ slug, recN, factN, ruleN });
      else emptySlugs.push(slug);
    }
    activeSlugs.sort((a, b) => b.recN - a.recN || b.factN - a.factN || a.slug.localeCompare(b.slug));

    if (activeSlugs.length === 0) {
      box.appendChild(makeEl('div', 'empty-state', '暂无任何题目的探针记录或规则，可点击上方题目胶囊进入单题视图或补录。'));
    } else {
      const grid = makeEl('div', 'cc-probe-op-grid');
      for (const item of activeSlugs) {
        const { slug } = item;
        const opRecs = recordsByOp.get(slug) || [];
        const opFacts = factsByOp.get(slug) || [];
        const xrayRecs = opRecs.filter((r) => isXrayProbeRecord(r.probe_kind, r.target_signature));
        const opRules = (hState.directives || []).filter(
          (d) => d.op_slug === slug && d.status === 'active'
            && (d.directive_kind === 'BAN_HYPOTHESIS' || d.directive_kind === 'REQUEST_PROBE')
        );
        const banN = opRules.filter((d) => d.directive_kind === 'BAN_HYPOTHESIS').length;
        const latestRec = opRecs[0] || null;
        const latestFact = opFacts.find((f) => f.status === 'pinned') || opFacts[0] || null;
        const archShort = ARCHETYPE_SHORT[opArchetype(slug)] || 'MEM';

        const card = makeEl('div', 'cc-probe-op-card');
        const head = makeEl('div', 'cc-probe-op-card-head');
        const titleRow = makeEl('div', 'cc-probe-op-title-row');
        titleRow.appendChild(makeEl('span', 'cc-probe-op-slug mono', slug));
        titleRow.appendChild(makeBadge(archShort, 'cobalt', true));
        head.appendChild(titleRow);

        const enterBtn = makeEl('button', 'btn btn-ghost btn-xs', '查看本题规则 →');
        enterBtn.type = 'button';
        enterBtn.addEventListener('click', () => selectOp(slug));
        head.appendChild(enterBtn);
        card.appendChild(head);

        const metrics = makeEl('div', 'cc-probe-op-metrics');
        metrics.appendChild(makeBadge(`X-Ray ${xrayRecs.length}`, xrayRecs.length > 0 ? 'amber' : 'neutral', true));
        metrics.appendChild(makeBadge(`探针 ${opRecs.length}`, 'cobalt', true));
        metrics.appendChild(makeBadge(`事实 ${opFacts.length}`, opFacts.length > 0 ? 'emerald' : 'neutral', true));
        if (banN > 0) metrics.appendChild(makeBadge(`禁令 ${banN}`, 'crimson', true));
        card.appendChild(metrics);

        if (opRules.length > 0) {
          const ruleBox = makeEl('div', 'cc-probe-op-snippet is-rule');
          ruleBox.appendChild(makeEl('span', 'cc-probe-snippet-tag', '规则'));
          ruleBox.appendChild(makeEl('span', '', `${opRules[0].title}${opRules.length > 1 ? ` 等 ${opRules.length} 条` : ''}`));
          card.appendChild(ruleBox);
        }
        if (latestFact) {
          const factBox = makeEl('div', 'cc-probe-op-snippet is-fact');
          factBox.appendChild(makeEl('span', 'cc-probe-snippet-tag', latestFact.category === 'xray_summary' ? 'X-Ray' : '事实'));
          factBox.appendChild(makeEl('span', '', String(latestFact.fact_text || '').slice(0, 96)));
          card.appendChild(factBox);
        }
        if (latestRec) {
          const foot = makeEl('div', 'cc-probe-op-foot mono');
          const scorePart = latestRec.score != null ? `得分 ${fmtNum(latestRec.score, 2)}` : (PROBE_STATUS_ZH[latestRec.status] || latestRec.status);
          foot.textContent = `最新：${latestRec.target_signature} · ${scorePart} · ${fmtRelativeAge(latestRec.created_at)}`;
          card.appendChild(foot);
        }
        grid.appendChild(card);
      }
      box.appendChild(grid);
    }

    if (emptySlugs.length > 0) {
      const strip = makeEl('div', 'cc-probe-empty-strip');
      strip.appendChild(makeEl('span', 'panel-subtitle', '暂无探针数据的题目（各题规则独立，点击可进入配置/补录）：'));
      const pills = makeEl('div', 'cc-probe-empty-pills');
      for (const slug of emptySlugs) {
        const b = makeEl('button', 'cc-probe-empty-pill mono', slug);
        b.type = 'button';
        b.addEventListener('click', () => selectOp(slug));
        pills.appendChild(b);
      }
      strip.appendChild(pills);
      box.appendChild(strip);
    }
  }

  function renderProbes() {
    const factsBox = byId('cmd-probe-facts-list');
    const factsCountEl = byId('cmd-probe-facts-count');
    const tbody = byId('cmd-probe-records-tbody');
    const sumEl = byId('cmd-probes-summary');
    const singleView = byId('cmd-probe-single-view');
    const groupedView = byId('cmd-probe-grouped-view');

    const allFacts = hState.probes.facts || [];
    const allRecords = hState.probes.records || [];
    const factsByOp = new Map();
    const recordsByOp = new Map();
    const slugSet = new Set(getOpSlugs());
    for (const f of allFacts) {
      if (!f.op_slug) continue;
      slugSet.add(f.op_slug);
      if (!factsByOp.has(f.op_slug)) factsByOp.set(f.op_slug, []);
      factsByOp.get(f.op_slug).push(f);
    }
    for (const r of allRecords) {
      if (!r.op_slug) continue;
      slugSet.add(r.op_slug);
      if (!recordsByOp.has(r.op_slug)) recordsByOp.set(r.op_slug, []);
      recordsByOp.get(r.op_slug).push(r);
    }
    const allSlugs = [...slugSet].sort((a, b) => a.localeCompare(b));
    renderProbeOpTabs(allSlugs, factsByOp, recordsByOp);

    const filterOp = hState.selectedOp;
    const isSingle = Boolean(filterOp);
    if (singleView) singleView.hidden = !isSingle;
    if (groupedView) groupedView.hidden = isSingle;

    if (!isSingle) {
      const xrayTotal = allRecords.filter((r) => isXrayProbeRecord(r.probe_kind, r.target_signature)).length;
      if (sumEl) {
        sumEl.textContent = `${allSlugs.length} 题隔离 · X-Ray ${xrayTotal} · 探针 ${allRecords.length} · 事实 ${allFacts.length}`;
      }
      renderProbeGroupedOverview(allSlugs, factsByOp, recordsByOp);
      return;
    }

    const opFacts = factsByOp.get(filterOp) || [];
    const opRecords = recordsByOp.get(filterOp) || [];
    if (sumEl) {
      const xrayN = opRecords.filter((r) => isXrayProbeRecord(r.probe_kind, r.target_signature)).length;
      sumEl.textContent = `${filterOp} · X-Ray ${xrayN} · 探针 ${opRecords.length} · 事实 ${opFacts.length}`;
    }
    if (factsCountEl) factsCountEl.textContent = `${opFacts.length} 条`;

    renderProbeStrategyCard(filterOp, opFacts, opRecords);

    clearChildren(factsBox);
    if (opFacts.length === 0) {
      factsBox?.appendChild(
        makeEl('div', 'empty-state', `${filterOp} 暂无共享事实。每次有效探针或 X-Ray 回流后会自动总结写入本题共享事实库。`)
      );
    } else {
      for (const f of opFacts) appendProbeFactRow(factsBox, f, { showOpBadge: false });
    }

    document.querySelectorAll('[data-probe-filter]').forEach((btn) => {
      btn.classList.toggle('is-active', btn.dataset.probeFilter === hState.probeKindFilter);
    });
    const mode = hState.probeKindFilter || 'all';
    const filteredRecords = opRecords.filter((r) => {
      const isXray = isXrayProbeRecord(r.probe_kind, r.target_signature);
      if (mode === 'xray') return isXray;
      if (mode === 'candidate') return !isXray && !r.is_noise_only;
      if (mode === 'noise') return Boolean(r.is_noise_only);
      return true;
    });

    clearChildren(tbody);
    if (filteredRecords.length === 0) {
      const tr = document.createElement('tr');
      const td = makeEl('td', 'empty-state', mode === 'all' ? `${filterOp} 暂无探针发射或回流记录` : '当前筛选分类下暂无记录');
      td.colSpan = 6;
      tr.appendChild(td);
      tbody?.appendChild(tr);
      return;
    }
    for (const r of filteredRecords) {
      const tr = document.createElement('tr');
      const kindTd = document.createElement('td');
      const isXray = isXrayProbeRecord(r.probe_kind, r.target_signature);
      kindTd.appendChild(makeEl('div', '', PROBE_KIND_ZH[r.probe_kind] || r.probe_kind));
      if (isXray) kindTd.appendChild(makeBadge('X-Ray 权重', 'amber'));
      tr.appendChild(kindTd);
      tr.appendChild(makeEl('td', 'mono', r.target_signature));
      const stTd = document.createElement('td');
      const stVar = r.status === 'completed' ? 'emerald' : r.status === 'failed' ? 'crimson' : 'amber';
      stTd.appendChild(makeBadge(PROBE_STATUS_ZH[r.status] || r.status, stVar, true));
      if (r.is_noise_only) stTd.appendChild(makeBadge('波动噪声内', 'neutral'));
      tr.appendChild(stTd);
      tr.appendChild(
        makeEl(
          'td',
          'mono num',
          r.score != null ? `${fmtNum(r.score, 2)}${r.est_hid != null ? ` / 隐 ${fmtNum(r.est_hid, 2)}` : ''}` : '--'
        )
      );
      tr.appendChild(makeEl('td', '', r.conclusion || r.hypothesis || '--'));
      tr.appendChild(makeEl('td', 'mono', `${r.author_name || '--'} · ${fmtRelativeAge(r.created_at)}`));
      tbody?.appendChild(tr);
    }
  }

  /* ================================
     Right Inspector: Telemetry & Live MCP Injection Preview
     ================================ */
  function renderInspector() {
    const quotaLabel = byId('harness-insp-quota-val');
    const quotaBar = byId('harness-insp-quota-bar');
    const ctxVal = byId('harness-insp-ctx-val');
    const handoffEl = byId('harness-insp-handoff');
    const dirsBox = byId('harness-insp-dirs');
    const factsBox = byId('harness-insp-facts');
    const deadBox = byId('harness-insp-deadends');

    const activeProf = hState.profiles.find((p) => p.is_enabled) || hState.profiles[0];
    const used = Number(activeProf?.daily_calls_used || 0);
    const limit = Math.max(1, Number(activeProf?.daily_call_limit || 40));
    const pct = Math.min(100, Math.round((used * 100) / limit));

    if (quotaLabel) quotaLabel.textContent = `${used} / ${limit} 次`;
    if (quotaBar) {
      quotaBar.max = 100;
      quotaBar.value = pct;
      quotaBar.className = `health-progress ${pct >= 90 ? 'is-crit' : pct >= 70 ? 'is-warn' : 'is-ok'}`;
      quotaBar.setAttribute('aria-label', `今日调用额度 ${used} / ${limit}`);
    }
    if (ctxVal) {
      const eff = String(activeProf?.context_config?.reasoning_effort || '').trim();
      const effLabel = eff ? ` · 思考 ${REASONING_ZH[eff] || eff}` : '';
      const inTok = activeProf?.context_config?.max_context_tokens || 8192;
      const outTok = activeProf?.context_config?.max_output_tokens || 2048;
      ctxVal.textContent = `输入 ${inTok} tok · 输出 ${outTok} tok${effLabel} · 最近 ${activeProf?.context_config?.include_recent_runs ?? 8} 次实验`;
    }

    const op = hState.selectedOp;
    const activeDirs = hState.directives.filter(
      (d) => d.status === 'active' && (!op || d.op_slug === op)
    );
    const forceHandoff = activeDirs.some((d) => d.directive_kind === 'FORCE_HANDOFF');
    if (handoffEl) {
      handoffEl.textContent = forceHandoff ? '强制换班已激活' : '运行正常';
      handoffEl.className = `badge ${forceHandoff ? 'badge-crimson' : 'badge-emerald'}`;
    }

    clearChildren(dirsBox);
    if (activeDirs.length === 0) {
      dirsBox?.appendChild(makeEl('div', 'harness-insp-empty', '当前无生效强制指令'));
    } else {
      for (const d of activeDirs.slice(0, 5)) {
        const line = makeEl('div', 'harness-insp-row');
        line.appendChild(makeBadge(DIRECTIVE_KIND_ZH[d.directive_kind] || d.directive_kind, 'amber'));
        line.appendChild(makeEl('span', 'harness-insp-text', `${op ? '' : `[${d.op_slug}] `}${d.title}`));
        dirsBox?.appendChild(line);
      }
    }

    const opFacts = (hState.probes.facts || []).filter((f) => !op || f.op_slug === op);
    clearChildren(factsBox);
    if (opFacts.length === 0) {
      factsBox?.appendChild(makeEl('div', 'harness-insp-empty', '暂无探针共享事实'));
    } else {
      for (const f of opFacts.slice(0, 5)) {
        const line = makeEl('div', 'harness-insp-row');
        line.appendChild(makeBadge(f.status === 'pinned' ? '置顶' : '已证', f.status === 'pinned' ? 'emerald' : 'neutral'));
        line.appendChild(makeEl('span', 'harness-insp-text', `${op ? '' : `[${f.op_slug}] `}${f.fact_text}`));
        factsBox?.appendChild(line);
      }
    }

    clearChildren(deadBox);
    if (!op) {
      deadBox?.appendChild(
        makeEl('div', 'harness-insp-empty', '请在左侧选择具体算子，查看该题踩坑墓地')
      );
    } else {
      const dos = hState.dossierCache.get(op);
      const deadEnds = dos?.dossier?.dead_ends || [];
      if (deadEnds.length === 0) {
        deadBox?.appendChild(makeEl('div', 'harness-insp-empty', `${op} 暂无踩坑黑名单`));
      } else {
        for (const item of deadEnds.slice(-5).reverse()) {
          const line = makeEl('div', 'harness-insp-row');
          line.appendChild(makeBadge('禁用', 'crimson'));
          line.appendChild(makeEl('span', 'harness-insp-text', item));
          deadBox?.appendChild(line);
        }
      }
    }
  }

  /* ================================
     Center Pane 4: Settings (Providers / Profiles / Templates)
     ================================ */
  function fillProviderModelSelect(models, currentVal = '') {
    const sel = byId('cmd-prov-model-select');
    if (!sel) return;
    clearChildren(sel);
    const opt0 = document.createElement('option');
    opt0.value = '';
    opt0.textContent = models.length ? `已拉取 ${models.length} 个可用模型（选择）` : '先点「测试并拉取模型」或在右侧手填';
    sel.appendChild(opt0);
    for (const m of models) {
      const opt = document.createElement('option');
      opt.value = m;
      opt.textContent = m;
      sel.appendChild(opt);
    }
    if (currentVal && models.includes(currentVal)) sel.value = currentVal;
  }

  function fillProfileProviderDropdown() {
    const sel = byId('cmd-prof-provider');
    if (!sel) return;
    const prev = sel.value;
    clearChildren(sel);
    const opt0 = document.createElement('option');
    opt0.value = '';
    opt0.textContent = '自动使用首个启用的模型接口';
    sel.appendChild(opt0);
    for (const p of hState.providers) {
      const opt = document.createElement('option');
      opt.value = p.id;
      opt.textContent = `${p.name} (${p.default_model || p.base_url})`;
      sel.appendChild(opt);
    }
    if (prev) {
      sel.value = prev;
    } else if (!hState.editingProfileId) {
      const activeWithKey = hState.providers.filter((p) => p.is_active && p.has_api_key);
      if (activeWithKey.length === 1) sel.value = activeWithKey[0].id;
    }
    syncProfileModelDatalist();
  }

  function syncProfileModelDatalist() {
    const provId = byId('cmd-prof-provider')?.value || '';
    const dl = byId('cmd-prof-model-datalist');
    const modelInput = byId('cmd-prof-model');
    const activeWithKey = hState.providers.filter((p) => p.is_active && p.has_api_key);
    const resolvedProv = (provId ? hState.providers.find((p) => p.id === provId) : null) || activeWithKey[0] || null;
    if (modelInput) {
      modelInput.placeholder = resolvedProv?.default_model
        ? `留空将使用接口默认：${resolvedProv.default_model}`
        : '指定模型（留空用接口默认）';
    }
    if (!dl) return;
    clearChildren(dl);
    const models = new Set();
    for (const p of hState.providers) {
      if (!provId || p.id === provId) {
        if (p.default_model) models.add(p.default_model);
        for (const m of p.models_cache || []) models.add(m);
      }
    }
    for (const m of Array.from(models).sort()) {
      const opt = document.createElement('option');
      opt.value = m;
      dl.appendChild(opt);
    }
  }

  function resetProviderForm() {
    hState.editingProviderId = null;
    hState.fetchedModels = [];
    if (byId('cmd-prov-name')) byId('cmd-prov-name').value = '';
    if (byId('cmd-prov-url')) byId('cmd-prov-url').value = '';
    if (byId('cmd-prov-key')) byId('cmd-prov-key').value = '';
    if (byId('cmd-prov-model')) byId('cmd-prov-model').value = '';
    fillProviderModelSelect([], '');
    if (byId('cmd-prov-save-btn')) byId('cmd-prov-save-btn').textContent = '保存模型接口';
    if (byId('cmd-prov-cancel-btn')) byId('cmd-prov-cancel-btn').hidden = true;
  }

  function resetProfileForm() {
    hState.editingProfileId = null;
    if (byId('cmd-prof-name')) byId('cmd-prof-name').value = '';
    if (byId('cmd-prof-role')) byId('cmd-prof-role').value = 'commander';
    if (byId('cmd-prof-provider')) {
      const activeWithKey = hState.providers.filter((p) => p.is_active && p.has_api_key);
      byId('cmd-prof-provider').value = activeWithKey.length === 1 ? activeWithKey[0].id : '';
    }
    if (byId('cmd-prof-model')) byId('cmd-prof-model').value = '';
    if (byId('cmd-prof-automode')) byId('cmd-prof-automode').value = 'tiered_auto';
    if (byId('cmd-prof-range')) byId('cmd-prof-range').value = 'global';
    if (byId('cmd-prof-range-target')) byId('cmd-prof-range-target').value = '';
    if (byId('cmd-prof-reasoning')) byId('cmd-prof-reasoning').value = '';
    if (byId('cmd-prof-max-tokens')) byId('cmd-prof-max-tokens').value = 2048;
    if (byId('cmd-prof-timeout')) byId('cmd-prof-timeout').value = 180;
    if (byId('cmd-prof-ctx-tokens')) byId('cmd-prof-ctx-tokens').value = 8192;
    if (byId('cmd-prof-temp')) byId('cmd-prof-temp').value = 0.2;
    if (byId('cmd-prof-runs')) byId('cmd-prof-runs').value = 8;
    if (byId('cmd-prof-streak')) byId('cmd-prof-streak').value = 3;
    if (byId('cmd-prof-cooldown')) byId('cmd-prof-cooldown').value = 15;
    if (byId('cmd-prof-daily')) byId('cmd-prof-daily').value = 40;
    if (byId('cmd-prof-inc-dossier')) byId('cmd-prof-inc-dossier').checked = true;
    if (byId('cmd-prof-inc-probes')) byId('cmd-prof-inc-probes').checked = true;
    if (byId('cmd-prof-inc-dead')) byId('cmd-prof-inc-dead').checked = true;
    if (byId('cmd-prof-inc-skills')) byId('cmd-prof-inc-skills').checked = true;
    if (byId('cmd-prof-prompt-preset')) byId('cmd-prof-prompt-preset').value = '';
    if (byId('cmd-prof-prompt')) byId('cmd-prof-prompt').value = '';
    if (byId('cmd-prof-save-btn')) byId('cmd-prof-save-btn').textContent = '保存上下文配置';
    if (byId('cmd-prof-cancel-btn')) byId('cmd-prof-cancel-btn').hidden = true;
    syncProfileModelDatalist();
  }

  function resetTemplateForm() {
    hState.editingTemplateId = null;
    hState.editingTemplateKey = null;
    if (byId('cmd-tpl-category')) byId('cmd-tpl-category').value = 'prompt';
    if (byId('cmd-tpl-key')) byId('cmd-tpl-key').value = '';
    if (byId('cmd-tpl-title')) byId('cmd-tpl-title').value = '';
    if (byId('cmd-tpl-desc')) byId('cmd-tpl-desc').value = '';
    if (byId('cmd-tpl-json')) byId('cmd-tpl-json').value = '';
    if (byId('cmd-tpl-save-btn')) byId('cmd-tpl-save-btn').textContent = '保存 / 新增模板';
    if (byId('cmd-tpl-cancel-btn')) byId('cmd-tpl-cancel-btn').hidden = true;
  }

  function renderProviders() {
    const list = byId('cmd-providers-list');
    clearChildren(list);
    fillProfileProviderDropdown();
    if (hState.providers.length === 0) {
      list?.appendChild(
        makeEl(
          'div',
          'empty-state',
          state.isCaptain
            ? '尚未配置模型 API。填入 Base URL 与 API Key 点击「测试并拉取模型」即可。'
            : '尚未配置模型 API，请等待队长在后端接入。'
        )
      );
      return;
    }
    for (const p of hState.providers) {
      const row = makeEl('div', 'harness-stream-row');
      const head = makeEl('div', 'harness-row-head');
      const left = makeEl('div', 'op-tags-row');
      left.appendChild(makeEl('span', 'op-name', p.name));
      left.appendChild(makeBadge(p.is_active ? '已启用' : '已停用', p.is_active ? 'emerald' : 'neutral'));
      if (p.default_model) left.appendChild(makeBadge(p.default_model, 'cobalt', true));
      head.appendChild(left);
      head.appendChild(makeEl('span', 'panel-subtitle mono', `Key: ${p.api_key_masked || '未设置'} · ${(p.models_cache || []).length} 模型`));
      row.appendChild(head);
      row.appendChild(makeEl('div', 'panel-subtitle mono', p.base_url));

      if (state.isCaptain) {
        const actions = makeEl('div', 'node-controls');
        const editBtn = makeEl('button', 'btn btn-ghost btn-xs', '编辑');
        editBtn.type = 'button';
        editBtn.addEventListener('click', () => {
          hState.editingProviderId = p.id;
          hState.fetchedModels = [...(p.models_cache || [])];
          if (byId('cmd-prov-name')) byId('cmd-prov-name').value = p.name;
          if (byId('cmd-prov-url')) byId('cmd-prov-url').value = p.base_url;
          if (byId('cmd-prov-key')) byId('cmd-prov-key').value = '';
          if (byId('cmd-prov-model')) byId('cmd-prov-model').value = p.default_model || '';
          fillProviderModelSelect(hState.fetchedModels, p.default_model || '');
          if (byId('cmd-prov-save-btn')) byId('cmd-prov-save-btn').textContent = '更新模型接口';
          if (byId('cmd-prov-cancel-btn')) byId('cmd-prov-cancel-btn').hidden = false;
          showToast(`正在编辑「${p.name}」（API Key 留空则保持原密钥）`, 'info');
        });
        const fetchBtn = makeEl('button', 'btn btn-ghost btn-xs', '刷新模型列表');
        fetchBtn.type = 'button';
        fetchBtn.addEventListener('click', async () => {
          fetchBtn.disabled = true;
          try {
            const res = await apiFetch('/api/v1/commander/providers/fetch-models', {
              method: 'POST',
              body: JSON.stringify({ provider_id: p.id }),
            });
            showToast(`拉取成功：${res.count} 个模型（${res.latency_ms}ms）`, 'success');
            await loadCommanderTab({ refreshDossier: false });
          } catch (err) {
            showToast(`拉取失败：${err.message}`, 'error');
          } finally {
            fetchBtn.disabled = false;
          }
        });
        const delBtn = makeEl('button', 'btn btn-danger btn-xs', '删除');
        delBtn.type = 'button';
        delBtn.addEventListener('click', () => {
          askConfirm('删除模型接口', `确认删除模型接口「${p.name}」？`, async () => {
            try {
              await apiFetch(`/api/v1/commander/providers/${encodeURIComponent(p.id)}`, { method: 'DELETE' });
              if (hState.editingProviderId === p.id) resetProviderForm();
              showToast(`已删除「${p.name}」`, 'success');
              await loadCommanderTab({ refreshDossier: false });
            } catch (err) {
              showToast(`删除失败：${err.message}`, 'error');
            }
          });
        });
        actions.append(editBtn, fetchBtn, delBtn);
        row.appendChild(actions);
      }
      list?.appendChild(row);
    }
  }

  function renderProfiles() {
    const list = byId('cmd-profiles-list');
    clearChildren(list);
    if (hState.profiles.length === 0) {
      list?.appendChild(makeEl('div', 'empty-state', '暂无总指挥上下文配置'));
      return;
    }
    for (const p of hState.profiles) {
      const row = makeEl('div', 'harness-stream-row');
      const head = makeEl('div', 'harness-row-head');
      const left = makeEl('div', 'op-tags-row');
      left.appendChild(makeEl('span', 'op-name', p.name));
      left.appendChild(makeBadge(ROLE_KIND_ZH[p.role_kind] || p.role_kind || '总指挥', 'neutral'));
      left.appendChild(makeBadge(p.is_enabled ? '已启用' : '已停用', p.is_enabled ? 'emerald' : 'neutral'));
      left.appendChild(makeBadge(AUTO_MODE_ZH[p.auto_mode] || p.auto_mode, 'amber'));
      const b = resolveProfileBinding(p, hState.providers);
      if (b.missingProvider) {
        left.appendChild(makeBadge('未绑可用接口', 'crimson'));
      } else if (b.explicitProv) {
        left.appendChild(makeBadge(`接口:${b.prov.name}`, 'neutral'));
      } else {
        left.appendChild(makeBadge(`回退接口:${b.prov.name}`, 'amber'));
      }
      if (b.model) {
        left.appendChild(
          makeBadge(b.explicitModel ? b.model : `默认·${b.model}`, b.explicitModel ? 'cobalt' : 'neutral', true)
        );
      } else {
        left.appendChild(makeBadge('未指定模型', 'crimson'));
      }
      const pEffort = String(p.context_config?.reasoning_effort || '').trim();
      if (pEffort) left.appendChild(makeBadge(`思考:${REASONING_ZH[pEffort] || pEffort}`, 'neutral', true));
      head.appendChild(left);
      head.appendChild(
        makeEl(
          'span',
          'panel-subtitle mono num',
          `今日 ${p.daily_calls_used || 0}/${p.daily_call_limit} · 输入 ${p.context_config?.max_context_tokens || 8192} tok / 输出 ${p.context_config?.max_output_tokens || 2048} tok`
        )
      );
      row.appendChild(head);
      const rTxt =
        p.scope_type === 'global'
          ? '生效范围：全局 10 题'
          : `生效范围：${RANGE_TYPE_ZH[p.scope_type] || p.scope_type} = ${p.scope_target}`;
      row.appendChild(
        makeEl(
          'div',
          'panel-subtitle mono',
          `${rTxt} · 连败≥${p.trigger_config?.no_gain_streak || 3} · 冷却 ${p.trigger_config?.cooldown_minutes || 15}m`
        )
      );

      if (state.isCaptain) {
        const actions = makeEl('div', 'node-controls');
        const editBtn = makeEl('button', 'btn btn-ghost btn-xs', '载入编辑');
        editBtn.type = 'button';
        editBtn.addEventListener('click', () => {
          hState.editingProfileId = p.id;
          if (byId('cmd-prof-name')) byId('cmd-prof-name').value = p.name;
          if (byId('cmd-prof-role')) byId('cmd-prof-role').value = p.role_kind || 'commander';
          if (byId('cmd-prof-provider')) byId('cmd-prof-provider').value = p.provider_id || '';
          syncProfileModelDatalist();
          if (byId('cmd-prof-model')) byId('cmd-prof-model').value = p.model_name || '';
          if (byId('cmd-prof-automode')) byId('cmd-prof-automode').value = p.auto_mode || 'tiered_auto';
          if (byId('cmd-prof-range')) byId('cmd-prof-range').value = p.scope_type || 'global';
          if (byId('cmd-prof-range-target')) byId('cmd-prof-range-target').value = p.scope_target || '';
          if (byId('cmd-prof-reasoning')) byId('cmd-prof-reasoning').value = p.context_config?.reasoning_effort || '';
          if (byId('cmd-prof-max-tokens')) byId('cmd-prof-max-tokens').value = p.context_config?.max_output_tokens ?? 2048;
          if (byId('cmd-prof-timeout')) byId('cmd-prof-timeout').value = p.context_config?.timeout_sec ?? 180;
          if (byId('cmd-prof-ctx-tokens')) byId('cmd-prof-ctx-tokens').value = p.context_config?.max_context_tokens ?? 8192;
          if (byId('cmd-prof-temp')) byId('cmd-prof-temp').value = p.context_config?.temperature ?? 0.2;
          if (byId('cmd-prof-runs')) byId('cmd-prof-runs').value = p.context_config?.include_recent_runs ?? 8;
          if (byId('cmd-prof-streak')) byId('cmd-prof-streak').value = p.trigger_config?.no_gain_streak ?? 3;
          if (byId('cmd-prof-cooldown')) byId('cmd-prof-cooldown').value = p.trigger_config?.cooldown_minutes ?? 15;
          if (byId('cmd-prof-daily')) byId('cmd-prof-daily').value = p.daily_call_limit ?? 40;
          if (byId('cmd-prof-prompt')) byId('cmd-prof-prompt').value = p.system_prompt || '';
          if (byId('cmd-prof-inc-dossier')) byId('cmd-prof-inc-dossier').checked = p.context_config?.include_dossier !== false;
          if (byId('cmd-prof-inc-probes')) byId('cmd-prof-inc-probes').checked = p.context_config?.include_probe_facts !== false;
          if (byId('cmd-prof-inc-dead')) byId('cmd-prof-inc-dead').checked = p.context_config?.include_dead_ends !== false;
          if (byId('cmd-prof-inc-skills')) byId('cmd-prof-inc-skills').checked = p.context_config?.include_skill_rules !== false;
          if (byId('cmd-prof-save-btn')) byId('cmd-prof-save-btn').textContent = '更新上下文配置';
          if (byId('cmd-prof-cancel-btn')) byId('cmd-prof-cancel-btn').hidden = false;
          showToast(`已载入「${p.name}」`, 'info');
        });
        const delBtn = makeEl('button', 'btn btn-danger btn-xs', '删除');
        delBtn.type = 'button';
        delBtn.addEventListener('click', () => {
          askConfirm('删除指挥配置', `确认删除配置「${p.name}」？`, async () => {
            try {
              await apiFetch(`/api/v1/commander/profiles/${encodeURIComponent(p.id)}`, { method: 'DELETE' });
              if (hState.editingProfileId === p.id) resetProfileForm();
              showToast('配置已删除', 'success');
              await loadCommanderTab({ refreshDossier: false });
            } catch (err) {
              showToast(`删除失败：${err.message}`, 'error');
            }
          });
        });
        actions.append(editBtn, delBtn);
        row.appendChild(actions);
      }
      list?.appendChild(row);
    }
  }

  function renderTemplates() {
    const list = byId('cmd-templates-list');
    const promptPick = byId('cmd-prof-prompt-preset');
    clearChildren(list);
    if (promptPick) {
      clearChildren(promptPick);
      const def = document.createElement('option');
      def.value = '';
      def.textContent = '从预置 Prompt 模板一键填入...';
      promptPick.appendChild(def);
    }

    for (const t of hState.templates) {
      if (t.category === 'prompt' && promptPick) {
        const opt = document.createElement('option');
        opt.value = t.id;
        opt.textContent = t.title;
        promptPick.appendChild(opt);
      }
      if (hState.tplFilter !== 'all' && t.category !== hState.tplFilter) continue;

      const row = makeEl('div', 'harness-stream-row');
      const head = makeEl('div', 'harness-row-head');
      const left = makeEl('div', 'op-tags-row');
      const catZh = t.category === 'prompt' ? 'Prompt' : t.category === 'archetype' ? '瓶颈家族' : '单题档案';
      left.appendChild(makeBadge(catZh, t.category === 'archetype' ? 'cobalt' : t.category === 'prompt' ? 'emerald' : 'amber'));
      left.appendChild(makeEl('span', 'op-name', t.title));
      if (t.is_builtin) left.appendChild(makeBadge('预置', 'neutral'));
      head.appendChild(left);
      head.appendChild(makeEl('span', 'panel-subtitle mono', t.template_key));
      row.appendChild(head);
      if (t.description) row.appendChild(makeEl('div', 'panel-subtitle', t.description));

      const preview =
        t.category === 'prompt'
          ? String(t.content?.system_prompt || '').slice(0, 200)
          : t.category === 'archetype'
            ? (t.content?.checklist || []).join('；').slice(0, 200)
            : String(t.content?.hard_constraints || '').slice(0, 200);
      if (preview) row.appendChild(makeEl('div', 'harness-row-body mono', preview));

      if (state.isCaptain) {
        const actions = makeEl('div', 'node-controls');
        const editBtn = makeEl('button', 'btn btn-ghost btn-xs', '编辑 / 克隆');
        editBtn.type = 'button';
        editBtn.addEventListener('click', () => {
          hState.editingTemplateId = t.id;
          hState.editingTemplateKey = t.template_key;
          if (byId('cmd-tpl-category')) byId('cmd-tpl-category').value = t.category;
          if (byId('cmd-tpl-key')) byId('cmd-tpl-key').value = t.template_key;
          if (byId('cmd-tpl-title')) byId('cmd-tpl-title').value = t.title;
          if (byId('cmd-tpl-desc')) byId('cmd-tpl-desc').value = t.description || '';
          if (byId('cmd-tpl-json')) byId('cmd-tpl-json').value = JSON.stringify(t.content || {}, null, 2);
          if (byId('cmd-tpl-save-btn')) byId('cmd-tpl-save-btn').textContent = '更新模板（改 key 可另存）';
          if (byId('cmd-tpl-cancel-btn')) byId('cmd-tpl-cancel-btn').hidden = false;
          showToast(`已载入「${t.title}」，改 key 可另存为新模板`, 'info');
        });
        actions.appendChild(editBtn);
        if (!t.is_builtin) {
          const delBtn = makeEl('button', 'btn btn-danger btn-xs', '删除');
          delBtn.type = 'button';
          delBtn.addEventListener('click', () => {
            askConfirm('删除自定义模板', `确认删除模板「${t.title}」？`, async () => {
              try {
                await apiFetch(`/api/v1/commander/templates/${encodeURIComponent(t.id)}`, { method: 'DELETE' });
                if (hState.editingTemplateId === t.id) resetTemplateForm();
                showToast('模板已删除', 'success');
                await loadCommanderTab({ refreshDossier: false });
              } catch (err) {
                showToast(`删除失败：${err.message}`, 'error');
              }
            });
          });
          actions.appendChild(delBtn);
        }
        row.appendChild(actions);
      }
      list?.appendChild(row);
    }
  }

  async function loadDossier(opSlug) {
    if (!opSlug) return;
    const seq = ++hState.dossierReqSeq;
    try {
      const res = await apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(opSlug)}/dossier`);
      if (seq !== hState.dossierReqSeq) return;
      hState.dossierCache.set(opSlug, res);
      if (byId('cmd-dossier-op')) byId('cmd-dossier-op').value = opSlug;
      if (byId('cmd-dossier-arch')) byId('cmd-dossier-arch').value = res.archetype || 'MEMORY_BOUND';
      if (byId('cmd-dossier-constraints')) byId('cmd-dossier-constraints').value = res.dossier?.hard_constraints || '';
      if (byId('cmd-dossier-focus')) byId('cmd-dossier-focus').value = res.dossier?.tbe_focus || '';
      if (byId('cmd-dossier-deadends')) byId('cmd-dossier-deadends').value = (res.dossier?.dead_ends || []).join('\n');
      if (byId('cmd-dossier-notes')) byId('cmd-dossier-notes').value = res.dossier?.notes || '';
      renderInspector();
      renderStageHeader();
      if (hState.stageTab === 'probes') renderProbes();
    } catch (err) {
      if (seq === hState.dossierReqSeq) {
        showToast(`读取单题档案失败：${err.message}`, 'error');
      }
    }
  }

  async function loadCommanderTab({ refreshDossier = true } = {}) {
    applyRoleVisibility();
    byId('council').hidden = hState.stageTab !== 'council';
    if (hState.stageTab === 'council') {
      if (isContributorOrAbove()) council.open();
      else setStageTab('stream');
    }
    document.querySelector('[data-stage-tab="council"]').hidden = !isContributorOrAbove();
    // Reconnect after a previous SSE failure while the tab was hidden.
    startCommandCenterSse();
    populateOpSelect(byId('harness-composer-op'), hState.selectedOp, '03-ctclossv2', true);
    populateOpSelect(byId('cmd-probe-rec-op'), hState.selectedOp);
    populateOpSelect(byId('cmd-dossier-op'), hState.selectedOp);
    const targetOp = hState.selectedOp || byId('cmd-dossier-op')?.value || activeOpOrDefault();

    const archSel = byId('cmd-dossier-arch');
    if (archSel && archSel.options.length === 0) {
      for (const a of ARCHETYPE_OPTIONS) {
        const opt = document.createElement('option');
        opt.value = a.value;
        opt.textContent = a.label;
        archSel.appendChild(opt);
      }
    }

    try {
      const [overview, probeData] = await Promise.all([
        apiFetch('/api/v1/commander/overview'),
        apiFetch('/api/v1/probes'),
      ]);
      // Command-center status is additive. A missing endpoint must not prevent
      // the legacy commander and probe ledger from loading.
      await loadCommandCenterState();
      try {
        await ensureCommandThread();
      } catch (_err) {
        // A read-only user or an unapplied migration can still use the legacy stream.
      }
      hState.providers = overview.providers || [];
      hState.profiles = overview.profiles || [];
      hState.templates = overview.templates || [];
      hState.tickets = overview.tickets || [];
      hState.directives = overview.directives || [];
      hState.interactions = overview.interactions || [];
      hState.probes = probeData || { records: [], facts: [], stats_by_op: {} };

      if (hState.editingProviderId && !hState.providers.some((p) => p.id === hState.editingProviderId)) {
        resetProviderForm();
      }
      if (hState.editingProfileId && !hState.profiles.some((p) => p.id === hState.editingProfileId)) {
        resetProfileForm();
      }
      if (hState.editingTemplateId && !hState.templates.some((t) => t.id === hState.editingTemplateId)) {
        resetTemplateForm();
      }

      renderTopBar();
      renderCommandCenter();
      renderRail();
      renderStageHeader();
      renderStream();
      renderProbes();
      renderProviders();
      renderProfiles();
      renderTemplates();
      renderInspector();
      if (refreshDossier) {
        loadDossier(targetOp);
      }
    } catch (err) {
      if (byId('harness-status-dot')) byId('harness-status-dot').className = 'dot dot-crimson';
      if (byId('harness-status-text')) byId('harness-status-text').textContent = `总指挥加载失败：${err.message}`;
      showToast(`加载总指挥台失败：${err.message}`, 'error');
    }
  }

  /* ================================
     Event Wiring
     ================================ */
  byId('harness-rail-search')?.addEventListener('input', (e) => {
    hState.railQuery = e.target.value || '';
    renderRail();
  });

  document.querySelectorAll('[data-stage-tab]').forEach((btn) => {
    btn.addEventListener('click', () => setStageTab(btn.dataset.stageTab));
  });

  document.querySelectorAll('[data-settings-tab]').forEach((btn) => {
    btn.addEventListener('click', () => setSettingsTab(btn.dataset.settingsTab));
  });

  document.querySelectorAll('[data-tpl-filter]').forEach((btn) => {
    btn.addEventListener('click', () => {
      hState.tplFilter = btn.dataset.tplFilter;
      document.querySelectorAll('[data-tpl-filter]').forEach((b) => {
        b.classList.toggle('is-active', b.dataset.tplFilter === hState.tplFilter);
      });
      renderTemplates();
    });
  });

  document.querySelectorAll('[data-composer-mode]').forEach((btn) => {
    btn.addEventListener('click', () => setComposerMode(btn.dataset.composerMode));
  });

  byId('harness-composer-op')?.addEventListener('change', (event) => {
    const nextOp = event.target.value || '';
    if (nextOp !== hState.selectedOp) selectOp(nextOp);
  });

  byId('btn-refresh-commander')?.addEventListener('click', () => loadCommanderTab());
  byId('cc-clear-focus')?.addEventListener('click', () => selectOp(''));
  byId('btn-cc-open-create-task')?.addEventListener('click', openCreateTaskModal);
  byId('btn-close-cc-create-task')?.addEventListener('click', closeCreateTaskModal);
  byId('btn-cc-create-task-cancel')?.addEventListener('click', closeCreateTaskModal);
  byId('cc-create-task-modal')?.addEventListener('click', (e) => {
    if (e.target === e.currentTarget) closeCreateTaskModal();
  });
  byId('cc-create-task-form')?.addEventListener('submit', (e) => {
    e.preventDefault();
    if (!state.isCaptain) return;
    const submitBtn = byId('btn-cc-create-task-submit');
    const op_slug = (byId('cc-task-op')?.value || '').trim();
    const task_kind = (byId('cc-task-kind')?.value || 'REDIRECT').trim();
    const title = (byId('cc-task-title')?.value || '').trim();
    const goal = (byId('cc-task-goal')?.value || '').trim();
    const expected_signal = (byId('cc-task-signal')?.value || '').trim();
    const target_agent = (byId('cc-task-agent')?.value || '').trim();
    const prioRaw = Number(byId('cc-task-priority')?.value || 50);
    const priority = Number.isFinite(prioRaw) ? Math.min(200, Math.max(1, Math.round(prioRaw))) : 50;
    if (!op_slug || !title) {
      showToast('请选择题目并填写任务标题', 'warn');
      return;
    }
    const lockedOp = hState.selectedOp || null;
    withBusyButton(submitBtn, async () => {
      try {
        await apiFetch('/api/v1/command-center/tasks', {
          method: 'POST',
          body: JSON.stringify({
            op_slug,
            task_kind,
            title,
            goal,
            expected_signal,
            target_agent,
            priority,
            requested_op_slug: lockedOp,
            scope_policy: lockedOp ? 'STRICT_OP' : 'GLOBAL',
          }),
        });
        showToast(`已创建 ${op_slug} 任务：${title}`, 'success');
        closeCreateTaskModal();
        await loadCommanderTab({ refreshDossier: false });
      } catch (err) {
        showToast(`创建任务失败：${err.message}`, 'error');
      }
    });
  });
  byId('btn-close-cc-verify-task')?.addEventListener('click', closeVerifyTaskModal);
  byId('cc-verify-task-modal')?.addEventListener('click', (e) => {
    if (e.target === e.currentTarget) closeVerifyTaskModal();
  });
  byId('btn-cc-verify-pass')?.addEventListener('click', (e) => submitVerifyTask(true, e.currentTarget));
  byId('btn-cc-verify-fail')?.addEventListener('click', (e) => submitVerifyTask(false, e.currentTarget));
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    if (!byId('cc-create-task-modal')?.hidden) closeCreateTaskModal();
    if (!byId('cc-verify-task-modal')?.hidden) closeVerifyTaskModal();
  });
  byId('btn-cc-jump-compute')?.addEventListener('click', () => {
    byId('tab-btn-compute')?.click();
  });

  byId('btn-cmd-scan-tickets')?.addEventListener('click', (e) => {
    e.preventDefault();
    e.stopPropagation();
    const scanBtn = byId('btn-cmd-scan-tickets');
    withBusyButton(scanBtn, async () => {
      try {
        const res = await apiFetch('/api/v1/commander/tickets/scan', { method: 'POST' });
        showToast(res.count > 0 ? `扫描发现 ${res.count} 条新异常工单` : '扫描完成，当前无新增异常', 'success');
        await loadCommanderTab({ refreshDossier: false });
      } catch (err) {
        showToast(`异常扫描失败：${err.message}`, 'error');
      }
    });
  });

  // Bottom Codex Composer submit (+ Cmd/Ctrl+Enter shortcut)
  async function submitComposer() {
    if (hState.composerBusy || !isContributorOrAbove() || byId('harness-composer')?.hidden) return;
    if (!state.isCaptain && (hState.composerMode === 'directive' || hState.composerMode === 'fact')) return;
    const composerOp = byId('harness-composer-op')?.value || '';
    const focusOp = hState.selectedOp || composerOp || '';
    const textVal = (byId('harness-comp-text')?.value || '').trim();
    const sendBtn = byId('harness-comp-send');
    hState.composerBusy = true;
    if (sendBtn) sendBtn.disabled = true;
    try {
      if (hState.composerMode === 'call') {
        const thread = await ensureCommandThread(focusOp);
        const message = await apiFetch(
          `/api/v1/command-center/threads/${encodeURIComponent(thread.id)}/messages`,
          {
          method: 'POST',
            body: JSON.stringify({
              content: textVal || '请读取当前客观战报，给出本题下一步判断。',
              intent: 'ask_status',
              request_command: false,
              focus_op_slug: focusOp || null,
            }),
          }
        );
        if (byId('harness-comp-text')) byId('harness-comp-text').value = '';
        showToast('问题已提交，总指挥正在处理', 'success');
        await loadCommandThread(thread.id);
        startDialoguePolling(thread.id, message.id);
      } else if (hState.composerMode === 'directive') {
        const title = (byId('harness-comp-title')?.value || '').trim();
        const directive_kind = byId('harness-comp-dir-kind')?.value || 'REDIRECT';
        if (!title) {
          showToast('请填写指令标题', 'warn');
          return;
        }
        const thread = await ensureCommandThread(focusOp);
        const commandText = [
          `人工指令类型：${directive_kind}`,
          `指令标题：${title}`,
          `指令要求：${textVal || '请根据当前题目战报给出可执行方案。'}`,
        ].join('\n');
        const message = await apiFetch(
          `/api/v1/command-center/threads/${encodeURIComponent(thread.id)}/messages`,
          {
          method: 'POST',
            body: JSON.stringify({
              content: commandText,
              intent: 'preview_command',
              request_command: true,
              focus_op_slug: focusOp || null,
            }),
          }
        );
        if (byId('harness-comp-title')) byId('harness-comp-title').value = '';
        if (byId('harness-comp-text')) byId('harness-comp-text').value = '';
        showToast('指令已提交，等待总指挥生成预览', 'success');
        await loadCommandThread(thread.id);
        startDialoguePolling(thread.id, message.id);
      } else {
        const category = byId('harness-comp-fact-cat')?.value || 'hidden_score';
        const target_signature = (byId('harness-comp-fact-sig')?.value || '').trim();
        if (!textVal) {
          showToast('请填写探针事实结论', 'warn');
          return;
        }
        await apiFetch('/api/v1/probes/facts', {
          method: 'POST',
          body: JSON.stringify({ op_slug: focusOp || activeOpOrDefault(), category, target_signature, fact_text: textVal, status: 'verified' }),
        });
        if (byId('harness-comp-fact-sig')) byId('harness-comp-fact-sig').value = '';
        if (byId('harness-comp-text')) byId('harness-comp-text').value = '';
        showToast(`已沉淀 ${focusOp || activeOpOrDefault()} 共享探针事实`, 'success');
      }
      await loadCommanderTab({ refreshDossier: false });
    } catch (err) {
      showToast(`提交失败：${err.message}`, 'error');
    } finally {
      hState.composerBusy = false;
      if (sendBtn) sendBtn.disabled = false;
    }
  }

  byId('harness-composer')?.addEventListener('submit', (e) => {
    e.preventDefault();
    submitComposer();
  });
  byId('harness-comp-text')?.addEventListener('keydown', (e) => {
    if (e.isComposing) return;
    const isModEnter = (e.metaKey || e.ctrlKey) && e.key === 'Enter';
    const isPlainEnter = hState.composerMode === 'call' && e.key === 'Enter' && !e.shiftKey;
    if (isModEnter || isPlainEnter) {
      e.preventDefault();
      submitComposer();
    }
  });
  document.querySelectorAll('.harness-qchip[data-qprompt]').forEach((chip) => {
    chip.addEventListener('click', () => {
      const ta = byId('harness-comp-text');
      if (!ta) return;
      const snippet = chip.getAttribute('data-qprompt') || '';
      ta.value = ta.value.trim() ? `${ta.value.trim()}\n${snippet}` : snippet;
      ta.focus();
    });
  });

  // Manual probe record form
  byId('cmd-probe-kind-filters')?.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-probe-filter]');
    if (!btn) return;
    hState.probeKindFilter = btn.dataset.probeFilter || 'all';
    renderProbes();
  });

  byId('cmd-probe-record-form')?.addEventListener('submit', (e) => {
    e.preventDefault();
    if (!isContributorOrAbove()) return;
    const submitBtn = e.currentTarget.querySelector('button[type="submit"]');
    const op_slug = byId('cmd-probe-rec-op')?.value || activeOpOrDefault();
    const probe_kind = byId('cmd-probe-rec-kind')?.value || 'hidden_score';
    const target_signature = (byId('cmd-probe-rec-sig')?.value || '').trim();
    const scoreRaw = (byId('cmd-probe-rec-score')?.value || '').trim();
    const estRaw = (byId('cmd-probe-rec-est')?.value || '').trim();
    const conclusion = (byId('cmd-probe-rec-conclusion')?.value || '').trim();
    const envRaw = (byId('cmd-probe-rec-env')?.value || '').trim();
    if (!target_signature) {
      showToast('请填写目标签名（防重键）', 'warn');
      return;
    }
    let environment = null;
    if (envRaw) {
      try {
        const parsed = JSON.parse(envRaw);
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          showToast('执行环境必须是 JSON 对象，例如 {"soc":"910B"}', 'warn');
          return;
        }
        environment = parsed;
      } catch (_err) {
        showToast('执行环境 JSON 格式无效', 'warn');
        return;
      }
    }
    withBusyButton(submitBtn, async () => {
      try {
        const body = {
          op_slug,
          probe_kind,
          target_signature,
          score: scoreRaw ? Number(scoreRaw) : null,
          est_hid: estRaw ? Number(estRaw) : null,
          conclusion,
          status: 'completed',
        };
        if (environment) body.environment = environment;
        await apiFetch('/api/v1/probes/complete', {
          method: 'POST',
          body: JSON.stringify(body),
        });
        if (byId('cmd-probe-rec-sig')) byId('cmd-probe-rec-sig').value = '';
        if (byId('cmd-probe-rec-score')) byId('cmd-probe-rec-score').value = '';
        if (byId('cmd-probe-rec-est')) byId('cmd-probe-rec-est').value = '';
        if (byId('cmd-probe-rec-conclusion')) byId('cmd-probe-rec-conclusion').value = '';
        if (byId('cmd-probe-rec-env')) byId('cmd-probe-rec-env').value = '';
        showToast('探针结果已入账并自动提炼共享事实', 'success');
        await loadCommanderTab({ refreshDossier: false });
      } catch (err) {
        showToast(`入账失败：${err.message}`, 'error');
      }
    });
  });

  // Provider form
  byId('btn-cmd-fetch-models')?.addEventListener('click', async () => {
    const base_url = (byId('cmd-prov-url')?.value || '').trim();
    const api_key = (byId('cmd-prov-key')?.value || '').trim();
    if (!base_url && !hState.editingProviderId) {
      showToast('请先填写 Base URL', 'warn');
      return;
    }
    const btn = byId('btn-cmd-fetch-models');
    if (btn) {
      btn.disabled = true;
      btn.textContent = '拉取中...';
    }
    try {
      const res = await apiFetch('/api/v1/commander/providers/fetch-models', {
        method: 'POST',
        body: JSON.stringify({
          provider_id: hState.editingProviderId || null,
          base_url: base_url || null,
          api_key: api_key || null,
        }),
      });
      hState.fetchedModels = res.models || [];
      fillProviderModelSelect(hState.fetchedModels, byId('cmd-prov-model')?.value || '');
      if (hState.fetchedModels.length > 0 && !byId('cmd-prov-model')?.value) {
        byId('cmd-prov-model').value = hState.fetchedModels[0];
      }
      showToast(`拉取成功：${res.count} 个可用模型（${res.latency_ms}ms）`, 'success');
    } catch (err) {
      showToast(`拉取失败：${err.message}`, 'error');
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = '测试并拉取模型';
      }
    }
  });

  byId('cmd-prov-model-select')?.addEventListener('change', (e) => {
    if (e.target.value && byId('cmd-prov-model')) {
      byId('cmd-prov-model').value = e.target.value;
    }
  });

  byId('cmd-provider-form')?.addEventListener('submit', (e) => {
    e.preventDefault();
    if (!state.isCaptain) return;
    const saveBtn = byId('cmd-prov-save-btn');
    const name = (byId('cmd-prov-name')?.value || '').trim();
    const base_url = (byId('cmd-prov-url')?.value || '').trim();
    const api_key = (byId('cmd-prov-key')?.value || '').trim();
    const default_model = (byId('cmd-prov-model')?.value || '').trim();
    if (!name || !base_url) {
      showToast('请填写接口名称与 Base URL', 'warn');
      return;
    }
    const payload = {
      name,
      base_url,
      default_model,
      models_cache: hState.fetchedModels.length ? hState.fetchedModels : undefined,
      is_active: true,
    };
    if (api_key) payload.api_key = api_key;
    withBusyButton(saveBtn, async () => {
      try {
        if (hState.editingProviderId) {
          await apiFetch(`/api/v1/commander/providers/${encodeURIComponent(hState.editingProviderId)}`, {
            method: 'PATCH',
            body: JSON.stringify(payload),
          });
          showToast(`模型接口「${name}」已更新`, 'success');
        } else {
          await apiFetch('/api/v1/commander/providers', {
            method: 'POST',
            body: JSON.stringify(payload),
          });
          showToast(`模型接口「${name}」已保存`, 'success');
        }
        resetProviderForm();
        await loadCommanderTab({ refreshDossier: false });
      } catch (err) {
        showToast(`保存失败：${err.message}`, 'error');
      }
    });
  });

  byId('cmd-prov-cancel-btn')?.addEventListener('click', () => {
    resetProviderForm();
    showToast('已退出模型接口编辑', 'info');
  });

  // Profile form
  byId('cmd-prof-provider')?.addEventListener('change', syncProfileModelDatalist);
  byId('cmd-prof-prompt-preset')?.addEventListener('change', (e) => {
    const tpl = hState.templates.find((t) => t.id === e.target.value);
    if (tpl && byId('cmd-prof-prompt')) {
      byId('cmd-prof-prompt').value = tpl.content?.system_prompt || '';
      showToast(`已填入预置 Prompt：${tpl.title}`, 'success');
    }
  });

  byId('cmd-profile-form')?.addEventListener('submit', (e) => {
    e.preventDefault();
    if (!state.isCaptain) return;
    const saveBtn = byId('cmd-prof-save-btn');
    const name = (byId('cmd-prof-name')?.value || '').trim();
    if (!name) {
      showToast('请填写指挥配置名称', 'warn');
      return;
    }
    const payload = {
      name,
      role_kind: byId('cmd-prof-role')?.value || 'commander',
      provider_id: byId('cmd-prof-provider')?.value || null,
      model_name: (byId('cmd-prof-model')?.value || '').trim(),
      auto_mode: byId('cmd-prof-automode')?.value || 'tiered_auto',
      scope_type: byId('cmd-prof-range')?.value || 'global',
      scope_target: (byId('cmd-prof-range-target')?.value || '').trim(),
      daily_call_limit: Number(byId('cmd-prof-daily')?.value || 40),
      system_prompt: byId('cmd-prof-prompt')?.value || '',
      context_config: {
        max_context_tokens: Number(byId('cmd-prof-ctx-tokens')?.value || 8192),
        max_output_tokens: Number(byId('cmd-prof-max-tokens')?.value || 2048),
        timeout_sec: Number(byId('cmd-prof-timeout')?.value || 180),
        reasoning_effort: (byId('cmd-prof-reasoning')?.value || '').trim(),
        temperature: Number(byId('cmd-prof-temp')?.value || 0.2),
        include_recent_runs: Number(byId('cmd-prof-runs')?.value || 8),
        include_dossier: Boolean(byId('cmd-prof-inc-dossier')?.checked),
        include_probe_facts: Boolean(byId('cmd-prof-inc-probes')?.checked),
        include_dead_ends: Boolean(byId('cmd-prof-inc-dead')?.checked),
        include_skill_rules: Boolean(byId('cmd-prof-inc-skills')?.checked),
      },
      trigger_config: {
        no_gain_streak: Number(byId('cmd-prof-streak')?.value || 3),
        cooldown_minutes: Number(byId('cmd-prof-cooldown')?.value || 15),
      },
      is_enabled: true,
    };
    withBusyButton(saveBtn, async () => {
      try {
        if (hState.editingProfileId) {
          await apiFetch(`/api/v1/commander/profiles/${encodeURIComponent(hState.editingProfileId)}`, {
            method: 'PATCH',
            body: JSON.stringify(payload),
          });
          showToast(`上下文配置「${name}」已更新`, 'success');
        } else {
          await apiFetch('/api/v1/commander/profiles', {
            method: 'POST',
            body: JSON.stringify(payload),
          });
          showToast(`上下文配置「${name}」已保存`, 'success');
        }
        resetProfileForm();
        await loadCommanderTab({ refreshDossier: false });
      } catch (err) {
        showToast(`保存失败：${err.message}`, 'error');
      }
    });
  });

  byId('cmd-prof-cancel-btn')?.addEventListener('click', () => {
    resetProfileForm();
    showToast('已退出上下文配置编辑', 'info');
  });

  // Dossier & Templates
  byId('cmd-dossier-op')?.addEventListener('change', (e) => {
    if (e.target.value) {
      selectOp(e.target.value);
    }
  });

  byId('cmd-dossier-form')?.addEventListener('submit', (e) => {
    e.preventDefault();
    if (!state.isCaptain) return;
    const submitBtn = e.currentTarget.querySelector('button[type="submit"]');
    const op_slug = byId('cmd-dossier-op')?.value || activeOpOrDefault();
    const dead_ends = (byId('cmd-dossier-deadends')?.value || '')
      .split('\n')
      .map((s) => s.trim())
      .filter(Boolean);
    withBusyButton(submitBtn, async () => {
      try {
        const updated = await apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(op_slug)}/dossier`, {
          method: 'PATCH',
          body: JSON.stringify({
            archetype: byId('cmd-dossier-arch')?.value || 'MEMORY_BOUND',
            hard_constraints: byId('cmd-dossier-constraints')?.value || '',
            tbe_focus: byId('cmd-dossier-focus')?.value || '',
            dead_ends,
            notes: byId('cmd-dossier-notes')?.value || '',
          }),
        });
        hState.dossierCache.set(op_slug, updated);
        renderRail();
        renderStageHeader();
        renderInspector();
        showToast(`已保存 ${op_slug} 单题战术档案`, 'success');
      } catch (err) {
        showToast(`保存失败：${err.message}`, 'error');
      }
    });
  });

  byId('cmd-template-form')?.addEventListener('submit', (e) => {
    e.preventDefault();
    if (!state.isCaptain) return;
    const saveBtn = byId('cmd-tpl-save-btn');
    const category = byId('cmd-tpl-category')?.value || 'prompt';
    const template_key = (byId('cmd-tpl-key')?.value || '').trim();
    const title = (byId('cmd-tpl-title')?.value || '').trim();
    const description = (byId('cmd-tpl-desc')?.value || '').trim();
    if (!template_key || !title) {
      showToast('请填写模板 key 与标题', 'warn');
      return;
    }
    let content = {};
    try {
      const parsed = JSON.parse(byId('cmd-tpl-json')?.value || '{}');
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        showToast('模板内容必须是 JSON 对象', 'error');
        return;
      }
      content = parsed;
    } catch {
      showToast('模板内容必须是合法 JSON', 'error');
      return;
    }
    withBusyButton(saveBtn, async () => {
      try {
        const isPatch =
          Boolean(hState.editingTemplateId) && hState.editingTemplateKey === template_key;
        if (isPatch) {
          await apiFetch(`/api/v1/commander/templates/${encodeURIComponent(hState.editingTemplateId)}`, {
            method: 'PATCH',
            body: JSON.stringify({ category, template_key, title, description, content }),
          });
          showToast(`模板「${title}」已更新`, 'success');
        } else {
          await apiFetch('/api/v1/commander/templates', {
            method: 'POST',
            body: JSON.stringify({ category, template_key, title, description, content }),
          });
          showToast(`模板「${title}」已保存`, 'success');
        }
        resetTemplateForm();
        await loadCommanderTab({ refreshDossier: false });
      } catch (err) {
        showToast(`保存模板失败：${err.message}`, 'error');
      }
    });
  });

  byId('cmd-tpl-cancel-btn')?.addEventListener('click', () => {
    resetTemplateForm();
    showToast('已退出模板编辑', 'info');
  });

  setComposerMode('call');
  startCommandCenterSse();
  // Keep the observability strip fresh even when no SSE event is emitted. This
  // only reloads command-center state and leaves the slower legacy workbench
  // queries untouched.
  hState.commandCenterRefreshTimer = window.setInterval(() => {
    refreshCommandCenterFromEvent();
  }, 15000);
  function askAbout(slug) {
    if (!isContributorOrAbove() || !slug) return false;
    if (!council.openOperator(slug)) {
      showToast('正在同步会话，请稍后再试。', 'info');
      return false;
    }
    setStageTab('council');
    return true;
  }
  return { loadCommanderTab, askAbout };
}
