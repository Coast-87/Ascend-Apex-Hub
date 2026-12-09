const SCOPE_META = {
  'knowledge:read': { label: '只读', tone: 'neutral' },
  'proposals:write': { label: '提候选', tone: 'teal' },
  'evidence:write': { label: '传证据', tone: 'cyan' },
  'verification:claim': { label: '领复验', tone: 'indigo' },
  'maintainer:write': { label: '维护者', tone: 'amber' },
};

const ROLE_LABELS = {
  reader: { label: '只读成员', tone: 'neutral' },
  contributor: { label: '算子研发', tone: 'teal' },
  maintainer: { label: '团队维护者', tone: 'amber' },
};

const ROLE_PRESETS = {
  reader: ['knowledge:read'],
  contributor: ['knowledge:read', 'proposals:write', 'evidence:write'],
  verifier: ['knowledge:read', 'evidence:write', 'verification:claim'],
  maintainer: [
    'knowledge:read',
    'proposals:write',
    'evidence:write',
    'verification:claim',
    'maintainer:write',
  ],
};

const STATUS_META = {
  active: { label: '活跃', tone: 'ok' },
  expiring_soon: { label: '即将过期', tone: 'warn' },
  expired: { label: '已过期', tone: 'muted' },
  revoked: { label: '已吊销', tone: 'bad' },
};

const formatDate = new Intl.DateTimeFormat('zh-CN', {
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
});

const node = id => document.getElementById(id);

function formatRelativeExpiry(iso, status) {
  if (status === 'revoked') return '已手动吊销';
  if (!iso) return '—';
  const diffMs = new Date(iso).getTime() - Date.now();
  if (diffMs <= 0) return '已过期';
  const hours = Math.floor(diffMs / 3_600_000);
  if (hours < 24) return `剩余 ${Math.max(1, hours)} 小时`;
  const days = Math.ceil(hours / 24);
  return `剩余 ${days} 天`;
}

function avatarGlyph(label, fallback) {
  const src = (label || fallback || 'A').trim();
  return src.slice(0, 2).toUpperCase();
}

function generateStrongPassword(len = 14) {
  const alphabet = 'abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789!@#$%';
  const bytes = new Uint8Array(len);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, b => alphabet[b % alphabet.length]).join('');
}

