/* Compute, judge channels and experiment history. */
import {
  apiFetch,
  apiGetOptional,
  askConfirm,
  byId,
  clear,
  decisionMeta,
  el,
  fmtNum,
  fmtRelativeAge,
  showToast,
  state,
  svgEl,
  tagEl,
} from './api.js?v=13';
import { openDiffModal, openOnboardModal } from './modals.js?v=14';
import { renderComputeBudgetLedger } from './probe-policy.js?v=13';

let savedOnJumpAi = () => {};
let computeRequest = 0;
let runsLimit = 40;
const poolTabs = () => Array.from(document.querySelectorAll('[data-pool-tab]'));

function showTab(key) {
  for (const tab of poolTabs()) {
    const selected = tab.dataset.poolTab === key;
    tab.setAttribute('aria-selected', String(selected));
    tab.tabIndex = selected ? 0 : -1;
    byId(tab.getAttribute('aria-controls')).hidden = !selected;
  }
  byId('view-compute').scrollTop = 0;
}

function icon(symbol) {
  const svg = svgEl('svg', { class: 'ic', 'aria-hidden': true });
  svg.append(svgEl('use', { href: `/manage/assets/apex-symbols.svg?v=2#${symbol}` }));
  return svg;
}

function action(text, onClick, cls = 'btn-link') {
  const btn = el('button', cls, text);
  btn.type = 'button';
  btn.addEventListener('click', onClick);
  return btn;
}

function meter(value, total, label) {
  const bar = el('progress', 'pool-meter');
  bar.setAttribute('aria-label', label);
  bar.max = total;
  bar.value = Math.max(0, Math.min(total, value));
  return bar;
}

