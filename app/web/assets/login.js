const node = id => document.getElementById(id);

function applyTheme(theme, persist = false) {
  document.documentElement.dataset.theme = theme;
  if (persist) {
    try { localStorage.setItem('apex-hub-theme-v2', theme); } catch {}
  }
}

try {
  const saved = localStorage.getItem('apex-hub-theme-v2');
  if (saved === 'dark' || saved === 'light') applyTheme(saved);
} catch {}

node('theme-toggle')?.addEventListener('click', () => {
  applyTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark', true);
});

if (node('login-origin')) node('login-origin').textContent = window.location.origin;

node('pw-toggle')?.addEventListener('click', () => {
  const input = node('login-password');
  const showing = input.type === 'text';
  input.type = showing ? 'password' : 'text';
  node('pw-toggle').setAttribute('aria-label', showing ? '显示密码' : '隐藏密码');
});

function resolveNextUrl() {
  const raw = new URLSearchParams(window.location.search).get('next') || '';
  if (raw.startsWith('/manage')) return raw;
  return '/manage';
}

async function redirectIfAuthenticated() {
  try {
    const res = await fetch('/api/v1/auth/me', { credentials: 'same-origin', cache: 'no-store' });
    if (res.ok) {
      const me = await res.json();
      if (me?.authenticated) {
        window.location.replace(resolveNextUrl());
      }
    }
  } catch {}
}

redirectIfAuthenticated();

node('login-form')?.addEventListener('submit', async event => {
  event.preventDefault();
  const username = node('login-username').value.trim();
  const password = node('login-password').value;
  const errEl = node('login-error');
  const btn = node('login-submit');
  errEl.hidden = true;
  btn.disabled = true;
  btn.textContent = '登录中...';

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
      let msg = '账号或密码不正确，请重试。';
      try {
        const body = await res.json();
        if (res.status === 403) msg = body.message || '该账号已被停用，请联系维护者。';
        else if (res.status === 401) msg = body.message || '账号或密码不正确。';
      } catch {}
      errEl.textContent = msg;
      errEl.hidden = false;
      return;
    }
    window.location.replace(resolveNextUrl());
  } catch {
    errEl.textContent = '无法连接 Hub 服务，请检查服务是否已启动。';
    errEl.hidden = false;
  } finally {
    btn.disabled = false;
    btn.textContent = '登录工作台';
  }
});

node('token-login-form')?.addEventListener('submit', async event => {
  event.preventDefault();
  const token = node('token-input').value.trim();
  const errEl = node('token-error');
  const btn = node('token-submit');
  errEl.hidden = true;
  if (!token) return;
  btn.disabled = true;
  btn.textContent = '验证中...';

  try {
    const res = await fetch('/api/v1/status', {
      headers: { Authorization: `Bearer ${token}` },
      cache: 'no-store',
    });
    if (!res.ok) {
      errEl.textContent = res.status === 403 ? '该 Token 缺少 knowledge:read 权限。' : 'API Token 无效或已过期。';
      errEl.hidden = false;
      return;
    }
    try { sessionStorage.setItem('apex_hub_temp_token', token); } catch {}
    window.location.replace(resolveNextUrl());
  } catch {
    errEl.textContent = '验证失败，请检查服务状态。';
    errEl.hidden = false;
  } finally {
    btn.disabled = false;
    btn.textContent = '验证并进入工作台';
  }
});
