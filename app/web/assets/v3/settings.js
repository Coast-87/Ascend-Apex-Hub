/* View 5: Settings & Team (Members/Invites + Board/Op Policy + LLM Providers/Profiles/Templates) */

import {
  apiFetch,
  apiGetOptional,
  askConfirm,
  byId,
  clear,
  copyText,
  el,
  fmtRole,
  showToast,
  state,
  tagEl,
} from './api.js?v=10';
import { openOnboardModal } from './modals.js?v=11';
import { renderGovernancePane } from './probe-policy.js?v=11';

let editingProviderId = null;
let editingProfileId = null;
let editingProfileRaw = null;
let editingTemplateId = null;

function syncPolicyOpSelect() {
  const sel = byId('policy-op-select');
  const prev = sel.value;
  clear(sel);
  for (const op of state.ops) {
    const opt = el('option', '', op.op_slug);
    opt.value = op.op_slug;
    sel.appendChild(opt);
  }
  if (prev && state.ops.some((o) => o.op_slug === prev)) sel.value = prev;
  fillPolicyForm();
}

function fillPolicyForm() {
  const slug = byId('policy-op-select').value;
  const op = state.ops.find((o) => o.op_slug === slug);
  byId('board-team-name').value = state.overview?.kpi?.board_team_name || '';
  byId('board-team-name').disabled = !state.isCaptain;
  byId('btn-save-board-team').hidden = !state.isCaptain;
  byId('policy-captain-actions').hidden = !state.isCaptain;

  if (!op) return;
  byId('policy-auto-promote').checked = Boolean(op.auto_promote_main);
  byId('policy-min-gain').value = op.min_gain ?? 0.8;
  byId('policy-daily-reserve').value = op.daily_reserve_count ?? 3;
  byId('policy-large-ratio').value = op.large_shape_threshold_ratio ?? 0.95;
  if (byId('policy-lease-minutes')) {
    byId('policy-lease-minutes').value = op.lease_minutes ?? 90;
  }
  [
    'policy-auto-promote',
    'policy-min-gain',
    'policy-daily-reserve',
    'policy-large-ratio',
    'policy-lease-minutes',
  ].forEach((id) => {
    if (byId(id)) byId(id).disabled = !state.isCaptain;
  });
  const locked = Boolean(op.rollback_locked);
  byId('policy-lock-badge').textContent = locked ? '回滚保护锁已激活' : '保护锁正常';
  byId('policy-lock-badge').className = `tag ${locked ? 'c-red' : 'c-green'}`;
  byId('btn-unlock-rollback').hidden = !locked;
}