function duration(seconds) {
  if (!Number.isFinite(seconds)) return '—';
  if (seconds < 60) return `${seconds} 秒`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟`;
  return `${Math.floor(seconds / 3600)} 小时 ${Math.floor((seconds % 3600) / 60)} 分钟`;
}

function summaryItem(symbol, color, name, value, limit) {
  const item = el('div', 'pool-kpi');
  const badge = el('span', `pool-emblem c-${color}`);
  const reading = el('strong', '', value ?? '—');
  if (limit != null) {
    const ring = svgEl('svg', { viewBox: '0 0 48 48', 'aria-hidden': true, class: 'pool-ring' });
    const coords = { cx: 24, cy: 24, r: 22, pathLength: 100 };
    ring.append(svgEl('circle', coords));
    if (limit > 0 && value > 0) {
      ring.append(svgEl('circle', {
        ...coords, 'stroke-dasharray': `${Math.min(100, (100 * value) / limit)} 100`,
      }));
    }
    badge.append(ring);
    reading.append(el('small', '', ` / ${limit}`));
  }
  badge.append(icon(symbol));
  const desc = el('div');
  desc.append(el('span', '', name), reading);
  item.append(badge, desc);
  return item;
}

function quota(channels, kind) {
  const list = channels.filter((s) => s.kind === kind);
  return {
    list,
    online: list.filter((s) => ['online', 'cooldown'].includes(s.status)).length,
    used: list.reduce((sum, s) => sum + s.daily_used, 0),
    limit: list.reduce((sum, s) => sum + s.daily_limit, 0),
  };
}

function renderSummary(data, main) {
  const nodes = data?.items;
  const online = nodes?.filter((n) => ['online', 'busy'].includes(n.status)).length;
  const busy = nodes?.filter((n) => n.status === 'busy').length;
  const waiting = data?.queue_depth ?? data?.queued_jobs?.length;
  const limit = main?.limit || null;
  const remaining = limit ? Math.max(0, limit - main.used) : null;
  byId('compute-summary').replaceChildren(
    summaryItem('cpu', 'blue', '在线节点', online, nodes?.length),
    summaryItem('activity', 'green', '正在评测', busy),
    summaryItem('clock-3', 'orange', '排队评测', waiting),
    summaryItem('target', 'purple', '主号今日剩余', remaining, limit),
  );
}

function nodeStatus(node) {
  if (node.status === 'offline') return [node.paused ? '离线 · 暂停' : '离线', 'c-muted'];
  if (node.paused) return [node.status === 'busy' ? '评测 · 暂停' : '暂停接单', 'c-orange'];
  if (node.status === 'busy') return ['评测中', 'c-blue'];
  if (node.external_busy) return ['外部占用', 'c-orange'];
  if (node.health?.auto_blocked) return ['停止调度', 'c-red'];
  return ['空闲', 'c-green'];
}

function nodeControls(node, name) {
  const mine = state.me?.user?.user_id && node.owner_user_id === state.me.user.user_id;
  if (!state.isCaptain && !(mine && state.activeWorkspace?.role === 'contributor')) return null;
  const controls = el('div', 'pool-actions');
  const id = encodeURIComponent(node.id);
  const update = (text, send, message) => {
    const button = action(text, async () => {
      button.disabled = true;
      try {
        await send();
        showToast(message);
        await loadComputeView();
      } catch (err) {
        showToast(err.message);
        button.disabled = false;
      }
    }, 'btn-soft');
    controls.append(button);
    return button;
  };
  const patch = (fields) => apiFetch(`/api/v1/compute/nodes/${id}`, {
    method: 'PATCH', body: JSON.stringify(fields),
  });
  update(node.paused ? '恢复接单' : '暂停接单', () => patch({ paused: !node.paused }),
    `${name} 已${node.paused ? '恢复' : '暂停'}接单`);
  const personal = node.visibility === 'personal_only';
  update(personal ? '共享给战队' : '设为仅自己', () => patch({ visibility: personal ? 'team_shared' : 'personal_only' }),
    personal ? '已设为战队共享' : '已设为仅自己使用');

  const ssh = String(node.mode || '').toLowerCase() === 'ssh';
  const pending = node.health?.cleanup_pending || node.cleanup_requested;
  const clean = update(ssh ? 'SSH 不支持清理' : pending ? '清理中' : '清理临时文件',
    () => apiFetch(`/api/v1/compute/nodes/${id}/cleanup`, { method: 'POST' }), `已通知 ${name} 清理临时文件`);
  clean.disabled = Boolean(ssh || pending || node.status === 'offline');
  if (node.status !== 'busy') {
    controls.append(action('移除', () => {
      askConfirm('移除 NPU 节点', `确认从算力池移除节点「${name}」？`, async () => {
        await apiFetch(`/api/v1/compute/nodes/${id}`, { method: 'DELETE' });
        showToast(`已移除节点 ${name}`);
        await loadComputeView();
      });
    }, 'btn-link c-red'));
  } else if (state.isCaptain) {
    controls.append(action('强制释放', () => {
      askConfirm('强制释放节点', `释放「${name}」的占用并将当前任务重新排队？`, async () => {
        await apiFetch(`/api/v1/compute/nodes/${id}/release`, { method: 'POST' });
        showToast('已强制释放节点占用');
        await loadComputeView();
      });
    }, 'btn-link c-red'));
  }
  return controls;
}

function renderNode(node, expanded) {
  const name = node.name || `dev-${node.device_id}`;
  const health = node.health || {};
  const online = node.status !== 'offline';
  const util = online ? node.ai_core_util ?? health.aicore_pct : null;
  const [status, tone] = nodeStatus(node);
  const row = el('details', 'pool-node');
  row.dataset.node = node.id;
  row.open = expanded;
  const summary = el('summary');
  const identity = el('span', 'pool-identity');
  const chip = el('span', `pool-chip ${tone}`);
  chip.append(icon('cpu'));
  const info = el('span');
  const visibility = node.visibility === 'personal_only' ? '仅自己' : '战队共享';
  info.append(el('b', '', name), el('small', '', `卡 ${node.device_id ?? '—'} · ${visibility}`));
  identity.append(chip, info);

  const load = el('span', 'pool-load');
  const pct = Number.isFinite(util) ? Math.round(util) + '%' : '—';
  load.append(el('span', '', 'AI Core'), el('b', '', pct));
  if (Number.isFinite(util)) load.append(meter(util, 100, 'AI Core 利用率'));

  const grade = {
    healthy: ['健康', 'c-green'],
    warn: ['预警', 'c-orange'],
    critical: ['异常', 'c-red'],
  }[health.level];
  const healthLabel = el('span', 'pool-health');
  if (online && grade) {
    healthLabel.append(el('b', grade[1], grade[0]));
    if (Number.isFinite(health.temp_c)) healthLabel.append(el('small', '', `${Math.round(health.temp_c)} °C`));
  } else {
    healthLabel.append(el('span', '', online ? '未上报' : '—'));
  }
  summary.append(identity, tagEl(status, tone), load, healthLabel, icon('chevron-down'));
  const detail = el('div', 'pool-node-detail');
  const stats = el('div', 'pool-telemetry');
  const field = (title, value) => {
    const part = el('span', '', title);
    part.append(el('b', '', value));
    stats.append(part);
  };
  field('模式', node.mode === 'ssh' ? 'SSH' : node.mode === 'local' ? '本地' : node.mode || '—');
  field('最近心跳', fmtRelativeAge(node.last_heartbeat));
  for (const [label, key] of [['显存', 'hbm_pct'], ['内存', 'ram_pct'], ['磁盘', 'disk_pct']]) {
    field(label, online && Number.isFinite(health[key]) ? `${Math.round(health[key])}%` : '—');
  }
  detail.append(stats);
  if (node.current_job_summary) {
    const elapsed = Number.isFinite(node.running_seconds) ? ` · 已运行 ${duration(node.running_seconds)}` : '';
    detail.append(el('div', '', node.current_job_summary + elapsed));
  }
  if (node.external_busy && node.external_busy_summary) detail.append(el('div', 'c-orange', node.external_busy_summary));
  if (online && health.reasons?.length) detail.append(el('div', 'c-orange', health.reasons.join(' · ')));
  const controls = nodeControls(node, name);
  if (controls) detail.append(controls);
  row.append(summary, detail);
  return row;
}

function emptyState(symbol, heading, description) {
  const empty = el('div', 'pool-empty');
  const mark = el('span');
  mark.append(icon(symbol));
  empty.append(mark, el('b', '', heading));
  if (description) empty.append(el('small', '', description));
  return empty;
}

function renderNpuRack(data) {
  const rack = byId('compute-npu-rack');
  const expanded = new Set(Array.from(rack.querySelectorAll('details[open]'), (row) => row.dataset.node));
  const nodes = data?.items || [];
  byId('pool-node-count').textContent = data ? `${nodes.length} 个节点` : '';
  clear(rack);
  if (!data) {
    rack.append(emptyState('info', '无法读取算力节点', '请刷新后重试'));
  } else if (!nodes.length) {
    rack.append(emptyState('server', '尚未挂载算力节点', '通过「挂载 NPU」将第一台 910B 接入战队。'));
  } else {
    for (const node of nodes) rack.append(renderNode(node, expanded.has(node.id)));
  }
}

function renderQueue(data) {
  const queue = data?.queued_jobs || [];
  const box = byId('compute-queue-strip');
  clear(box);
  const total = data?.queue_depth ?? queue.length;
  byId('pool-wait-count').textContent = !data ? '' : total > queue.length
    ? `${total} 项 · 显示前 ${queue.length} 项` : `${total} 项`;
  const longest = Math.max(...queue.map((job) => job.wait_seconds).filter(Number.isFinite));
  byId('pool-wait-time').textContent = Number.isFinite(longest) ? `最长等待 ${duration(longest)}` : '';
  if (!data) {
    box.append(emptyState('info', '无法读取评测队列', '请刷新后重试'));
  } else if (!queue.length) {
    box.append(emptyState('circle-check', '当前没有排队任务'));
  }
  for (const [index, job] of queue.entries()) {
    const id = job.job_id || job.id;
    const row = el('div', 'pool-job');
    row.append(el('span', 'pool-position', String(index + 1).padStart(2, '0')));
    const title = el('div');
    const kind = job.job_kind === 'ab_verify' ? 'A/B 复验' : '算力评测';
    title.append(el('b', '', job.op_slug || kind), el('small', '', `#${String(id || '').slice(0, 8)} · ${job.level || kind}`));
    row.append(title, el('span', 'pool-owner', job.author_name || '—'),
      el('span', 'pool-wait', `已等待 ${duration(job.wait_seconds)}`));
    if (id && job.can_cancel && state.activeWorkspace?.role !== 'reader') {
      const cancel = action('取消排队', async () => {
        cancel.disabled = true;
        try {
          const result = await apiFetch(`/api/v1/compute/jobs/${encodeURIComponent(id)}/cancel`, { method: 'POST' });
          showToast(result.canceled ? '已取消排队任务' : '任务已结束，无需取消');
          await loadComputeView();
        } catch (err) {
          showToast(err.message);
          cancel.disabled = false;
        }
      });
      row.append(cancel);
    }
    box.append(row);
  }
}

