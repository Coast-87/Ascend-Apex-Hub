const byId = (id) => document.getElementById(id);
const THEME_KEY = 'apex-platform-theme';

function loadSavedTheme() {
  try {
    const saved = localStorage.getItem(THEME_KEY) || localStorage.getItem('apex-hub-theme-v2');
    if (saved === 'dark' || saved === 'light') return saved;
  } catch {}
  return 'dark';
}

function applyTheme(theme, persist = false) {
  document.documentElement.dataset.theme = theme;
  if (persist) {
    try {
      localStorage.setItem(THEME_KEY, theme);
    } catch {}
  }
}

applyTheme(loadSavedTheme(), false);

byId('theme-toggle')?.addEventListener('click', () => {
  const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
  applyTheme(next, true);
});

const originEl = byId('login-origin');
if (originEl) {
  originEl.textContent = window.location.host;
}

byId('pw-toggle')?.addEventListener('click', () => {
  const input = byId('login-password');
  if (!input) return;
  const showing = input.type === 'text';
  input.type = showing ? 'password' : 'text';
  byId('pw-toggle')?.setAttribute('aria-label', showing ? '显示密码' : '隐藏密码');
});

function resolveNextUrl() {
  const raw = new URLSearchParams(window.location.search).get('next') || '';
  if (raw.startsWith('/manage')) return raw;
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

function showError(msg) {
  const errEl = byId('login-error');
  if (!errEl) return;
  errEl.textContent = msg;
  errEl.hidden = false;
}

function hideError() {
  const errEl = byId('login-error');
  if (!errEl) return;
  errEl.textContent = '';
  errEl.hidden = true;
}

byId('login-form')?.addEventListener('submit', async (event) => {
  event.preventDefault();
  hideError();

  const username = (byId('login-username')?.value || '').trim();
  const password = byId('login-password')?.value || '';
  if (!username || !password) {
    showError('请输入用户名和密码。');
    return;
  }

  const btn = byId('login-submit');
  if (btn) {
    btn.disabled = true;
    btn.textContent = '登录中...';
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
      let msg = '用户名或密码不正确，请重试。';
      try {
        const body = await res.json();
        const detail = body?.message || body?.detail || body?.error?.message;
        if (detail) msg = String(detail);
        else if (res.status === 403) msg = '该账号已被停用，请联系队长。';
      } catch {}
      showError(msg);
      return;
    }

    window.location.replace(resolveNextUrl());
  } catch {
    showError('无法连接到控制面服务，请稍后重试。');
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = '进入战队工作台';
    }
  }
});