async function loadMembersPane() {
  byId('members-captain-actions').hidden = !state.isCaptain;
  const [membersRes, invitesRes] = await Promise.all([
    apiGetOptional('/api/v1/team/members'),
    state.isCaptain ? apiGetOptional('/api/v1/invites') : Promise.resolve(null),
  ]);

  const tbody = byId('members-tbody');
  clear(tbody);
  const members = Array.isArray(membersRes?.items) ? membersRes.items : [];
  if (!members.length) {
    const tr = el('tr');
    const td = el('td', 'empty', '暂无成员数据');
    td.colSpan = 5;
    tr.appendChild(td);
    tbody.appendChild(tr);
  } else {
    for (const m of members) {
      const tr = el('tr');
      tr.appendChild(el('td', '', m.display_name || m.username));
      const tdRole = el('td');
      tdRole.appendChild(tagEl(fmtRole(m.role), m.role === 'maintainer' ? 'c-purple' : 'c-blue'));
      tr.appendChild(tdRole);
      const tdSt = el('td');
      const disabled = Boolean(m.disabled_at);
      tdSt.appendChild(tagEl(disabled ? '停用' : '正常', disabled ? 'c-muted' : 'c-green'));
      tr.appendChild(tdSt);
      tr.appendChild(el('td', 'mono', String(m.active_tokens ?? 0)));
      const tdAct = el('td');
      if (state.isCaptain && m.user_id && String(m.user_id) !== String(state.me?.user?.user_id)) {
        const acts = el('div', 'toolbar-group');
        const nextRole = m.role === 'maintainer' ? 'contributor' : 'maintainer';
        const b = el('button', 'btn-link', nextRole === 'maintainer' ? '设为队长' : '设为队员');
        b.type = 'button';
        b.addEventListener('click', async () => {
          try {
            await apiFetch(`/api/v1/accounts/${encodeURIComponent(m.user_id)}`, {
              method: 'PATCH',
              body: JSON.stringify({ role: nextRole }),
            });
            showToast('角色已更新');
            await loadMembersPane();
          } catch (err) {
            showToast(err.message);
          }
        });
        const delM = el('button', 'btn-link c-red', '移除');
        delM.type = 'button';
        delM.addEventListener('click', () => {
          askConfirm('移除成员', `确认移除成员 ${m.display_name || m.username} 吗？`, async () => {
            await apiFetch(`/api/v1/accounts/${encodeURIComponent(m.user_id)}`, { method: 'DELETE' });
            showToast('成员已移除');
            await loadMembersPane();
          });
        });
        acts.appendChild(b);
        acts.appendChild(delM);
        tdAct.appendChild(acts);
      }
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    }
  }

  const invites = Array.isArray(invitesRes?.items) ? invitesRes.items : [];
  byId('invites-section').hidden = !state.isCaptain || !invites.length;
  const itbody = byId('invites-tbody');
  clear(itbody);
  for (const inv of invites) {
    const tr = el('tr');
    tr.appendChild(el('td', '', fmtRole(inv.role)));
    tr.appendChild(el('td', 'mono', `${inv.used_count ?? 0} / ${inv.max_uses || 1}`));
    tr.appendChild(el('td', 'mono', inv.expires_at ? new Date(inv.expires_at).toLocaleDateString('zh-CN') : '—'));
    const tdAct = el('td');
    const del = el('button', 'btn-link c-red', '撤销');
    del.type = 'button';
    del.addEventListener('click', async () => {
      try {
        await apiFetch(`/api/v1/invites/${encodeURIComponent(inv.id)}`, { method: 'DELETE' });
        showToast('邀请链接已撤销');
        await loadMembersPane();
      } catch (err) {
        showToast(err.message);
      }
    });
    tdAct.appendChild(del);
    tr.appendChild(tdAct);
    itbody.appendChild(tr);
  }
}

