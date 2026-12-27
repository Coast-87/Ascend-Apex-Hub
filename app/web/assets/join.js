import { setError } from './summit-auth.js?v=1';

const byId = (id) => document.getElementById(id);

function extractInviteCode() {
  const parts = window.location.pathname.split('/').filter(Boolean);
  const idx = parts.indexOf('join');
  if (idx >= 0 && parts[idx + 1]) {
    try {
      return decodeURIComponent(parts[idx + 1]);
    } catch {
      return '';
    }
  }
  return '';
}

function roleLabel(role) {
  if (role === 'maintainer') return '队长';
  if (role === 'contributor') return '队员';
  if (role === 'reader') return '观察员';
  return '—';
}

function formatDateTime(iso) {
  if (!iso) return '--';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

const inviteCode = extractInviteCode();

async function loadInvitePreview() {
  const loadingEl = byId('invite-loading');
  const metaEl = byId('invite-meta');
  const formEl = byId('join-form');

  if (!inviteCode) {
    if (loadingEl) loadingEl.hidden = true;
    setError('邀请链接格式不正确，缺少邀请码。');
    return;
  }

  try {
    const res = await fetch(`/api/v1/invites/${encodeURIComponent(inviteCode)}/preview`, {
      credentials: 'same-origin',
      cache: 'no-store',
    });
    const data = await res.json().catch(() => ({}));

    if (!res.ok) {
      if (loadingEl) loadingEl.hidden = true;
      const fallback = res.status === 410
        ? '该邀请链接已过期、已撤销或名额已满。'
        : '邀请链接无效，请联系队长重新生成。';
      setError(fallback, data);
      return;
    }

    if (data?.valid !== true) {
      if (loadingEl) loadingEl.hidden = true;
      setError(data?.reason || '该邀请链接当前不可用，请联系队长重新生成。');
      return;
    }

    const teamName = data.team_name || data.team_slug || data.workspace_name || '—';
    const role = data.role;
    const remaining =
      typeof data.remaining_uses === 'number'
        ? data.remaining_uses
        : typeof data.max_uses === 'number' && typeof data.used_count === 'number'
          ? Math.max(0, data.max_uses - data.used_count)
          : '--';

    if (byId('invite-team-name')) byId('invite-team-name').textContent = String(teamName);
    const roleBadge = byId('invite-role-badge');
    if (roleBadge) {
      roleBadge.textContent = roleLabel(role);
      roleBadge.className = role === 'maintainer' ? 'badge badge-amber' : 'badge badge-cobalt';
    }
    if (byId('invite-remaining')) {
      byId('invite-remaining').textContent =
        typeof data.max_uses === 'number' ? `${remaining} / ${data.max_uses}` : String(remaining);
    }
    if (byId('invite-expires')) {
      byId('invite-expires').textContent = formatDateTime(data.expires_at);
    }

    if (loadingEl) loadingEl.hidden = true;
    if (metaEl) metaEl.hidden = false;
    if (formEl) formEl.hidden = false;
    byId('join-username')?.focus();
  } catch {
    if (loadingEl) loadingEl.hidden = true;
    setError('无法连接服务端校验邀请链接，请稍后重试。');
  }
}

loadInvitePreview();

byId('join-form')?.addEventListener('submit', async (event) => {
  event.preventDefault();
  setError();

  const username = (byId('join-username')?.value || '').trim().toLowerCase();
  const displayName = (byId('join-display-name')?.value || '').trim();
  const password = byId('join-password')?.value || '';

  if (!/^[a-z0-9][a-z0-9._@-]{1,79}$/.test(username)) {
    setError('用户名需以字母或数字开头，长度为 2 至 80 个字符，允许 . _ @ -。');
    return;
  }
  if (!displayName) {
    setError('请填写昵称。');
    return;
  }
  if (password.length < 8) {
    setError('密码长度至少为 8 位。');
    return;
  }

  const btn = byId('join-submit');
  if (btn) {
    btn.disabled = true;
    btn.textContent = '正在加入战队…';
  }

  try {
    const res = await fetch(`/api/v1/invites/${encodeURIComponent(inviteCode)}/join`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: {
        'Content-Type': 'application/json',
        'X-Apex-Requested-With': 'web',
      },
      body: JSON.stringify({
        username,
        display_name: displayName,
        password,
      }),
    });

    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      const fallback = res.status === 409
        ? '该用户名已被占用，请更换其他用户名。'
        : res.status === 410
          ? '邀请链接已失效或名额已满。'
          : '加入战队失败，请检查输入内容。';
      setError(fallback, body);
      return;
    }

    window.location.replace('/manage');
  } catch {
    setError('网络异常，无法完成注册，请稍后重试。');
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = '创建账号并进入战队';
    }
  }
});
