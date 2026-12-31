import { apiFetch, byId, clear, el, fmtRole, state } from './api.js?v=32';
import { initHome, renderHome, loadOverview } from './home.js?v=32';
import { initWelcome, renderWelcome, openFeed } from './welcome.js?v=32';
import { initWelcomeClock } from './welcome-clock.js?v=32';
import { initProfile } from './modals.js?v=32';
import { renderLibrary } from './kb.js?v=32';
import { renderCompute } from './ledger.js?v=32';
import { bootBatches, refreshBatches } from './batches.js?v=32';
import { renderSettings } from './settings.js?v=32';

const THEME_KEY = 'apex-theme';
const VIEW_TITLES = {
  welcome: '首页',
  home: '战队总览',
  kb: '知识与探针',
  compute: '提测与配额',
  settings: '设置与审计',
};
const views = Object.keys(VIEW_TITLES);
let preferredTheme =
  document.documentElement.dataset.preferredTheme || document.documentElement.dataset.theme;
let clock;
let lastView;
let request = 0;

function applyTheme(theme) {
  const mode = theme === 'dark' ? 'dark' : 'light';
  document.documentElement.dataset.theme = mode;
  byId('theme-label').textContent = mode === 'dark' ? '浅色外观' : '深色外观';
  byId('btn-theme').title = byId('theme-label').textContent;
}

// Store only a validated route, never any conversation, evidence or draft.
function rememberView(target) {
  const ws = state.activeWorkspace;
  const key = `apex-last-view:${state.me.user.user_id}:${ws?.space_id}:${ws?.team_id}:${state.batch.batch_id}`;
  if (target !== 'welcome') {
    lastView = target;
    try {
      localStorage.setItem(key, target);
    } catch {
      /* session memory only */
    }
    return;
  }
  if (!lastView) {
    try {
      lastView = localStorage.getItem(key);
    } catch {
      /* first visit */
    }
  }
  const known = views.includes(lastView) && lastView !== 'welcome';
  const resume = byId('aw-resume');
  const label = state.batch.read_only ? '继续上次复盘' : '继续上次工作';
  resume.querySelector('span').textContent = known ? label : '进入战队总览';
  resume.title = known ? label + ' · ' + VIEW_TITLES[lastView] : '进入战队总览';
  resume.onclick = () => activateView(known ? lastView : 'home');
}

async function bootSession() {
  const me = await apiFetch('/api/v1/auth/me');
  if (!me?.authenticated) {
    window.location.replace('/login');
    return false;
  }
  state.me = me;
  const workspaces = Array.isArray(me.workspaces) ? me.workspaces : [];
  const activeWs = me.active_workspace || workspaces[0] || null;
  state.activeWorkspace = activeWs;
  state.isCaptain = activeWs?.role === 'maintainer';

  const teamLabel = (ws) => ws?.team_name || ws?.team_slug || '当前战队';
  const staticTeam = byId('team-name-static');
  const switcher = byId('team-switcher');
  if (workspaces.length <= 1) {
    staticTeam.textContent = teamLabel(activeWs);
    staticTeam.hidden = false;
    switcher.hidden = true;
  } else {
    staticTeam.hidden = true;
    clear(switcher);
    for (const ws of workspaces) {
      const opt = el('option', '', teamLabel(ws));
      opt.value = `${ws.space_id}::${ws.team_id}`;
      if (
        activeWs &&
        String(ws.space_id) === String(activeWs.space_id) &&
        String(ws.team_id) === String(activeWs.team_id)
      ) {
        opt.selected = true;
      }
      switcher.appendChild(opt);
    }
    switcher.hidden = false;
  }

  const displayName = me.user?.display_name || me.user?.username || '成员';
  byId('aw-name').textContent = displayName;
  byId('aw-name').title = displayName;
  byId('aw-team').textContent = teamLabel(activeWs);
  byId('user-avatar').textContent = displayName.slice(0, 1).toUpperCase();
  byId('user-name').textContent = displayName;
  byId('btn-open-profile').title = displayName + ' · ' + fmtRole(activeWs?.role);
  staticTeam.title = teamLabel(activeWs);
  switcher.title = teamLabel(activeWs);
  byId('user-role-badge').textContent = fmtRole(activeWs?.role);
  return true;
}

function reportError(error) {
  const banner = byId('page-error');
  banner.querySelector('span').textContent =
    error.data?.code === 'UNBOUND_OR_EXPIRED'
      ? '当前账号尚未获得材料授权，或授权已到期。请联系部署方为此战队绑定账号后重新加载。'
      : error.message;
  banner.hidden = false;
}