export function initMemberManagement(ctx) {
  const {
    request,
    activeConn,
    showToast,
    copyText,
    onSessionAuthenticated,
    onSessionLoggedOut,
    onMembersUpdated,
    getGlobalAdminToken,
    setGlobalAdminToken,
    refreshGlobalOverview,
  } = ctx;

  let sessionState = null; // { user, active_workspace, workspaces }
  let accountsCache = [];
  let accountsSummary = null;
  let membersCache = [];
  let membersSummary = null;
  let statusFilter = '';
  let searchQuery = '';
  let lastLoadedKey = '';
  let selfTokenMode = false;

  const originEl = node('hero-origin-code');
  if (originEl) originEl.textContent = window.location.origin;

  function setCheckboxes(scopes) {
    const picked = new Set(scopes);
    for (const cb of document.querySelectorAll('#member-scopes-grid input[type="checkbox"]')) {
      cb.checked = picked.has(cb.value);
    }
  }

  function getCheckedScopes() {
    return Array.from(document.querySelectorAll('#member-scopes-grid input[type="checkbox"]:checked'))
      .map(cb => cb.value);
  }

  function renderUserPill() {
    const pill = node('user-pill');
    if (!pill) return;
    const user = sessionState?.user;
    if (!user) {
      pill.hidden = true;
      return;
    }
    pill.hidden = false;
    node('user-pill-avatar').textContent = avatarGlyph(user.display_name, user.username);
    node('user-pill-name').textContent = user.display_name || user.username;
    const createSpaceBtn = node('admin-create-space-btn');
    if (createSpaceBtn) createSpaceBtn.hidden = !(user.is_global_admin || getGlobalAdminToken());
  }

  function renderUserAccountDialog() {
    const user = sessionState?.user;
    if (!user) return;
    const role = sessionState?.active_workspace?.role;
    const roleTxt = role ? (ROLE_LABELS[role]?.label || role) : '未分配团队';
    const adminTag = user.is_global_admin ? ' · 全局站长' : '';
    node('user-account-summary').textContent = `${user.display_name} (@${user.username}) · 当前角色：${roleTxt}${adminTag}`;

    const list = node('user-workspaces-list');
    const wsList = sessionState?.workspaces || [];
    const activeWs = sessionState?.active_workspace;
    if (!wsList.length) {
      list.innerHTML = '<li class="connected-item"><span class="connected-item-sub">当前账号尚未加入任何团队空间</span></li>';
      return;
    }
    list.replaceChildren(...wsList.map(ws => {
      const isCur = activeWs && ws.space_id === activeWs.space_id && ws.team_id === activeWs.team_id;
      const li = document.createElement('li');
      li.className = 'connected-item';
      li.dataset.active = String(Boolean(isCur));
      const info = document.createElement('div');
      info.className = 'connected-item-info';
      const name = document.createElement('span');
      name.className = 'connected-item-name';
      name.textContent = `${ws.team_slug} (${ws.space_slug})`;
      const sub = document.createElement('span');
      sub.className = 'connected-item-sub';
      sub.textContent = ROLE_LABELS[ws.role]?.label || ws.role;
      info.append(name, sub);

      const act = document.createElement('div');
      act.className = 'connected-item-actions';
      if (isCur) {
        const cur = document.createElement('span');
        cur.className = 'member-self-pill';
        cur.textContent = '当前';
        act.append(cur);
      } else {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'copy-chip';
        btn.textContent = '切换';
        btn.addEventListener('click', async () => {
          try {
            await request('/api/v1/auth/switch-workspace', {
              method: 'POST',
              body: { space_id: ws.space_id, team_id: ws.team_id },
            });
            node('user-account-dialog').close();
            await restoreSession();
            showToast(`已切换到 ${ws.team_slug}`);
          } catch {
            showToast('切换团队失败，请重试');
          }
        });
        act.append(btn);
      }
      li.append(info, act);
      return li;
    }));
  }

  async function restoreSession() {
    let me = null;
    try {
      me = await request('/api/v1/auth/me');
    } catch (error) {
      console.error('Failed to check session state:', error);
      sessionState = null;
      renderUserPill();
      return false;
    }
    if (!me?.authenticated || !me.user) {
      sessionState = null;
      renderUserPill();
      return false;
    }
    sessionState = me;
    renderUserPill();
    try {
      await onSessionAuthenticated(me);
    } catch (error) {
      console.error('Authenticated workspace initialization failed:', error);
      if (error?.status === 401) {
        sessionState = null;
        renderUserPill();
        return false;
      }
      const pageMsg = node('page-message');
      if (pageMsg) {
        pageMsg.textContent = error?.status === 403
          ? '当前账号尚未分配可用团队工作区，请联系维护者。'
          : '工作区数据初始化失败，请点击右上角刷新重试。';
        pageMsg.hidden = false;
      }
    }
    return true;
  }

  function openTokenReveal({ title, label, spaceSlug, teamSlug, expiresAt, scopes, token }) {
    node('token-reveal-title').textContent = title || 'API Token 已签发';
    const parts = [];
    if (label) parts.push(`备注：${label}`);
    if (spaceSlug) parts.push(`空间：${spaceSlug}`);
    if (teamSlug) parts.push(`团队：${teamSlug}`);
    if (expiresAt) parts.push(`有效期至：${formatDate.format(new Date(expiresAt))}`);
    if (scopes?.length) parts.push(`权限：${scopes.length} 项`);
    node('token-reveal-meta').textContent = parts.join('  ·  ');

    node('token-reveal-value').textContent = token;
    const origin = window.location.origin;
    const snippet = [
      `export APEX_HUB_URL="${origin}"`,
      `export APEX_HUB_TOKEN="${token}"`,
      '# 一键查方向与 Hub 规则切片:',
      'python3 ~/.gemini/config/skills/ascend-apex/scripts/kb/kb_manager.py query-dir --op-dir <op-dir> --use-hub',
    ].join('\n');
    node('token-snippet-env').textContent = snippet;

    node('token-reveal-copy').onclick = () => copyText(token, '已复制明文 Token');
    node('token-snippet-env-copy').onclick = () => copyText(snippet, '已复制终端接入命令');
    node('token-reveal-dialog').showModal();
  }

  node('token-reveal-dialog')?.addEventListener('close', () => {
    node('token-reveal-value').textContent = '';
    node('token-snippet-env').textContent = '';
  });

  function updateSummaryUI() {
    const a = accountsSummary;
    const s = membersSummary;
    node('kpi-accounts-total').textContent = a ? String(a.total) : '—';
    node('kpi-accounts-sub').textContent = a
      ? `活跃 ${a.active} · 维护者 ${a.maintainers} · 停用 ${a.disabled}`
      : '本团队绑定成员';
    node('accounts-count-pill').textContent = `${a ? a.total : 0} 人`;

    node('kpi-members-total').textContent = s ? String(s.total) : '—';
    node('kpi-members-active').textContent = s ? String((s.active || 0) + (s.expiring_soon || 0)) : '—';
    node('kpi-members-expiring').textContent = s ? String(s.expiring_soon || 0) : '—';
    node('kpi-members-inactive').textContent = s ? String((s.expired || 0) + (s.revoked || 0)) : '—';
    const badge = node('members-tab-badge');
    if (badge) {
      const cnt = a ? a.active : (s ? (s.active || 0) + (s.expiring_soon || 0) : 0);
      badge.hidden = !a && !s;
      badge.textContent = String(cnt);
    }
  }

  function renderAccountsTable() {
    const conn = activeConn();
    const canManage = Boolean(conn?.status?.can_maintain);
    const wrap = node('accounts-table-wrap');
    const tbody = node('accounts-tbody');
    const empty = node('accounts-empty');
    const emptyText = node('accounts-empty-text');
    const notice = node('accounts-permission-notice');

    node('account-create-btn').disabled = !canManage;
    const myTokBtn = node('my-token-issue-btn');
    if (myTokBtn) myTokBtn.hidden = !conn;

    if (!conn) {
      wrap.hidden = true;
      notice.hidden = true;
      empty.hidden = false;
      emptyText.textContent = '以维护者身份登录后可查看和添加团队成员账号。';
      return;
    }
    if (!canManage) {
      wrap.hidden = true;
      empty.hidden = false;
      notice.hidden = false;
      notice.textContent = '您当前为非维护者角色，无法管理他人账号；可点击右上角「+ 签发我的 API Token」为本地 Skill/NPU 生成个人凭据。';
      emptyText.textContent = '仅团队维护者可查看与增删成员账号。';
      return;
    }

    notice.hidden = true;
    if (!accountsCache.length) {
      wrap.hidden = true;
      empty.hidden = false;
      emptyText.textContent = '尚未创建团队成员账号，点击右上角「+ 添加成员账号」开始添加。';
      return;
    }

    empty.hidden = true;
    wrap.hidden = false;
    tbody.replaceChildren(...accountsCache.map(acc => {
      const disabled = Boolean(acc.disabled_at);
      const tr = document.createElement('tr');
      if (disabled) tr.className = 'member-row-inactive';

      const tdUser = document.createElement('td');
      const idWrap = document.createElement('div');
      idWrap.className = 'member-identity';
      const avatar = document.createElement('span');
      avatar.className = 'member-avatar';
      avatar.textContent = avatarGlyph(acc.display_name, acc.username);
      const info = document.createElement('div');
      info.className = 'member-identity-text';
      const nameRow = document.createElement('div');
      nameRow.className = 'member-name-row';
      const strong = document.createElement('strong');
      strong.textContent = acc.display_name || acc.username;
      nameRow.append(strong);
      if (acc.is_current) {
        const selfP = document.createElement('span');
        selfP.className = 'member-self-pill';
        selfP.textContent = '当前账号';
        nameRow.append(selfP);
      }
      if (acc.is_global_admin) {
        const adm = document.createElement('span');
        adm.className = 'scope-badge tone-amber';
        adm.textContent = '站长';
        nameRow.append(adm);
      }
      const sub = document.createElement('span');
      sub.className = 'member-sub-meta';
      sub.textContent = `@${acc.username}`;
      info.append(nameRow, sub);
      idWrap.append(avatar, info);
      tdUser.append(idWrap);

      const tdRole = document.createElement('td');
      const rmeta = ROLE_LABELS[acc.role] || { label: acc.role, tone: 'neutral' };
      const rpill = document.createElement('span');
      rpill.className = `scope-badge tone-${rmeta.tone}`;
      rpill.textContent = rmeta.label;
      tdRole.append(rpill);

      const tdState = document.createElement('td');
      const spill = document.createElement('span');
      spill.className = `member-status-pill ${disabled ? 'tone-bad' : 'tone-ok'}`;
      spill.textContent = disabled ? '已停用' : '正常';
      tdState.append(spill);

      const tdTok = document.createElement('td');
      tdTok.textContent = `${acc.active_tokens ?? 0} 把有效`;

      const tdLogin = document.createElement('td');
      tdLogin.className = 'member-sub-meta';
      tdLogin.textContent = acc.last_login_at ? formatDate.format(new Date(acc.last_login_at)) : '尚未登录';

      const tdAct = document.createElement('td');
      const bar = document.createElement('div');
      bar.className = 'member-actions-bar';

      const editBtn = document.createElement('button');
      editBtn.type = 'button';
      editBtn.className = 'copy-chip';
      editBtn.textContent = '编辑/改密';
      editBtn.addEventListener('click', () => openEditAccountDialog(acc));

      const toggleBtn = document.createElement('button');
      toggleBtn.type = 'button';
      toggleBtn.className = disabled ? 'copy-chip' : 'copy-chip copy-chip-danger';
      toggleBtn.textContent = disabled ? '启用' : '停用';
      toggleBtn.disabled = Boolean(acc.is_current && !disabled);
      toggleBtn.addEventListener('click', () => toggleAccountDisabled(acc));

      bar.append(editBtn, toggleBtn);
      tdAct.append(bar);
      tr.append(tdUser, tdRole, tdState, tdTok, tdLogin, tdAct);
      return tr;
    }));
  }

  function renderMembersTable() {
    const conn = activeConn();
    const canManage = Boolean(conn?.status?.can_maintain);
    const wrap = node('members-table-wrap');
    const tbody = node('members-tbody');
    const empty = node('members-empty');
    const emptyText = node('members-empty-text');
    const notice = node('members-permission-notice');

    node('members-refresh-btn').disabled = !conn;
    node('member-issue-btn').disabled = !canManage;
    node('member-search-input').disabled = !canManage;
    for (const pill of document.querySelectorAll('#member-status-pills .filter-pill')) {
      pill.disabled = !canManage;
    }

    if (!conn) {
      membersSummary = null;
      updateSummaryUI();
      wrap.hidden = true;
      notice.hidden = true;
      empty.hidden = false;
      emptyText.textContent = '登录后查看和管理团队 API Token。';
      return;
    }

    if (!canManage) {
      membersSummary = null;
      updateSummaryUI();
      wrap.hidden = true;
      empty.hidden = false;
      notice.hidden = true;
      emptyText.textContent = '团队级全量 API Token 清单仅对维护者可见；您可以点击顶部「+ 签发我的 API Token」生成个人 Skill/NPU 凭据。';
      return;
    }

    notice.hidden = true;
    const q = searchQuery.trim().toLowerCase();
    const filtered = membersCache.filter(m => {
      if (statusFilter && m.status !== statusFilter) return false;
      if (!q) return true;
      const hay = `${m.label || ''} ${m.owner_name || ''} ${m.owner_username || ''} ${m.id} ${(m.scopes || []).join(' ')}`.toLowerCase();
      return hay.includes(q);
    });

    if (!filtered.length) {
      wrap.hidden = true;
      empty.hidden = false;
      emptyText.textContent = membersCache.length
        ? '当前筛选条件下没有匹配的 API Token。'
        : '暂无 API Token，点击「+ 签发团队 API Token」创建。';
      return;
    }

    empty.hidden = true;
    wrap.hidden = false;
    tbody.replaceChildren(...filtered.map(m => {
      const tr = document.createElement('tr');
      if (m.status === 'revoked' || m.status === 'expired') tr.className = 'member-row-inactive';

      const tdId = document.createElement('td');
      const idWrap = document.createElement('div');
      idWrap.className = 'member-identity';
      const avatar = document.createElement('span');
      avatar.className = 'member-avatar';
      avatar.textContent = avatarGlyph(m.label, m.id);
      const info = document.createElement('div');
      info.className = 'member-identity-text';
      const nameRow = document.createElement('div');
      nameRow.className = 'member-name-row';
      const nameEl = document.createElement('strong');
      nameEl.textContent = m.label || `未命名 Token (${String(m.id).slice(0, 8)})`;
      nameRow.append(nameEl);
      if (m.owner_name || m.owner_username) {
        const ownerChip = document.createElement('span');
        ownerChip.className = 'member-owner-chip';
        ownerChip.textContent = `归属: ${m.owner_name || m.owner_username}`;
        nameRow.append(ownerChip);
      }
      if (m.is_current) {
        const curBadge = document.createElement('span');
        curBadge.className = 'member-self-pill';
        curBadge.textContent = '当前凭据';
        nameRow.append(curBadge);
      }
      const idBtn = document.createElement('button');
      idBtn.type = 'button';
      idBtn.className = 'member-uuid-btn';
      idBtn.title = '点击复制完整凭据 UUID';
      idBtn.textContent = String(m.id).slice(0, 13) + '…';
      idBtn.addEventListener('click', () => copyText(String(m.id), '已复制 Token UUID'));
      info.append(nameRow, idBtn);
      idWrap.append(avatar, info);
      tdId.append(idWrap);

      const tdStatus = document.createElement('td');
      const stMeta = STATUS_META[m.status] || { label: m.status, tone: 'muted' };
      const stPill = document.createElement('span');
      stPill.className = `member-status-pill tone-${stMeta.tone}`;
      stPill.textContent = stMeta.label;
      tdStatus.append(stPill);

      const tdScopes = document.createElement('td');
      const scList = document.createElement('div');
      scList.className = 'member-scopes-list';
      for (const sc of m.scopes || []) {
        const meta = SCOPE_META[sc] || { label: sc, tone: 'neutral' };
        const chip = document.createElement('span');
        chip.className = `scope-badge tone-${meta.tone}`;
        chip.title = sc;
        chip.textContent = meta.label;
        scList.append(chip);
      }
      tdScopes.append(scList);

      const tdAct = document.createElement('td');
      const onlineLabels = { online: '在线', recent: '近期活跃', offline: '离线', never: '从未连接' };
      const onlineState = m.online_state || (m.last_used_at ? 'offline' : 'never');
      const actMain = document.createElement('div');
      actMain.className = 'member-activity-main';
      const dot = document.createElement('span');
      dot.className = `online-dot state-${onlineState}`;
      actMain.append(dot, document.createTextNode(`${onlineLabels[onlineState] || '未知'} · 调用 ${m.request_count ?? 0} 次`));
      const actSub = document.createElement('div');
      actSub.className = 'member-sub-meta';
      const subParts = [];
      if (m.last_client_ip) subParts.push(m.last_client_ip);
      if (m.last_used_at) subParts.push(`最近连接 ${formatDate.format(new Date(m.last_used_at))}`);
      else subParts.push(`创建于 ${formatDate.format(new Date(m.created_at))}`);
      actSub.textContent = subParts.join(' · ');
      tdAct.append(actMain, actSub);

      const tdExp = document.createElement('td');
      const expMain = document.createElement('div');
      expMain.className = `member-expiry-main tone-${stMeta.tone}`;
      expMain.textContent = formatRelativeExpiry(m.expires_at, m.status);
      const expSub = document.createElement('div');
      expSub.className = 'member-sub-meta';
      expSub.textContent = m.revoked_at
        ? `吊销于 ${formatDate.format(new Date(m.revoked_at))}`
        : formatDate.format(new Date(m.expires_at));
      tdExp.append(expMain, expSub);

      const tdActions = document.createElement('td');
      const actBar = document.createElement('div');
      actBar.className = 'member-actions-bar';
      const isInactive = m.status === 'revoked';

      const editBtn = document.createElement('button');
      editBtn.type = 'button';
      editBtn.className = 'copy-chip';
      editBtn.textContent = '调权限';
      editBtn.disabled = isInactive;
      editBtn.addEventListener('click', () => openEditTokenDialog(m));

      const rotBtn = document.createElement('button');
      rotBtn.type = 'button';
      rotBtn.className = 'copy-chip';
      rotBtn.textContent = '轮换';
      rotBtn.disabled = isInactive || m.is_current;
      rotBtn.addEventListener('click', () => runRotateMember(m));

      const revBtn = document.createElement('button');
      revBtn.type = 'button';
      revBtn.className = 'copy-chip copy-chip-danger';
      revBtn.textContent = '吊销';
      revBtn.disabled = isInactive || m.is_current;
      revBtn.addEventListener('click', () => runRevokeMember(m));

      actBar.append(editBtn, rotBtn, revBtn);
      tdActions.append(actBar);

      tr.append(tdId, tdStatus, tdScopes, tdAct, tdExp, tdActions);
      return tr;
    }));
  }

  async function loadMembers() {
    const conn = activeConn();
    if (!conn || !conn.status?.can_maintain) {
      accountsCache = [];
      accountsSummary = null;
      membersCache = [];
      membersSummary = null;
      lastLoadedKey = '';
      renderAccountsTable();
      renderMembersTable();
      updateSummaryUI();
      return;
    }
    try {
      const [accData, tokData] = await Promise.all([
        request('/api/v1/accounts', { credential: conn.token }),
        request('/api/v1/maintainer/members', { credential: conn.token }),
      ]);
      accountsCache = accData.items || [];
      accountsSummary = accData.summary || null;
      membersCache = tokData.items || [];
      membersSummary = tokData.summary || null;
      lastLoadedKey = conn.key;
      updateSummaryUI();
      renderAccountsTable();
      renderMembersTable();
      onMembersUpdated?.({ accountsSummary, membersSummary, sessionState });
    } catch {
      showToast('加载成员数据失败，请重试');
    }
  }

  function openCreateAccountDialog() {
    node('account-edit-id').value = '';
    node('account-dialog-eyebrow').textContent = 'NEW TEAM ACCOUNT';
    node('account-dialog-title').textContent = '添加团队成员账号';
    node('account-dialog-desc').textContent = '创建后成员即可使用用户名/邮箱与密码直接登录网页，无需传递 Token。';
    node('account-username-group').hidden = false;
    node('account-username-input').required = true;
    node('account-username-input').value = '';
    node('account-display-input').value = '';
    node('account-role-select').value = 'contributor';
    node('account-password-label').textContent = '初始密码（至少 8 位）';
    node('account-password-input').required = true;
    node('account-password-input').value = generateStrongPassword(12);
    node('account-form-submit').textContent = '创建账号';
    node('account-form-error').hidden = true;
    node('account-dialog').showModal();
  }

  function openEditAccountDialog(acc) {
    node('account-edit-id').value = acc.user_id;
    node('account-dialog-eyebrow').textContent = 'EDIT ACCOUNT';
    node('account-dialog-title').textContent = `编辑成员 · ${acc.display_name} (@${acc.username})`;
    node('account-dialog-desc').textContent = '修改显示名、角色或重置登录密码（密码留空表示不修改）。';
    node('account-username-group').hidden = true;
    node('account-username-input').required = false;
    node('account-display-input').value = acc.display_name || '';
    node('account-role-select').value = acc.role || 'contributor';
    node('account-password-label').textContent = '重置密码（可选，留空不改）';
    node('account-password-input').required = false;
    node('account-password-input').value = '';
    node('account-form-submit').textContent = '保存修改';
    node('account-form-error').hidden = true;
    node('account-dialog').showModal();
  }

  async function toggleAccountDisabled(acc) {
    const conn = activeConn();
    if (!conn) return;
    const willDisable = !acc.disabled_at;
    const label = `${acc.display_name} (@${acc.username})`;
    if (willDisable && !window.confirm(`确定停用账号「${label}」吗？停用将立即踢出其网页会话并吊销其在本团队名下的全部 API Token。`)) {
      return;
    }
    try {
      await request(`/api/v1/accounts/${acc.user_id}`, {
        credential: conn.token,
        method: 'PATCH',
        body: { disabled: willDisable },
      });
      showToast(willDisable ? `已停用账号 ${label}` : `已重新启用账号 ${label}`);
      await loadMembers();
    } catch (error) {
      showToast(error.status === 409 ? '不能停用当前登录账号' : '操作失败，请重试');
    }
  }

  function openIssueTokenDialog({ selfMode = false } = {}) {
    selfTokenMode = selfMode;
    node('member-edit-id').value = '';
    node('member-dialog-eyebrow').textContent = selfMode ? 'MY API TOKEN' : 'TEAM API TOKEN';
    node('member-dialog-title').textContent = selfMode ? '签发我的 API Token' : '签发团队 API Token';
    node('member-dialog-desc').textContent = '供 Skill query-dir、MCP 或 NPU 容器无交互调用。明文 Token 仅展示一次。';
    node('member-label-input').value = '';
    node('member-days-group').hidden = false;
    node('member-days-input').value = '30';
    node('member-form-submit').textContent = '立即签发';
    node('member-form-error').hidden = true;
    setCheckboxes(ROLE_PRESETS.contributor);
    node('member-dialog').showModal();
  }

  function openEditTokenDialog(member) {
    selfTokenMode = false;
    node('member-edit-id').value = member.id;
    node('member-dialog-eyebrow').textContent = 'EDIT TOKEN SCOPES';
    node('member-dialog-title').textContent = `调整 API Token 权限 · ${member.label || String(member.id).slice(0, 8)}`;
    node('member-dialog-desc').textContent = '修改备注名与允许的权限范围，变更立即生效且无需重新分发 Token。';
    node('member-label-input').value = member.label || '';
    node('member-days-group').hidden = true;
    node('member-form-submit').textContent = '保存变更';
    node('member-form-error').hidden = true;
    setCheckboxes(member.scopes || []);
    node('member-dialog').showModal();
  }

  async function runRevokeMember(member) {
    const conn = activeConn();
    if (!conn) return;
    const label = member.label || String(member.id).slice(0, 8);
    if (!window.confirm(`确定吊销 API Token「${label}」吗？吊销后立即失效。`)) return;
    try {
      await request(`/api/v1/maintainer/members/${member.id}/revoke`, {
        credential: conn.token,
        method: 'POST',
      });
      showToast(`已吊销 Token「${label}」`);
      await loadMembers();
    } catch (error) {
      showToast(error.status === 409 ? '无法吊销当前登录凭据' : '吊销失败，请重试');
    }
  }

  async function runRotateMember(member) {
    const conn = activeConn();
    if (!conn) return;
    const label = member.label || String(member.id).slice(0, 8);
    const rawDays = window.prompt(`为「${label}」轮换续期新 Token（1–30 天，旧 Token 立即失效）：`, '30');
    if (rawDays === null) return;
    const days = Number.parseInt(rawDays, 10);
    if (!Number.isInteger(days) || days < 1 || days > 30) {
      showToast('有效天数必须是 1 到 30 之间的整数');
      return;
    }
    try {
      const res = await request(`/api/v1/maintainer/members/${member.id}/rotate`, {
        credential: conn.token,
        method: 'POST',
        body: { days },
      });
      await loadMembers();
      openTokenReveal({
        title: `已轮换 API Token · ${res.label || label}`,
        label: res.label || label,
        spaceSlug: conn.space_slug,
        teamSlug: conn.team_slug,
        expiresAt: res.expires_at,
        scopes: res.scopes,
        token: res.token,
      });
    } catch (error) {
      showToast(error.status === 409 ? '不能直接轮换当前登录凭据' : '轮换失败，请重试');
    }
  }

  // Hero Account Login form
  node('hero-login-form')?.addEventListener('submit', async event => {
    event.preventDefault();
    const username = node('login-username').value.trim();
    const password = node('login-password').value;
    const errEl = node('hero-login-error');
    const btn = node('hero-login-submit');
    errEl.hidden = true;
    btn.disabled = true;
    try {
      const me = await request('/api/v1/auth/login', {
        method: 'POST',
        body: { username, password, remember_days: 14 },
      });
      sessionState = me;
      node('hero-login-form').reset();
      renderUserPill();
      await onSessionAuthenticated(me);
      showToast(`欢迎回来，${me.user.display_name}`);
    } catch (error) {
      errEl.textContent = error.status === 401 ? '用户名/邮箱或密码错误，或账号已停用。' : '登录失败，请检查服务状态。';
      errEl.hidden = false;
    } finally {
      btn.disabled = false;
    }
  });

  // Topbar user pill -> profile / workspace switch / change password / logout
  node('user-pill')?.addEventListener('click', () => {
    renderUserAccountDialog();
    node('cp-error').hidden = true;
    node('change-password-form').reset();
    node('user-account-dialog').showModal();
  });

  node('logout-button')?.addEventListener('click', async () => {
    try {
      await request('/api/v1/auth/logout', { method: 'POST' });
    } catch {}
    sessionState = null;
    renderUserPill();
    node('user-account-dialog').close();
    onSessionLoggedOut();
    showToast('已安全退出登录');
  });

  node('change-password-form')?.addEventListener('submit', async event => {
    event.preventDefault();
    const errEl = node('cp-error');
    const btn = node('cp-submit');
    errEl.hidden = true;
    btn.disabled = true;
    try {
      await request('/api/v1/auth/change-password', {
        method: 'POST',
        body: {
          current_password: node('cp-current').value,
          new_password: node('cp-new').value,
        },
      });
      node('change-password-form').reset();
      showToast('登录密码已更新');
    } catch (error) {
      errEl.textContent = error.status === 400 ? '当前密码不正确。' : '密码修改失败（新密码需至少 8 位）。';
      errEl.hidden = false;
    } finally {
      btn.disabled = false;
    }
  });

  // Account create/edit form
  node('account-create-btn')?.addEventListener('click', openCreateAccountDialog);
  node('account-gen-password-btn')?.addEventListener('click', () => {
    const pw = generateStrongPassword(12);
    node('account-password-input').value = pw;
    copyText(pw, '已生成并复制随机密码');
  });

  node('account-form')?.addEventListener('submit', async event => {
    event.preventDefault();
    const conn = activeConn();
    if (!conn) return;
    const editId = node('account-edit-id').value.trim();
    const displayName = node('account-display-input').value.trim();
    const role = node('account-role-select').value;
    const password = node('account-password-input').value;
    const errEl = node('account-form-error');
    const btn = node('account-form-submit');
    errEl.hidden = true;
    btn.disabled = true;
    try {
      if (editId) {
        const payload = { display_name: displayName, role };
        if (password) payload.new_password = password;
        await request(`/api/v1/accounts/${editId}`, {
          credential: conn.token,
          method: 'PATCH',
          body: payload,
        });
        node('account-dialog').close();
        showToast(`已更新成员「${displayName}」`);
      } else {
        const username = node('account-username-input').value.trim();
        await request('/api/v1/accounts', {
          credential: conn.token,
          method: 'POST',
          body: { username, display_name: displayName, password, role },
        });
        node('account-dialog').close();
        await copyText(`登录地址: ${window.location.origin}\n账号: ${username}\n初始密码: ${password}`, `已创建成员「${displayName}」并复制登录信息`);
      }
      await loadMembers();
    } catch (error) {
      const msgs = {
        409: editId ? '不能降级或停用自己当前账号。' : '该账号已在当前团队中。',
        422: '请检查账号格式（字母/数字/._@-，2–80位）与密码长度（至少 8 位）。',
      };
      errEl.textContent = msgs[error.status] || '保存失败，请重试。';
      errEl.hidden = false;
    } finally {
      btn.disabled = false;
    }
  });

  // Role presets & day quick chips for API Token modal
  for (const chip of document.querySelectorAll('#member-role-presets .preset-chip')) {
    chip.addEventListener('click', () => {
      const scopes = ROLE_PRESETS[chip.dataset.preset];
      if (scopes) setCheckboxes(scopes);
    });
  }
  for (const chip of document.querySelectorAll('#member-days-group [data-days]')) {
    chip.addEventListener('click', () => {
      node('member-days-input').value = chip.dataset.days;
    });
  }

  node('member-form')?.addEventListener('submit', async event => {
    event.preventDefault();
    const conn = activeConn();
    if (!conn) return;
    const editId = node('member-edit-id').value.trim();
    const label = node('member-label-input').value.trim();
    const scopes = getCheckedScopes();
    const errEl = node('member-form-error');
    const submitBtn = node('member-form-submit');
    errEl.hidden = true;
    if (!scopes.length) {
      errEl.textContent = '请至少选择 1 项权限范围。';
      errEl.hidden = false;
      return;
    }
    submitBtn.disabled = true;
    try {
      if (editId) {
        await request(`/api/v1/maintainer/members/${editId}`, {
          credential: conn.token,
          method: 'PATCH',
          body: { label, scopes },
        });
        node('member-dialog').close();
        showToast(`已更新 Token「${label}」的权限`);
        await loadMembers();
      } else {
        const days = Number.parseInt(node('member-days-input').value, 10) || 30;
        const endpoint = selfTokenMode ? '/api/v1/my-tokens' : '/api/v1/maintainer/members';
        const res = await request(endpoint, {
          credential: conn.token,
          method: 'POST',
          body: { label, scopes, days },
        });
        node('member-dialog').close();
        await loadMembers();
        openTokenReveal({
          title: `API Token 已签发 · ${res.label || label}`,
          label: res.label || label,
          spaceSlug: conn.space_slug,
          teamSlug: conn.team_slug,
          expiresAt: res.expires_at,
          scopes: res.scopes,
          token: res.token,
        });
      }
    } catch (error) {
      const msgs = {
        403: '所选权限超出了您当前的角色范围。',
        409: '为防止自锁，不能移除当前凭据自身的 maintainer:write 权限。',
        422: '请检查备注名、权限和有效天数（1–30）。',
      };
      errEl.textContent = msgs[error.status] || '操作失败，请重试。';
      errEl.hidden = false;
    } finally {
      submitBtn.disabled = false;
    }
  });

  for (const pill of document.querySelectorAll('#member-status-pills .filter-pill')) {
    pill.addEventListener('click', () => {
      statusFilter = pill.dataset.memberStatus;
      for (const other of document.querySelectorAll('#member-status-pills .filter-pill')) {
        other.setAttribute('aria-pressed', String(other === pill));
      }
      renderMembersTable();
    });
  }
  node('member-search-input')?.addEventListener('input', event => {
    searchQuery = event.target.value;
    renderMembersTable();
  });
  node('member-issue-btn')?.addEventListener('click', () => openIssueTokenDialog({ selfMode: false }));
  node('my-token-issue-btn')?.addEventListener('click', () => openIssueTokenDialog({ selfMode: true }));
  node('members-refresh-btn')?.addEventListener('click', loadMembers);

  function openAdminSpaceModal() {
    node('admin-space-error').hidden = true;
    const isAdminSession = Boolean(sessionState?.user?.is_global_admin);
    const tokenInput = node('admin-token-input');
    tokenInput.required = !isAdminSession;
    tokenInput.placeholder = isAdminSession
      ? '已以站长账号登录，留空即可直接使用当前会话'
      : '输入服务端配置的 APEX_GLOBAL_ADMIN_TOKEN';
    const saved = getGlobalAdminToken();
    if (saved) tokenInput.value = saved;
    node('admin-space-dialog').showModal();
  }
  node('hero-admin-space-btn')?.addEventListener('click', openAdminSpaceModal);
  node('admin-create-space-btn')?.addEventListener('click', openAdminSpaceModal);

  node('admin-space-form')?.addEventListener('submit', async event => {
    event.preventDefault();
    const adminToken = node('admin-token-input').value.trim();
    const spaceSlug = node('admin-space-slug').value.trim();
    const teamSlug = node('admin-team-slug').value.trim();
    const label = node('admin-leader-label').value.trim();
    const days = Number.parseInt(node('admin-token-days').value, 10) || 30;
    const errEl = node('admin-space-error');
    const submitBtn = node('admin-space-submit');
    errEl.hidden = true;
    submitBtn.disabled = true;
    try {
      if (sessionState?.user?.is_global_admin && !adminToken) {
        const res = await request('/api/v1/admin/spaces-session', {
          method: 'POST',
          body: { space_slug: spaceSlug, team_slug: teamSlug },
        });
        node('admin-space-dialog').close();
        node('admin-space-form').reset();
        await restoreSession();
        await refreshGlobalOverview?.();
        showToast(`已创建团队空间「${res.space_slug}」并自动加入维护者`);
      } else {
        const res = await request('/api/v1/admin/spaces', {
          credential: adminToken,
          method: 'POST',
          body: { space_slug: spaceSlug, team_slug: teamSlug, label, days },
        });
        setGlobalAdminToken(adminToken);
        node('admin-space-dialog').close();
        node('admin-space-form').reset();
        await refreshGlobalOverview?.();
        openTokenReveal({
          title: `团队空间「${res.space_slug}」已创建`,
          label: res.label,
          spaceSlug: res.space_slug,
          teamSlug: res.team_slug,
          expiresAt: res.expires_at,
          scopes: res.scopes,
          token: res.token,
        });
      }
    } catch (error) {
      const msgs = {
        401: '全局管理员凭据无效。',
        403: '仅站长账号可执行此操作。',
        409: '该空间标识（space_slug）已存在。',
        422: '标识仅支持小写字母、数字和连字符。',
        503: '服务端未配置 APEX_GLOBAL_ADMIN_TOKEN。',
      };
      errEl.textContent = msgs[error.status] || '创建空间失败，请检查配置。';
      errEl.hidden = false;
    } finally {
      submitBtn.disabled = false;
    }
  });

  return {
    restoreSession,
    loadMembers,
    renderMembersTable,
    getSessionState: () => sessionState,
    getSummary: () => ({ accountsSummary, membersSummary }),
    openCreateAccountDialog,
    openSelfTokenDialog: () => openIssueTokenDialog({ selfMode: true }),
    syncAdminControls() {
      const btn = node('admin-create-space-btn');
      if (btn) btn.hidden = !(sessionState?.user?.is_global_admin || getGlobalAdminToken());
    },
    onConnectionChanged() {
      const conn = activeConn();
      if (!conn || conn.key !== lastLoadedKey) {
        loadMembers();
      } else {
        renderAccountsTable();
        renderMembersTable();
      }
    },
  };
}
