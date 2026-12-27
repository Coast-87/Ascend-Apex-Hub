import { channelText } from '../judge-onboarding.js?v=1';

/* H11/H12: Compute budget ledger (unit-separated) and Settings probe governance / migration panel */

import { apiFetch, clear, el, showToast, state, tagEl } from './api.js?v=13';

/**
 * Render server-computed budget ledger on Compute & Runs page without merging different units.
 */
export function renderComputeBudgetLedger(container, overviewData, { errorMessage } = {}) {
  if (!container) return;
  clear(container);

  if (errorMessage || !overviewData?.budget?.attempts || !overviewData.budget.judge_submissions) {
    const err = el('div', 'soft-box');
    err.appendChild(el('b', '', '探针预算账本加载失败'));
    err.appendChild(el('span', 'lbl', errorMessage || '暂时无法获取有效额度，请刷新重试。'));
    container.appendChild(err);
    return;
  }

  const att = overviewData.budget?.attempts || {};
  const jdg = overviewData.budget?.judge_submissions || {};

  const grid = el('div', 'two-col');

  // Unit 1: Probe attempts (UTC day)
  const u1 = el('div', 'soft-box');
  const h1 = el('div', 'row-between');
  h1.appendChild(el('b', '', `协议尝试额度（单位：attempts · ${att.period || 'UTC'}）`));
  h1.appendChild(
    tagEl(
      att.approved_limit === null || att.approved_limit === undefined
        ? '未设空间硬顶'
        : `批准 ${att.approved_limit}`,
      'c-blue',
    ),
  );
  u1.appendChild(h1);
  u1.appendChild(
    el(
      'span',
      'lbl mono',
      `预留 ${att.reserved ?? 0} · 领取 ${att.claimed ?? 0} · 消耗 ${att.consumed ?? 0} · 待对账 ${att.pending_reconciliation ?? 0}`,
    ),
  );
  u1.appendChild(
    el(
      'span',
      'lbl mono',
      `释放 ${att.released ?? 0} · 可用 ${att.available ?? '未设顶'} · 复用 ${att.reused_count ?? 0} · 失败 ${att.failed_count ?? 0}`,
    ),
  );
  grid.appendChild(u1);

  // Unit 2: Judge submissions (separate unit!)
  const u2 = el('div', 'soft-box');
  const h2 = el('div', 'row-between');
  h2.appendChild(el('b', '', '外部提交通道（单位：judge_submissions，独立核算）'));
  h2.appendChild(tagEl(channelText(jdg.channels), 'c-muted'));
  u2.appendChild(h2);
  u2.appendChild(
    el(
      'span',
      'lbl mono',
      `额度由派发时核定 · 待对账提测单：${jdg.pending_reconciliation ?? '—'} · 已登记通道：${jdg.submitters?.length ?? '—'}`,
    ),
  );
  for (const s of jdg.submitters || []) {
    u2.appendChild(
      el(
        'span',
        'lbl mono',
        `• [${s.kind}] ${s.name} · ${s.status} · 已用 ${s.daily_used}/${s.daily_limit} · ${s.effective_external_available === 0 ? '未启用' : '派发时核定额度'}`,
      ),
    );
  }
  grid.appendChild(u2);

  container.appendChild(grid);
}

/**
 * Render Settings -> Probe Governance & H12 Migration pane.
 */