async function activateView(name, opts = {}) {
  const target = views.includes(name) ? name : 'welcome';
  const id = ++request;
  if (target !== state.activeView) {
    for (const overlay of document.querySelectorAll('.overlay:not([hidden])')) {
      overlay.querySelector('[id^="btn-close-"]')?.click();
    }
  }
  state.activeView = target;
  rememberView(target);
  history.replaceState(history.state, '', '#' + target);
  for (const view of views) {
    const active = view === target;
    const button = byId('nav-' + view);
    button.setAttribute('aria-selected', String(active));
    button.classList.toggle('active', active);
    byId('view-' + view).hidden = !active;
  }
  document.querySelector('.stage').dataset.page = target;
  document.querySelector('.topbar').hidden = ['welcome', 'home'].includes(target);
  document.title = VIEW_TITLES[target] + ' · Ascend Apex';
  byId('stage-title').textContent = VIEW_TITLES[target];
  byId('stage-summary').textContent =
    {
      kb: '按算子、硬件机制和踩坑禁区检索实测结论。',
      compute: '各批次共用每日配额和 910B 卡池，提测流水按批次查看。',
      settings: state.batch.read_only
        ? '查看成员权限、赛事策略和源码访问记录。'
        : '管理成员权限、赛事策略和源码访问记录。',
    }[target] || '';
  byId('page-error').hidden = true;
  byId('btn-open-onboard').hidden = target === 'settings' || state.batch.read_only;
  if (target === 'welcome') clock.start(opts.refresh);
  else {
    clock.stop();
    applyTheme(preferredTheme);
  }
  const fresh = () => id === request;
  try {
    if (!(await loadOverview(fresh)) || !fresh()) return;
    byId('sse-dot').className = '';
    byId('sse-label').textContent = '已同步';
    renderHome();
    if (target === 'welcome') renderWelcome();
    if (target === 'kb') renderLibrary();
    if (target === 'compute') renderCompute();
    if (target === 'settings') renderSettings(opts.settingsTab);
  } catch (error) {
    if (!fresh()) return;
    byId('sse-dot').className = 'red';
    byId('sse-label').textContent = '同步失败';
    if (error.status === 403 && state.overview) return location.reload();
    reportError(error);
  }
}

async function init() {
  applyTheme(document.documentElement.dataset.theme);
  clock = initWelcomeClock(applyTheme);
  byId('retry-page').onclick = () => location.reload();
  if (!(await bootSession())) return;
  initOverlays();
  initProfile(bootSession);
  initHome(activateView);
  initWelcome(activateView);
  byId('team-switcher').onchange = async (event) => {
    const [space_id, team_id] = event.target.value.split('::');
    ++request;
    clock.stop();
    document.querySelector('.shell').inert = true;
    try {
      await apiFetch('/api/v1/auth/switch-workspace', {
        method: 'POST',
        body: JSON.stringify({ space_id, team_id }),
      });
    } catch (error) {
      window.alert(error.message);
    } finally {
      location.reload();
    }
  };
  const settingsTab = await bootBatches();
  byId('btn-theme').onclick = () => {
    if (state.activeView === 'welcome') return clock.toggle();
    preferredTheme = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    applyTheme(preferredTheme);
    try {
      localStorage.setItem(THEME_KEY, preferredTheme);
    } catch {
      /* session only */
    }
  };
  for (const item of document.querySelectorAll('.navitem')) {
    item.onclick = () => activateView(item.dataset.view);
  }
  document.querySelector('.logotype').onclick = (event) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey) return;
    event.preventDefault();
    activateView('welcome');
  };
  window.onhashchange = () => activateView(location.hash.slice(1));
  for (const id of ['btn-open-onboard', 'home-onboard']) {
    byId(id).onclick = () => activateView('settings', { settingsTab: 'connect' });
  }
  byId('btn-events').onclick = openFeed;
  byId('btn-global-refresh').onclick = async (event) => {
    const btn = event.currentTarget;
    btn.disabled = true;
    try {
      if (await refreshBatches()) await activateView(state.activeView, { refresh: true });
    } catch (error) {
      reportError(error);
    } finally {
      btn.disabled = false;
    }
  };
  await activateView(location.hash.slice(1), { settingsTab });
  const autoRefresh = () => {
    if (
      !['welcome', 'home'].includes(state.activeView) ||
      document.hidden ||
      document.querySelector('.overlay:not([hidden])') ||
      document.activeElement.matches('input,select,textarea')
    )
      return;
    activateView(state.activeView);
  };
  setInterval(autoRefresh, 45_000);
  document.addEventListener('visibilitychange', autoRefresh);
}
function initOverlays() {
  const overlays = Array.from(document.querySelectorAll('.overlay'));
  const trigger = new WeakMap();
  const top = () => overlays.findLast((node) => !node.hidden && node.getClientRects().length);
  const focusable = (dialog) =>
    Array.from(
      dialog.querySelectorAll('button, [href], input, select, textarea, [tabindex="0"]'),
    ).filter((el) => !el.disabled && el.getClientRects().length);

  const observer = new MutationObserver((changes) => {
    for (const { target } of changes) {
      if (!target.hidden) {
        trigger.set(target, document.activeElement);
        if (!target.contains(document.activeElement))
          focusable(target)[0]?.focus({ preventScroll: true });
      } else {
        const prev = trigger.get(target);
        if (prev && (!top() || top().contains(prev))) prev.focus({ preventScroll: true });
      }
    }
  });
  for (const dialog of overlays)
    observer.observe(dialog, { attributes: true, attributeFilter: ['hidden'] });
  document.addEventListener('keydown', (event) => {
    const dialog = top();
    if (!dialog || event.defaultPrevented) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      const cancel = dialog.querySelector('[id^="btn-close-"]');
      if (cancel) cancel.click();
    } else if (event.key === 'Tab') {
      const options = focusable(dialog);
      const last = options.at(-1);
      if (event.shiftKey && document.activeElement === options[0]) {
        event.preventDefault();
        last?.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        options[0]?.focus();
      }
    }
  });
}

init().catch((err) => {
  if (err.message !== 'UNAUTHENTICATED') reportError(err);
});
