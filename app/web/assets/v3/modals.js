import { apiFetch, byId, fmtRole, showToast, state } from './api.js?v=31';

export function openProfileModal() {
  const user = state.me?.user || {};
  byId('profile-display-name').value = user.display_name || user.username || '';
  byId('profile-username').textContent = user.username || '--';
  byId('profile-role').textContent = fmtRole(state.activeWorkspace?.role);
  byId('profile-cur-pwd').value = '';
  byId('profile-new-pwd').value = '';
  byId('modal-profile').hidden = false;
}

export function initProfile(onProfileUpdated) {
  byId('btn-open-profile').addEventListener('click', openProfileModal);
  byId('btn-close-profile').addEventListener('click', () => (byId('modal-profile').hidden = true));
  byId('modal-profile').addEventListener('click', (e) => {
    if (e.target === byId('modal-profile')) byId('modal-profile').hidden = true;
  });
  byId('profile-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const displayName = byId('profile-display-name').value.trim();
    const curPwd = byId('profile-cur-pwd').value;
    const newPwd = byId('profile-new-pwd').value;
    if (newPwd && !curPwd) {
      showToast('修改密码请先输入当前密码');
      return;
    }
    try {
      if (displayName) {
        await apiFetch('/api/v1/auth/profile', {
          method: 'PATCH',
          body: JSON.stringify({ display_name: displayName }),
        });
      }
      if (newPwd) {
        await apiFetch('/api/v1/auth/change-password', {
          method: 'POST',
          body: JSON.stringify({ current_password: curPwd, new_password: newPwd }),
        });
      }
      byId('modal-profile').hidden = true;
      showToast('个人账户已更新');
      await onProfileUpdated();
    } catch (err) {
      showToast(err.message);
    }
  });
  byId('btn-logout').addEventListener('click', async () => {
    try {
      await apiFetch('/api/v1/auth/logout', { method: 'POST' });
    } finally {
      window.location.replace('/login');
    }
  });
}