function renderJudgeBox(judge, channels, policy) {
  const box = byId('compute-judge-box');
  clear(box);
  if (!judge) box.append(el('p', '', '提测端状态加载失败，请刷新重试'));
  else if (!judge.submitters?.length) box.append(el('p', '', '尚未登记提测端'));
  for (const [kind, label] of [['main', '主号提测'], ['probe', '探针通道']]) {
    const { list, online, used, limit } = channels[kind];
    if (!list.length) continue;
    const unit = el('div', `pool-quota pool-${kind}`);
    const top = el('div');
    top.append(el('b', '', label), el('span', '', `${online}/${list.length} 在线`));
    const count = el('span', 'pool-quota-count', `已用 ${used} / ${limit}`);
    top.append(count);
    unit.append(top);
    if (limit > 0) unit.append(meter(used, limit, `${label}配额使用率`));
    for (const channel of list.filter((s) => s.cookie_expiring_soon)) {
      unit.append(el('small', 'c-orange', `${channel.label} 的登录凭据即将或已经过期`));
    }
    box.append(unit);
  }
  if (policy?.external_enabled === false) {
    const hint = el('div', 'pool-policy');
    hint.append(icon('shield'), el('span', '', '外部提测已关闭'));
    box.append(hint);
  }
}

function renderAgents(overview) {
  const box = byId('pool-agents');
  const agents = overview?.connected_agents || [];
  clear(box);
  byId('pool-agent-count').textContent = overview ? agents.length : '';
  if (!agents.length) box.append(el('p', '', overview ? '暂无在线执行端' : '执行端状态加载失败'));
  for (const agent of agents) {
    const label = agent.label || agent.actor_name || agent.agent_id || '执行端';
    const row = el('div', 'pool-agent');
    row.append(icon(/coder/i.test(label) ? 'terminal' : 'bot'), el('b', '', label));
    if (agent.owner_name) row.append(el('span', '', agent.owner_name));
    box.append(row);
  }
}

