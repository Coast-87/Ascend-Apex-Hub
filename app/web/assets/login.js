import { setError } from './summit-auth.js?v=1';

const byId = (id) => document.getElementById(id);

const originEl = byId('login-origin');
if (originEl) {
  originEl.textContent = window.location.host;
}

function resolveNextUrl() {
  const raw = new URLSearchParams(window.location.search).get('next') || '';
  if (raw.startsWith('/manage') || raw.startsWith('/oauth/authorize?')) return raw;
  return '/manage';
}

async function redirectIfAuthenticated() {
  try {
    const res = await fetch('/api/v1/auth/me', {
      credentials: 'same-origin',
      cache: 'no-store',
    });
    if (!res.ok) return;
    const me = await res.json();
    if (me?.authenticated) {
      window.location.replace(resolveNextUrl());
    }
  } catch {}
}

redirectIfAuthenticated();

byId('login-form')?.addEventListener('submit', async (event) => {
  event.preventDefault();
  setError();

  const username = (byId('login-username')?.value || '').trim();
  const password = byId('login-password')?.value || '';
  if (!username || !password) {
    setError('请输入用户名和密码。');
    return;
  }
  if (username.length < 2) {
    setError('用户名至少需要 2 个字符。');
    return;
  }

  const btn = byId('login-submit');
  if (btn) {
    btn.disabled = true;
    btn.textContent = '登录中…';
  }

  try {
    const res = await fetch('/api/v1/auth/login', {
      method: 'POST',
      credentials: 'same-origin',
      headers: {
        'Content-Type': 'application/json',
        'X-Apex-Requested-With': 'web',
      },
      body: JSON.stringify({ username, password }),
    });

    if (!res.ok) {
      const body = await res.json().catch(() => null);
      const fallback = res.status === 403 ? '该账号已被停用，请联系队长。' : '用户名或密码不正确，请重试。';
      setError(fallback, body);
      return;
    }

    window.location.replace(resolveNextUrl());
  } catch {
    setError('无法连接工作台，请稍后重试。');
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = '进入战队工作台';
    }
  }
});