async function loadLlmPane() {
  byId('provider-form').hidden = !state.isCaptain;
  byId('profile-cfg-form').hidden = !state.isCaptain;
  if (byId('template-cfg-form')) byId('template-cfg-form').hidden = !state.isCaptain;
  const [provsRes, profsRes, tplsRes] = await Promise.all([
    apiGetOptional('/api/v1/commander/providers'),
    apiGetOptional('/api/v1/commander/profiles'),
    apiGetOptional('/api/v1/commander/templates'),
  ]);
  const providers = Array.isArray(provsRes?.items) ? provsRes.items : [];
  const profiles = Array.isArray(profsRes?.items) ? profsRes.items : [];
  const used = profiles.reduce((acc, p) => acc + Number(p.daily_calls_used || 0), 0);
  const limit = profiles.reduce((acc, p) => acc + Number(p.daily_call_limit || 0), 0) || 40;
  byId('llm-quota-pill').textContent = `额度 ${used} / ${limit}`;

  const pList = byId('providers-list');
  const pSel = byId('prof-provider');
  clear(pList);
  clear(pSel);
  for (const p of providers) {
    const opt = el('option', '', p.name);
    opt.value = p.id;
    pSel.appendChild(opt);

    const card = el('div', 'soft-box row-between');
    const left = el('div');
    left.appendChild(el('b', '', p.name));
    left.appendChild(el('span', 'lbl mono', `${p.base_url} · ${p.default_model || '未指定默认模型'}`));
    card.appendChild(left);
    if (state.isCaptain) {
      const acts = el('div', 'toolbar-group');
      const bEd = el('button', 'btn-link', '编辑');
      bEd.type = 'button';
      bEd.addEventListener('click', () => {
        editingProviderId = p.id;
        byId('prov-name').value = p.name || '';
        byId('prov-url').value = p.base_url || '';
        byId('prov-model').value = p.default_model || '';
        byId('prov-key').value = '';
        byId('btn-prov-cancel').hidden = false;
      });
      const bDel = el('button', 'btn-link c-red', '删除');
      bDel.type = 'button';
      bDel.addEventListener('click', () => {
        askConfirm('删除模型接口', `确认删除 ${p.name} 吗？`, async () => {
          await apiFetch(`/api/v1/commander/providers/${encodeURIComponent(p.id)}`, { method: 'DELETE' });
          showToast('模型接口已删除');
          await loadLlmPane();
        });
      });
      acts.appendChild(bEd);
      acts.appendChild(bDel);
      card.appendChild(acts);
    }
    pList.appendChild(card);
  }

  const prList = byId('profiles-list');
  clear(prList);
  for (const pr of profiles) {
    const card = el('div', 'soft-box row-between');
    const left = el('div');
    left.appendChild(el('b', '', `${pr.name} (${pr.role_kind})`));
    left.appendChild(el('span', 'lbl mono', `${pr.model_name || '接口默认'} · ${pr.auto_mode}`));
    card.appendChild(left);
    if (state.isCaptain) {
      const acts = el('div', 'toolbar-group');
      const bEd = el('button', 'btn-link', '编辑');
      bEd.type = 'button';
      bEd.addEventListener('click', () => {
        editingProfileId = pr.id;
        editingProfileRaw = pr;
        byId('prof-name').value = pr.name || '';
        byId('prof-role').value = pr.role_kind || 'commander';
        if (pr.provider_id) byId('prof-provider').value = pr.provider_id;
        byId('prof-model').value = pr.model_name || '';
        byId('prof-automode').value = pr.auto_mode || 'tiered_auto';
        byId('prof-reasoning').value = pr.context_config?.reasoning_effort || '';
        byId('prof-prompt').value = pr.system_prompt || '';
        byId('btn-prof-cancel').hidden = false;
      });
      const bDel = el('button', 'btn-link c-red', '删除');
      bDel.type = 'button';
      bDel.addEventListener('click', () => {
        askConfirm('删除上下文策略', `确认删除 ${pr.name} 吗？`, async () => {
          await apiFetch(`/api/v1/commander/profiles/${encodeURIComponent(pr.id)}`, { method: 'DELETE' });
          if (editingProfileId === pr.id) {
            editingProfileId = null;
            editingProfileRaw = null;
            byId('profile-cfg-form')?.reset();
            if (byId('btn-prof-cancel')) byId('btn-prof-cancel').hidden = true;
          }
          showToast('上下文策略已删除');
          await loadLlmPane();
        });
      });
      acts.appendChild(bEd);
      acts.appendChild(bDel);
      card.appendChild(acts);
    }
    prList.appendChild(card);
  }

  const templates = Array.isArray(tplsRes?.items) ? tplsRes.items : [];
  const tList = byId('templates-list');
  clear(tList);
  for (const t of templates.slice(0, 24)) {
    const card = el('div', 'soft-box row-between');
    const left = el('div');
    left.appendChild(el('b', '', t.title || t.template_key));
    left.appendChild(el('span', 'lbl', t.description || t.category));
    card.appendChild(left);
    const right = el('div', 'toolbar-group');
    right.appendChild(tagEl(t.category || 'prompt', 'c-purple'));
    if (state.isCaptain) {
      const bEd = el('button', 'btn-link', '编辑');
      bEd.type = 'button';
      bEd.addEventListener('click', () => {
        editingTemplateId = t.id;
        byId('tpl-key').value = t.template_key || '';
        byId('tpl-category').value = t.category || 'prompt';
        byId('tpl-title').value = t.title || '';
        byId('tpl-desc').value = t.description || '';
        byId('tpl-content').value =
          typeof t.content === 'string' ? t.content : JSON.stringify(t.content || {}, null, 2);
        byId('btn-tpl-cancel').hidden = false;
      });
      const bDel = el('button', 'btn-link c-red', '删除');
      bDel.type = 'button';
      bDel.addEventListener('click', () => {
        askConfirm('删除模板', `确认删除模板 ${t.title || t.template_key} 吗？`, async () => {
          await apiFetch(`/api/v1/commander/templates/${encodeURIComponent(t.id)}`, { method: 'DELETE' });
          if (editingTemplateId === t.id) {
            editingTemplateId = null;
            byId('template-cfg-form')?.reset();
            if (byId('btn-tpl-cancel')) byId('btn-tpl-cancel').hidden = true;
          }
          showToast('模板已删除');
          await loadLlmPane();
        });
      });
      right.appendChild(bEd);
      right.appendChild(bDel);
    }
    card.appendChild(right);
    tList.appendChild(card);
  }
}

