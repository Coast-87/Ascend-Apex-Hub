// Run before paint on all three entry points, including deep links.
(() => {
  try {
    const saved = localStorage.getItem('apex-theme')
      || localStorage.getItem('apex-platform-theme')
      || localStorage.getItem('apex-hub-theme-v2');
    document.documentElement.dataset.theme = saved === 'dark' ? 'dark' : 'light';
  } catch {
    document.documentElement.dataset.theme = 'light';
  }
  const root = document.documentElement;
  root.dataset.preferredTheme = root.dataset.theme;
  if (location.pathname === '/manage' && (!location.hash || location.hash === '#welcome')) {
    const hour = (new Date().getUTCHours() + 8) % 24;
    root.dataset.theme = hour >= 6 && hour < 18 ? 'light' : 'dark';
  }
})();