function runActions(r) {
  const cell = el('td', 'pool-run-actions');
  cell.append(action('Diff', () => openDiffModal(r)));
  if (['gate_failed', 'eval_failed', 'probe_rejected', 'no_gain', 'needs_rebase'].includes(r.decision)) {
    cell.append(action('诊断', () => savedOnJumpAi(
      r.op_slug, `请诊断实验 #${String(r.id).slice(0, 8)}（${r.decision}）的失败原因并给出改进工单。`,
    )));
  }
  if (state.isCaptain && r.decision === 'promoted') {
    cell.append(action('回滚', () => {
      askConfirm('回滚实验版本', `确认回滚 ${r.op_slug} 的晋升版本吗？`, async () => {
        await apiFetch(`/api/v1/compute/runs/${encodeURIComponent(r.id)}/rollback`, { method: 'POST' });
        showToast('已触发回滚');
        await loadComputeView();
      });
    }, 'btn-link c-red'));
  }
  return cell;
}

function renderRunsTable(runs, error) {
  const body = byId('runs-tbody');
  clear(body);
  byId('pool-run-count').textContent = error ? '' : `${runs.length} 条`;
  const more = byId('pool-more-runs');
  more.hidden = runs.length < runsLimit || runsLimit >= 200;
  more.disabled = false;
  if (!runs.length) {
    const row = el('tr');
    const cell = el('td');
    cell.colSpan = 7;
    cell.append(emptyState(error ? 'info' : 'activity', error || '暂无实验流水'));
    row.append(cell);
    body.append(row);
  }
  const labels = {
    queued_eval: '排队评测', canceled: '已取消', probe_only_completed: '探针完成',
    eval_failed: '评测失败', probe_rejected: '探针驳回', rolled_back: '已回滚',
  };
  for (const run of runs) {
    const row = el('tr', 'pool-run');
    const stamp = el('td', 'pool-run-id', `#${String(run.id || '').slice(0, 8)}`);
    if (run.created_at) {
      const date = el('small', '', fmtRelativeAge(run.created_at));
      date.title = new Date(run.created_at).toLocaleString('zh-CN');
      stamp.append(date);
    }
    const decision = decisionMeta(run.decision);
    const result = el('td', 'pool-result');
    result.append(tagEl(labels[run.decision] || decision.label, decision.cls));
    const strategy = [run.bucket_key, run.strategy_tag].filter(Boolean).join(' / ');
    row.append(stamp, el('td', 'pool-run-op', run.op_slug || '—'), el('td', 'pool-strategy', strategy || '—'),
      el('td', 'pool-author', run.author_name || run.actor_name || run.agent_id || '—'),
      el('td', 'pool-score', fmtNum(run.main_score ?? run.probe_median_score, 1)), result, runActions(run));
    body.append(row);
  }
}