async function loadGovernancePane() {
  const epoch = state.workspaceEpoch;
  let statusData = null;
  let statusError = null;
  let detailData = null;
  let detailError = null;
  try {
    statusData = await apiFetch('/api/v1/probe-governance/status');
  } catch (err) {
    statusError = err.message;
  }
  if (epoch !== state.workspaceEpoch) return;
  if (statusData && state.isCaptain && statusData.permissions?.can_view_policy_detail) {
    try {
      detailData = await apiFetch('/api/v1/probe-governance/detail');
    } catch (err) {
      detailError = err.message;
    }
  }
  if (epoch !== state.workspaceEpoch) return;
  state.governanceCache = { status: statusData, detail: detailData };
  renderGovernancePane(byId('governance-body'), {
    statusData,
    detailData,
    statusError,
    detailError,
    onReload: () => loadGovernancePane(),
  });
}

export function switchSettingsTab(tab) {
  state.settingsTab = tab;
  document.querySelectorAll('#set-seg button').forEach((b) => b.classList.toggle('active', b.dataset.set === tab));
  ['members', 'policy', 'llm', 'governance'].forEach((k) => {
    const pane = byId(`set-pane-${k}`);
    if (pane) pane.hidden = k !== tab;
  });
}

export async function loadSettingsView(opts = {}) {
  if (opts.settingsTab) switchSettingsTab(opts.settingsTab);
  syncPolicyOpSelect();
  await Promise.all([loadMembersPane(), loadLlmPane(), loadGovernancePane()]);
}