export function renderGovernancePane(
  container,
  { statusData, detailData, statusError, detailError, onReload } = {},
) {
  if (!container) return;
  clear(container);

  if (statusError || !statusData) {
    const err = el('div', 'soft-box');
    err.appendChild(el('b', '', '探针治理状态加载失败'));
    err.appendChild(el('span', 'lbl', statusError || '无权限或服务暂不可用。'));
    container.appendChild(err);
    return;
  }

  // 1. Protocol mode, Skill packages, Material policy (safe read view)
  const topGrid = el('div', 'two-col');

  const modeCard = el('div', 'soft-box');
  const mh = el('div', 'row-between');
  mh.appendChild(el('b', '', '协议模式与灰度状态'));
  const curMode = statusData.protocol_mode?.space_mode || '—';
  const isolated = statusData.protocol_mode?.preserves_h10_isolation;
  mh.appendChild(
    tagEl(
      curMode,
      curMode === 'enforce' ? 'c-green' : curMode === 'observe' ? 'c-purple' : 'c-blue',
    ),
  );
  modeCard.appendChild(mh);
  modeCard.appendChild(
    el(
      'span',
      'lbl mono',
      `H10 隔离保持：${isolated === undefined ? '—' : isolated ? '是' : '否'} · V2 外部执行预算：${statusData.protocol_mode?.external_budget ?? '—'}`,
    ),
  );
  const opModes = statusData.protocol_mode?.op_modes || {};
  const opModeEntries = Object.entries(opModes);
  if (opModeEntries.length) {
    modeCard.appendChild(
      el('span', 'lbl mono', `单题覆盖：${opModeEntries.map(([k, v]) => `${k}=${v}`).join(' · ')}`),
    );
  }
  topGrid.appendChild(modeCard);

  const pkgCard = el('div', 'soft-box');
  pkgCard.appendChild(el('b', '', 'Skill 包版本与材料策略'));
  const pkgs = statusData.skill_packages || {};
  pkgCard.appendChild(
    el(
      'span',
      'lbl mono',
      `probe ${pkgs.probe?.version || '—'} · thin ${pkgs.thin?.version || '—'} · kit ${pkgs.contest_kit?.version || '—'}`,
    ),
  );
  const mp = statusData.material_policy || {};
  pkgCard.appendChild(
    el(
      'span',
      'lbl mono',
      `材料策略：${mp.configured ? `已配置(${mp.caller_role || '—'})` : '未配置'} · ${channelText(mp.judge_channels)}`,
    ),
  );
  topGrid.appendChild(pkgCard);
  container.appendChild(topGrid);

  // 1b. Per-op Dual-Track Probe Isolation & AB Gate Status (C01-C02)
  const isoList = Array.isArray(statusData.probe_isolation) ? statusData.probe_isolation : [];
  if (isoList.length) {
    const isoCard = el('div', 'soft-box');
    const ih = el('div', 'row-between');
    ih.appendChild(el('b', '', '双轨探针隔离与 AB 门控状态（PR #46 + C01–C03）'));
    ih.appendChild(tagEl('主号诊断和模型外发关闭', 'c-muted'));
    isoCard.appendChild(ih);
    for (const item of isoList.slice(0, 12)) {
      isoCard.appendChild(
        el(
          'span',
          'lbl mono',
          `${item.op_slug} · 模式=${item.mode} · probe_shell_rev=${item.probe_shell_rev ?? '未初始化'} · 新增上限=${item.max_probe_added_lines}行`,
        ),
      );
    }
    container.appendChild(isoCard);
  }

  // Non-maintainer: explicitly show authorization boundary
  if (!state.isCaptain || !statusData.permissions?.can_run_migration) {
    const info = el('div', 'soft-box');
    info.appendChild(el('b', '', '维护者治理与迁移操作受限'));
    info.appendChild(
      el(
        'span',
        'lbl',
        '当前身份仅限查看基础协议与包版本；协议切换、材料细则与历史迁移预演由服务端拒绝非维护者读写。',
      ),
    );
    container.appendChild(info);
    return;
  }

  // 2. Maintainer rollout mode switcher (auditable)
  const modeForm = el('form', 'settings-grid inline-card');
  const fMode = el('label', 'field');
  fMode.appendChild(el('span', '', '目标协议模式'));
  const modeSel = el('select', 'inp');
  for (const [val, txt] of [
    ['legacy', 'legacy（旧协议兼容）'],
    ['observe', 'observe（影子对比·零额外执行）'],
    ['enforce', 'enforce（新建任务走新协议）'],
  ]) {
    const opt = el('option', '', txt);
    opt.value = val;
    if (val === curMode) opt.selected = true;
    modeSel.appendChild(opt);
  }
  fMode.appendChild(modeSel);

  const fOp = el('label', 'field');
  fOp.appendChild(el('span', '', '生效范围（留空为全空间）'));
  const opSel = el('select', 'inp mono');
  const allOpt = el('option', '', '全空间默认');
  allOpt.value = '';
  opSel.appendChild(allOpt);
  for (const op of state.ops) {
    const opt = el('option', '', op.op_slug);
    opt.value = op.op_slug;
    opSel.appendChild(opt);
  }
  opSel.addEventListener('change', () => {
    modeSel.value = opModes[opSel.value] || curMode;
  });
  fOp.appendChild(opSel);

  const fReason = el('label', 'field full-span');
  fReason.appendChild(el('span', '', '审计理由（必填）'));
  const reasonInp = el('input', 'inp');
  reasonInp.type = 'text';
  reasonInp.maxLength = 400;
  reasonInp.required = true;
  reasonInp.placeholder = '记录灰度范围、策略版本与回退点';
  fReason.appendChild(reasonInp);

  const fEnd = el('div', 'full-span form-end');
  const saveBtn = el('button', 'btn-primary', '保存并记录审计');
  saveBtn.type = 'submit';
  fEnd.appendChild(saveBtn);

  modeForm.appendChild(fMode);
  modeForm.appendChild(fOp);
  modeForm.appendChild(fReason);
  modeForm.appendChild(fEnd);
  modeForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    saveBtn.disabled = true;
    try {
      await apiFetch('/api/v1/probe-governance/mode', {
        method: 'PUT',
        body: JSON.stringify({
          mode: modeSel.value,
          op_slug: opSel.value || null,
          reason: reasonInp.value.trim(),
          policy_version: 'h12-v1',
          rollback_point: opSel.value ? opModes[opSel.value] || curMode : curMode,
        }),
      });
      showToast(`协议模式已更新为 ${modeSel.value}`);
      if (onReload) await onReload();
    } catch (err) {
      showToast(err.message);
      saveBtn.disabled = false;
    }
  });
  container.appendChild(modeForm);

  // 3. Migration Inventory, Dry-run Preview & Shadow Diff (Maintainer detail)
  if (detailError) {
    const err = el('div', 'soft-box');
    err.appendChild(el('b', '', '治理明细加载失败'));
    err.appendChild(el('span', 'lbl', detailError));
    container.appendChild(err);
    return;
  }

  const inv = detailData?.migration_inventory || null;
  const migCard = el('div', 'soft-box');
  const migTop = el('div', 'row-between');
  migTop.appendChild(el('b', '', '历史迁移预演与差异（H12）'));
  const migBtns = el('div', 'toolbar-group');
  const dryBtn = el('button', 'btn-soft', '执行预演 (dry_run)');
  dryBtn.type = 'button';
  const verBtn = el('button', 'btn-soft', '核对映射 (M4)');
  verBtn.type = 'button';
  migBtns.appendChild(dryBtn);
  migBtns.appendChild(verBtn);
  migTop.appendChild(migBtns);
  migCard.appendChild(migTop);

  if (inv?.totals) {
    const t = inv.totals;
    migCard.appendChild(
      el(
        'span',
        'lbl mono',
        `探针记录 ${t.probe_records}（在途 ${t.in_flight_records}）· 事实 ${t.probe_facts}（作废 ${t.deprecated_facts} · 孤立 ${t.orphan_facts}）· 已映射 ${t.mapped_legacy_items}`,
      ),
    );
  }
  const migOutput = el('pre', 'code-snippet');
  migOutput.hidden = true;
  migCard.appendChild(migOutput);

  dryBtn.addEventListener('click', async () => {
    dryBtn.disabled = true;
    try {
      const res = await apiFetch('/api/v1/probe-governance/migration/run', {
        method: 'POST',
        body: JSON.stringify({ dry_run: true, batch_size: 50 }),
      });
      migOutput.hidden = false;
      migOutput.textContent = JSON.stringify(res, null, 2);
      showToast(`预演完成：待导入 ${res.would_import} · 跳过重复 ${res.duplicates_skipped} · 隔离 ${res.quarantined_count}`);
    } catch (err) {
      showToast(err.message);
    } finally {
      dryBtn.disabled = false;
    }
  });
  verBtn.addEventListener('click', async () => {
    verBtn.disabled = true;
    try {
      const res = await apiFetch('/api/v1/probe-governance/migration/verify');
      migOutput.hidden = false;
      migOutput.textContent = JSON.stringify(res, null, 2);
      showToast(res.passed ? '迁移一致性核对通过' : '迁移核对发现待处理项');
    } catch (err) {
      showToast(err.message);
    } finally {
      verBtn.disabled = false;
    }
  });
  container.appendChild(migCard);

  // 4. Recent Observe Diffs & Audit Trail
  const diffs = Array.isArray(detailData?.observe_diffs) ? detailData.observe_diffs : [];
  if (diffs.length) {
    const dCard = el('div', 'soft-box');
    dCard.appendChild(el('b', '', `最近影子对比差异 (${diffs.length})`));
    for (const d of diffs.slice(0, 6)) {
      dCard.appendChild(
        el(
          'span',
          'lbl mono',
          `${d.op_slug} · ${d.target_signature} · legacy=${d.legacy_decision} vs v2=${d.v2_decision}`,
        ),
      );
    }
    container.appendChild(dCard);
  }

  const history = Array.isArray(detailData?.protocol_mode?.history)
    ? detailData.protocol_mode.history
    : [];
  if (history.length) {
    const hCard = el('div', 'soft-box');
    hCard.appendChild(el('b', '', '协议模式变更审计'));
    for (const h of history.slice(0, 6)) {
      hCard.appendChild(
        el(
          'span',
          'lbl mono',
          `${h.at || ''} · ${h.op_slug || '全空间'} → ${h.mode} · ${h.reason || ''}`,
        ),
      );
    }
    container.appendChild(hCard);
  }

  // 5. Maintainer-only Redacted C03 Gate Audit Trail
  const audits = Array.isArray(detailData?.gate_audits) ? detailData.gate_audits : [];
  const aCard = el('div', 'soft-box');
  aCard.appendChild(el('b', '', `AB 门控不可变审计台账（C03，共 ${audits.length} 条）`));
  if (!audits.length) {
    aCard.appendChild(el('span', 'lbl', '暂无门控预检或 L5 派发审计记录。'));
  } else {
    for (const a of audits.slice(0, 10)) {
      const rules = Array.isArray(a.rules_triggered) && a.rules_triggered.length
        ? ` · 触发=${a.rules_triggered.join(',')}`
        : '';
      aCard.appendChild(
        el(
          'span',
          'lbl mono',
          `${a.at || ''} · ${a.op_slug || '—'} · ${a.problem_type || '—'}/${a.account_purpose || a.stage || '—'} · 类=${a.material_class || '—'} → ${a.gate_decision || '—'}${rules}`,
        ),
      );
    }
  }
  container.appendChild(aCard);
}