function syncOpFilter(select) {
  const previous = select.value;
  select.replaceChildren(new Option('全部算子', ''));
  for (const op of state.ops) select.add(new Option(op.op_slug, op.op_slug));
  select.value = previous;
  if (select.selectedIndex < 0) select.selectedIndex = 0;
}

export async function loadComputeView({ onJumpAi, computeTab } = {}) {
  const epoch = state.workspaceEpoch;
  const request = ++computeRequest;
  if (typeof onJumpAi === 'function') savedOnJumpAi = onJumpAi;
  if (computeTab && poolTabs().some((tab) => tab.dataset.poolTab === computeTab)) showTab(computeTab);

  const op = byId('run-filter-op');
  const budgetOp = byId('pool-budget-op');
  syncOpFilter(op);
  syncOpFilter(budgetOp);
  const qs = new URLSearchParams({ limit: String(runsLimit) });
  const decision = byId('run-filter-decision').value;
  if (op.value) qs.set('op_slug', op.value);
  if (decision) qs.set('decision', decision);
  const ovQs = budgetOp.value ? `?op_slug=${encodeURIComponent(budgetOp.value)}` : '';

  let runsError = null;
  const [nodes, judge, runsRes, probeOv, overview] = await Promise.all([
    apiGetOptional('/api/v1/compute/nodes'),
    apiGetOptional('/api/v1/judge/status'),
    apiFetch(`/api/v1/compute/runs?${qs}`).catch((err) => {
      runsError = err.data?.code === 'MATERIAL_POLICY_REQUIRED'
        ? '查看实验流水需要材料授权，请联系队长核对空间策略。'
        : `实验流水加载失败：${err.message}`;
      return null;
    }),
    apiGetOptional(`/api/v1/command-center/probe-overview${ovQs}`),
    apiGetOptional('/api/v1/workflow/overview'),
  ]);
  if (epoch !== state.workspaceEpoch || request !== computeRequest) return;
  // Never reuse the previous filter's runs or private diffs after an access error.
  state.computeCache = { nodes, judge, runs: runsRes?.items || [], runsError };
  const submitters = judge?.submitters || [];
  const channels = { main: quota(submitters, 'main'), probe: quota(submitters, 'probe') };
  renderSummary(nodes, channels.main);
  renderNpuRack(nodes);
  renderQueue(nodes);
  renderJudgeBox(judge, channels, probeOv?.budget?.judge_submissions);
  renderAgents(overview);
  renderComputeBudgetLedger(byId('compute-budget-ledger'), probeOv, {
    errorMessage: probeOv === null ? '暂时无法读取预算，请刷新重试。' : null,
  });
  renderRunsTable(state.computeCache.runs, runsError);
}

export function initCompute({ onJumpAi }) {
  if (typeof onJumpAi === 'function') savedOnJumpAi = onJumpAi;
  const tabs = poolTabs();
  tabs.forEach((tab, index) => {
    tab.addEventListener('click', () => showTab(tab.dataset.poolTab));
    tab.addEventListener('keydown', (event) => {
      const next = {
        ArrowRight: (index + 1) % tabs.length, ArrowLeft: (index + tabs.length - 1) % tabs.length,
        Home: 0, End: tabs.length - 1,
      }[event.key];
      if (next === undefined) return;
      event.preventDefault();
      tabs[next].focus();
      showTab(tabs[next].dataset.poolTab);
    });
  });
  renderSummary(null, null);
  byId('btn-compute-mount-npu').addEventListener('click', () => openOnboardModal('npu'));
  byId('btn-compute-mount-sub').addEventListener('click', () => openOnboardModal('submitter'));
  byId('pool-mount-agent').addEventListener('click', () => openOnboardModal('mcp'));
  byId('pool-budget-op').addEventListener('change', () => loadComputeView());
  for (const id of ['run-filter-op', 'run-filter-decision']) {
    byId(id).addEventListener('change', () => {
      runsLimit = 40;
      loadComputeView();
    });
  }
  byId('pool-more-runs').addEventListener('click', (event) => {
    event.currentTarget.disabled = true;
    runsLimit = Math.min(runsLimit + 40, 200);
    loadComputeView();
  });
}