export function initSettings({ onOverviewDirty }) {
  byId('btn-set-onboard').addEventListener('click', () => openOnboardModal('mcp'));

  document.querySelectorAll('#set-seg button').forEach((b) => {
    b.addEventListener('click', () => switchSettingsTab(b.dataset.set));
  });
  document.querySelectorAll('#llm-sub-seg button').forEach((b) => {
    b.addEventListener('click', () => {
      state.llmSubTab = b.dataset.llm;
      document.querySelectorAll('#llm-sub-seg button').forEach((x) => x.classList.toggle('active', x === b));
      ['providers', 'profiles', 'templates'].forEach((k) => {
        byId(`llm-pane-${k}`).hidden = k !== state.llmSubTab;
      });
    });
  });

  // Members & invites
  byId('btn-toggle-add-member').addEventListener('click', () => {
    byId('member-add-form').hidden = !byId('member-add-form').hidden;
  });
  byId('btn-cancel-add-member').addEventListener('click', () => {
    byId('member-add-form').hidden = true;
  });
  byId('member-add-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    try {
      await apiFetch('/api/v1/accounts', {
        method: 'POST',
        body: JSON.stringify({
          username: byId('add-member-username').value.trim(),
          display_name: byId('add-member-display').value.trim(),
          password: byId('add-member-password').value,
          role: byId('add-member-role').value,
        }),
      });
      byId('member-add-form').reset();
      byId('member-add-form').hidden = true;
      showToast('成员已添加');
      await loadMembersPane();
    } catch (err) {
      showToast(err.message);
    }
  });
  byId('btn-create-invite').addEventListener('click', async () => {
    try {
      const res = await apiFetch('/api/v1/invites', {
        method: 'POST',
        body: JSON.stringify({ role: 'contributor', max_uses: 10, expires_hours: 168 }),
      });
      const url = `${window.location.origin}/join/${res.code}`;
      byId('invite-result-url').textContent = url;
      byId('invite-result-box').hidden = false;
      await copyText(url, '邀请链接已生成并复制');
      await loadMembersPane();
    } catch (err) {
      showToast(err.message);
    }
  });
  byId('btn-copy-invite').addEventListener('click', () => {
    copyText(byId('invite-result-url').textContent, '已复制邀请链接');
  });

  // Policy & Board binding
  byId('policy-op-select').addEventListener('change', fillPolicyForm);
  byId('board-config-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    try {
      await apiFetch('/api/v1/workflow/board-config', {
        method: 'PUT',
        body: JSON.stringify({
          board_team_name: byId('board-team-name').value.trim(),
          sync_now: true,
        }),
      });
      showToast('队名已保存并同步榜单');
      await onOverviewDirty();
    } catch (err) {
      showToast(err.message);
    }
  });
  byId('policy-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const slug = byId('policy-op-select').value;
    const leaseRaw = byId('policy-lease-minutes')?.value;
    const leaseVal = leaseRaw ? Math.max(30, Math.min(180, Math.round(Number(leaseRaw)))) : null;
    try {
      const body = {
        auto_promote_main: byId('policy-auto-promote').checked,
        min_gain: Number(byId('policy-min-gain').value),
        daily_reserve_count: Number(byId('policy-daily-reserve').value),
        large_shape_threshold_ratio: Number(byId('policy-large-ratio').value),
      };
      if (leaseVal && Number.isFinite(leaseVal)) {
        body.bench_profile_patch = { lease_minutes: leaseVal };
      }
      await apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(slug)}/config`, {
        method: 'PATCH',
        body: JSON.stringify(body),
      });
      showToast('单题策略已保存');
      await onOverviewDirty();
    } catch (err) {
      showToast(err.message);
    }
  });
  byId('btn-unlock-rollback').addEventListener('click', async () => {
    const slug = byId('policy-op-select').value;
    try {
      await apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(slug)}/unlock-rollback`, { method: 'POST' });
      showToast('已解除回滚保护锁');
      await onOverviewDirty();
    } catch (err) {
      showToast(err.message);
    }
  });

  // LLM providers & profiles
  byId('btn-fetch-models').addEventListener('click', async () => {
    try {
      const res = await apiFetch('/api/v1/commander/providers/fetch-models', {
        method: 'POST',
        body: JSON.stringify({
          base_url: byId('prov-url').value.trim(),
          api_key: byId('prov-key').value.trim() || undefined,
          provider_id: editingProviderId || undefined,
        }),
      });
      const dl = byId('prov-model-list');
      clear(dl);
      for (const m of res?.models || []) {
        const opt = el('option');
        opt.value = typeof m === 'string' ? m : m.id;
        dl.appendChild(opt);
      }
      showToast(`已拉取 ${(res?.models || []).length} 个可用模型`);
    } catch (err) {
      showToast(err.message);
    }
  });
  byId('btn-prov-cancel').addEventListener('click', () => {
    editingProviderId = null;
    byId('provider-form').reset();
    byId('btn-prov-cancel').hidden = true;
  });
  byId('provider-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const payload = {
      name: byId('prov-name').value.trim(),
      base_url: byId('prov-url').value.trim(),
      default_model: byId('prov-model').value.trim(),
    };
    const key = byId('prov-key').value.trim();
    if (key) payload.api_key = key;
    try {
      if (editingProviderId) {
        await apiFetch(`/api/v1/commander/providers/${encodeURIComponent(editingProviderId)}`, {
          method: 'PATCH',
          body: JSON.stringify(payload),
        });
      } else {
        await apiFetch('/api/v1/commander/providers', {
          method: 'POST',
          body: JSON.stringify(payload),
        });
      }
      editingProviderId = null;
      byId('provider-form').reset();
      byId('btn-prov-cancel').hidden = true;
      showToast('模型接口已保存');
      await loadLlmPane();
    } catch (err) {
      showToast(err.message);
    }
  });

  byId('btn-prof-cancel').addEventListener('click', () => {
    editingProfileId = null;
    editingProfileRaw = null;
    byId('profile-cfg-form').reset();
    byId('btn-prof-cancel').hidden = true;
  });
  byId('profile-cfg-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const prevCfg =
      editingProfileRaw && typeof editingProfileRaw.context_config === 'object'
        ? { ...editingProfileRaw.context_config }
        : {};
    prevCfg.reasoning_effort = byId('prof-reasoning').value;
    const payload = {
      name: byId('prof-name').value.trim(),
      role_kind: byId('prof-role').value,
      provider_id: byId('prof-provider').value || null,
      model_name: byId('prof-model').value.trim(),
      auto_mode: byId('prof-automode').value,
      system_prompt: byId('prof-prompt').value.trim(),
      context_config: prevCfg,
    };
    if (editingProfileRaw) {
      if (editingProfileRaw.scope_type) payload.scope_type = editingProfileRaw.scope_type;
      if (editingProfileRaw.scope_target !== undefined) payload.scope_target = editingProfileRaw.scope_target;
      if (editingProfileRaw.daily_call_limit !== undefined) payload.daily_call_limit = editingProfileRaw.daily_call_limit;
      if (editingProfileRaw.is_enabled !== undefined) payload.is_enabled = editingProfileRaw.is_enabled;
    }
    try {
      if (editingProfileId) {
        await apiFetch(`/api/v1/commander/profiles/${encodeURIComponent(editingProfileId)}`, {
          method: 'PATCH',
          body: JSON.stringify(payload),
        });
      } else {
        await apiFetch('/api/v1/commander/profiles', {
          method: 'POST',
          body: JSON.stringify(payload),
        });
      }
      editingProfileId = null;
      editingProfileRaw = null;
      byId('profile-cfg-form').reset();
      byId('btn-prof-cancel').hidden = true;
      showToast('上下文策略已保存');
      await loadLlmPane();
    } catch (err) {
      showToast(err.message);
    }
  });

  byId('btn-tpl-cancel')?.addEventListener('click', () => {
    editingTemplateId = null;
    byId('template-cfg-form')?.reset();
    if (byId('btn-tpl-cancel')) byId('btn-tpl-cancel').hidden = true;
  });
  byId('template-cfg-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const form = byId('template-cfg-form');
    const subBtn = form?.querySelector('button[type="submit"]');
    const rawContent = byId('tpl-content')?.value.trim() || '';
    let parsedContent = { system_prompt: rawContent };
    if (rawContent.startsWith('{')) {
      try {
        const obj = JSON.parse(rawContent);
        if (obj && typeof obj === 'object' && !Array.isArray(obj)) parsedContent = obj;
      } catch (_err) {
        showToast('JSON 格式不合法，请检查后重试');
        return;
      }
    }
    const payload = {
      template_key: byId('tpl-key')?.value.trim() || '',
      category: byId('tpl-category')?.value || 'prompt',
      title: byId('tpl-title')?.value.trim() || '',
      description: byId('tpl-desc')?.value.trim() || '',
      content: parsedContent,
    };
    if (subBtn) subBtn.disabled = true;
    try {
      if (editingTemplateId) {
        await apiFetch(`/api/v1/commander/templates/${encodeURIComponent(editingTemplateId)}`, {
          method: 'PATCH',
          body: JSON.stringify(payload),
        });
      } else {
        await apiFetch('/api/v1/commander/templates', {
          method: 'POST',
          body: JSON.stringify(payload),
        });
      }
      editingTemplateId = null;
      form.reset();
      if (byId('btn-tpl-cancel')) byId('btn-tpl-cancel').hidden = true;
      showToast('模板已保存');
      await loadLlmPane();
    } catch (err) {
      showToast(err.message);
    } finally {
      if (subBtn) subBtn.disabled = false;
    }
  });
}
