const themeButton = document.getElementById('theme-toggle');
const passwordButton = document.getElementById('pw-toggle');

function updateThemeLabel() {
  const dark = document.documentElement.dataset.theme === 'dark';
  const label = dark ? '切换浅色外观' : '切换深色外观';
  themeButton.title = label;
  themeButton.setAttribute('aria-label', label);
}

updateThemeLabel();
themeButton.addEventListener('click', () => {
  const root = document.documentElement;
  root.dataset.theme = root.dataset.theme === 'dark' ? 'light' : 'dark';
  updateThemeLabel();
  try {
    localStorage.setItem('apex-theme', root.dataset.theme);
  } catch {
    // Keep the current appearance even if browser storage is unavailable.
  }
});

passwordButton.addEventListener('click', () => {
  const input = document.getElementById(passwordButton.getAttribute('aria-controls'));
  const showing = input.type === 'text';
  input.type = showing ? 'password' : 'text';
  passwordButton.setAttribute('aria-label', showing ? '显示密码' : '隐藏密码');
});

const banner = document.querySelector('.alert-banner');

export function setError(fallback = '', data = null) {
  const detail = data?.message || data?.detail || data?.error?.message;
  const message = typeof detail === 'string' && detail.trim() ? detail : fallback;
  banner.textContent = message;
  banner.hidden = !message;
}
