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

const origin = window.location.origin;
if (node('footer-origin')) node('footer-origin').textContent = origin;
if (node('plate-origin')) node('plate-origin').textContent = origin;

// Interactive preview plate tab switcher
for (const tab of document.querySelectorAll('[data-plate-tab]')) {
  tab.addEventListener('click', () => {
    const target = tab.dataset.plateTab;
    for (const other of document.querySelectorAll('[data-plate-tab]')) {
      other.setAttribute('aria-selected', String(other === tab));
    }
    node('plate-panel-skill').hidden = target !== 'skill';
    node('plate-panel-snapshot').hidden = target !== 'snapshot';
  });
}

async function checkHealth() {
  const el = node('home-health');
  const textEl = node('home-health-text');
  const plateLabel = node('plate-health-label');
  try {
    const res = await fetch('/health/ready', { cache: 'no-store' });
    if (res.ok) {
      el.dataset.state = 'ok';
      textEl.textContent = '服务正常';
      if (plateLabel) plateLabel.textContent = '● API / DB 就绪';
    } else {
      el.dataset.state = 'bad';
      textEl.textContent = '服务异常';
      if (plateLabel) plateLabel.textContent = '● 服务异常';
    }
  } catch {
    el.dataset.state = 'bad';
    textEl.textContent = '无法连接';
    if (plateLabel) plateLabel.textContent = '● 无法连接';
  }
}

async function checkSession() {
  try {
    const res = await fetch('/api/v1/auth/me', { credentials: 'same-origin', cache: 'no-store' });
    if (!res.ok) return;
    const me = await res.json();
    if (!me?.authenticated || !me.user) return;

    const navBtn = node('nav-auth-btn');
    navBtn.href = '/manage';
    navBtn.textContent = '进入工作台';

    node('cta-guest').hidden = true;
    node('cta-authed').hidden = false;

    const note = node('home-session-note');
    const ws = me.active_workspace;
    const wsText = ws ? ` · 工作区 ${ws.team_slug} (${ws.space_slug})` : '';
    note.replaceChildren();
    note.append('已登录：');
    const strong = document.createElement('strong');
    strong.textContent = me.user.display_name || me.user.username;
    note.append(strong, wsText);
    note.hidden = false;
  } catch {}
}

checkHealth();
checkSession();
