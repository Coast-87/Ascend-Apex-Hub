/* Ascend Apex Smart Workbench v3 Entrypoint: Auth Boot, View Routing, Theme & Live SSE */

import {
  apiFetch,
  byId,
  clear,
  el,
  fmtRole,
  resetWorkspaceState,
  showToast,
  state,
} from './api.js?v=13';
import { initAi, loadAiRail, loadAiView, stopAiPoll } from './ai.js?v=13';
import { initCompute, loadComputeView } from './compute.js?v=13';
import { initHome, loadHomeView, openHomeEvents } from './home.js?v=13';
import { initWelcome, loadWelcome, resetWelcome } from './welcome.js?v=13';
import { initWelcomeClock } from './welcome-clock.js?v=13';
import { initKb, loadKbView } from './kb.js?v=13';
import { initModals } from './modals.js?v=13';
import { initSettings, loadSettingsView } from './settings.js?v=13';

const THEME_KEY = 'apex-theme';
const VIEW_TITLES = {
  welcome: '首页',
  home: '战队总览',
  ai: 'AI 指挥台',
  kb: '知识库',
  compute: '算力与流水',
  settings: '设置与成员',
};
const views = Object.keys(VIEW_TITLES);
let preferredTheme =
  document.documentElement.dataset.preferredTheme || document.documentElement.dataset.theme;
let clock;
let lastView;

const VIEW_SUMMARIES = {
  ai: '按算子追踪工单、探针和团队约定。',
  kb: '查阅已生效的规则，复核候选知识和实验依据。',
  compute: '查看节点状态、提测配额和实验结果。',
  settings: '管理战队成员、冲榜策略和接入权限。',
};

let sseSource = null;
let sseRefreshTimer = null;
let ssePendingRefresh = false;
let sseHasOpened = false;
let welcomeRefreshTimer;

function applyTheme(theme) {
  const mode = theme === 'dark' ? 'dark' : 'light';
  document.documentElement.dataset.theme = mode;
  byId('theme-label').textContent = mode === 'dark' ? '浅色外观' : '深色外观';
  byId('btn-theme').title = byId('theme-label').textContent;
}

// Store only a validated route, never any conversation, evidence or draft.
function rememberView(target) {
  const ws = state.activeWorkspace;
  const key = `apex-last-view:${state.me.user.user_id}:${ws?.space_id}:${ws?.team_id}`;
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
  resume.querySelector('span').textContent = known ? '继续上次工作' : '进入战队总览';
  resume.title = known ? '继续上次工作 · ' + VIEW_TITLES[lastView] : '进入战队总览';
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

  for (const id of ['btn-home-sync-board', 'btn-dr-sync-board']) {
    byId(id).hidden = activeWs?.role === 'reader';
  }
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

function resolveInitialView() {
  const hash = (window.location.hash || '').replace(/^#/, '').toLowerCase();
  if (hash === 'commander' || hash === 'ai') return 'ai';
  if (hash === 'team' || hash === 'kb') return 'kb';
  if (hash === 'compute') return 'compute';
  if (hash === 'settings' || hash === 'members') return 'settings';
  return hash === 'home' ? 'home' : 'welcome';
}

let overviewLoad;
function ensureOverview() {
  if (!overviewLoad) {
    const request = loadHomeView().finally(() => {
      if (overviewLoad === request) overviewLoad = null;
    });
    overviewLoad = request;
  }
  return overviewLoad;
}

async function activateView(viewName, opts = {}) {
  if (!state.me) return;
  const target = views.includes(viewName) ? viewName : 'welcome';
  if (target !== state.activeView) {
    for (const overlay of document.querySelectorAll('.overlay:not([hidden])')) {
      const dismiss = overlay.querySelector('[id^="btn-close-"], #btn-confirm-cancel');
      if (dismiss) dismiss.click();
      else overlay.hidden = true;
    }
  }
  if (target !== 'ai') stopAiPoll();
  clearTimeout(welcomeRefreshTimer);
  state.activeView = target;
  rememberView(target);
  window.history.replaceState(null, '', `#${target}`);

  document.querySelectorAll('.navitem[data-view]').forEach((btn) => {
    const isAct = btn.dataset.view === target;
    btn.classList.toggle('active', isAct);
    if (btn.getAttribute('role') === 'tab') {
      btn.setAttribute('aria-selected', isAct ? 'true' : 'false');
    }
  });
  for (const name of views) {
    byId(`view-${name}`).hidden = name !== target;
  }

  document.querySelector('.stage').dataset.page = target;
  document.querySelector('.topbar').hidden = target === 'home' || target === 'welcome';
  byId('stage-title').textContent = VIEW_TITLES[target];
  byId('stage-summary').textContent = VIEW_SUMMARIES[target] || '';
  document.title = VIEW_TITLES[target] + ' · Ascend Apex';
  byId('page-error').hidden = true;

  try {
    if (target === 'welcome') {
      clock.start(opts.refresh);
      // A heartbeat or a pending approval can expire without an activity event.
      welcomeRefreshTimer = setTimeout(scheduleLiveRefresh, 90_000);
      await loadWelcome(ensureOverview);
      return;
    }
    clock.stop();
    applyTheme(preferredTheme);
    if (target === 'home') {
      await ensureOverview();
      return;
    }
    if (!state.overview) {
      await ensureOverview().catch((err) => showToast(err.message));
      if (target !== state.activeView) return;
    }
    if (target === 'ai') {
      await loadAiView(opts);
    } else if (target === 'kb') {
      await loadKbView(opts);
    } else if (target === 'compute') {
      await loadComputeView({ onJumpAi: jumpToAi, computeTab: opts.computeTab });
    } else if (target === 'settings') {
      await loadSettingsView(opts);
    }
  } catch (err) {
    if (err.message === 'UNAUTHENTICATED' || state.activeView !== target) return;
    if (target === 'home') showToast(err.message);
    else reportError(err);
  }
}

function reportError(err) {
  const banner = byId('page-error');
  banner.querySelector('span').textContent = err.message || '无法加载，请重试';
  banner.hidden = false;
}

function jumpToAi(opSlug, prefillPrompt) {
  byId('op-drawer').hidden = true;
  activateView('ai', { opSlug: opSlug || '', prefillPrompt, chat: true });
}

function setSseState(kind, label) {
  byId('sse-dot').className = kind === 'ok' ? '' : kind === 'err' ? 'red' : 'amber';
  byId('sse-label').textContent = label;
  byId('btn-global-refresh').title = '刷新当前页面 · 实时动态' + label;
}

function isUserEditing() {
  if (document.activeElement === byId('aw-city')) return false;
  const tag = String(document.activeElement?.tagName || '').toUpperCase();
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
}

function scheduleLiveRefresh() {
  if (state.activeView === 'settings') return;
  if (document.hidden || isUserEditing()) {
    ssePendingRefresh = true;
    return;
  }
  ssePendingRefresh = false;
  clearTimeout(sseRefreshTimer);
  sseRefreshTimer = setTimeout(async () => {
    if (state.activeView === 'settings') return;
    if (document.hidden || isUserEditing()) {
      ssePendingRefresh = true;
      return;
    }
    ssePendingRefresh = false;
    const viewEl = byId(`view-${state.activeView}`);
    const savedScrolls = viewEl
      ? Array.from(viewEl.querySelectorAll('.scroll')).map((node) => [node, node.scrollTop])
      : [];
    try {
      if (state.activeView === 'ai') {
        await loadAiRail();
      } else {
        await activateView(state.activeView);
      }
    } catch {
      // keep existing DOM intact on refresh failure
    } finally {
      for (const [node, top] of savedScrolls) {
        if (node && node.isConnected) node.scrollTop = top;
      }
    }
  }, 1000);
}

function connectEventStream() {
  if (sseSource) {
    sseSource.close();
    sseSource = null;
  }
  if (typeof EventSource === 'undefined') return;
  setSseState('wait', '连接中');
  let replayRemaining = 0;
  sseSource = new EventSource('/api/v1/events/stream');
  sseSource.addEventListener('open', () => {
    const isReconnect = sseHasOpened;
    sseHasOpened = true;
    setSseState('ok', '已连接');
    if (isReconnect) scheduleLiveRefresh();
  });
  // The initial history is already visible in the feed. Only notify for live events.
  sseSource.addEventListener('hello', (event) => {
    try {
      replayRemaining = Number(JSON.parse(event.data).recent_count) || 0;
    } catch {
      replayRemaining = 0;
    }
  });
  sseSource.addEventListener('activity', () => {
    if (replayRemaining > 0) {
      replayRemaining -= 1;
      return;
    }
    byId('btn-events').classList.add('unread');
    scheduleLiveRefresh();
  });
  sseSource.addEventListener('error', () => setSseState('wait', '重连中'));
}

async function init() {
  applyTheme(document.documentElement.dataset.theme);
  clock = initWelcomeClock(applyTheme);
  initWelcome(activateView);
  initOverlays();
  byId('btn-events').addEventListener('click', async () => {
    await activateView('home');
    if (state.activeView !== 'home') return;
    byId('btn-events').classList.remove('unread');
    openHomeEvents();
  });
  byId('retry-page').addEventListener('click', () => {
    if (!state.me) window.location.reload();
    else activateView(state.activeView);
  });

  byId('btn-theme').addEventListener('click', () => {
    if (state.activeView === 'welcome') {
      clock.toggle();
      showToast('已切换首页场景，下次早晚交替时自动恢复');
      return;
    }
    applyTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');
    preferredTheme = document.documentElement.dataset.theme;
    try {
      localStorage.setItem(THEME_KEY, preferredTheme);
    } catch {
      /* session only */
    }
  });

  document.querySelectorAll('.navitem[data-view]').forEach((btn) => {
    btn.addEventListener('click', () => activateView(btn.dataset.view));
  });

  window.addEventListener('hashchange', () => {
    const target = resolveInitialView();
    if (target !== state.activeView) activateView(target);
  });

  byId('btn-global-refresh').addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    if (!state.me) return window.location.reload();
    btn.disabled = true;
    try {
      await activateView(state.activeView, { refresh: true });
    } finally {
      btn.disabled = false;
    }
  });

  document.addEventListener('focusout', () => {
    if (!ssePendingRefresh) return;
    setTimeout(() => {
      if (ssePendingRefresh && !isUserEditing()) {
        scheduleLiveRefresh();
      }
    }, 150);
  });
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && ssePendingRefresh) {
      scheduleLiveRefresh();
    }
  });

  byId('team-switcher').addEventListener('change', async (e) => {
    const [spaceId, teamId] = String(e.target.value || '').split('::');
    if (!spaceId || !teamId) return;
    // Immediately invalidate stale workspace state & late async responses
    clearTimeout(sseRefreshTimer);
    clearTimeout(welcomeRefreshTimer);
    ssePendingRefresh = false;
    stopAiPoll();
    resetWorkspaceState();
    lastView = null;
    clock.stop();
    resetWelcome();
    overviewLoad = null;
    if (sseSource) {
      sseSource.close();
      sseSource = null;
    }
    try {
      await apiFetch('/api/v1/auth/switch-workspace', {
        method: 'POST',
        body: JSON.stringify({ space_id: spaceId, team_id: teamId }),
      });
      window.location.reload();
    } catch (err) {
      showToast(err.message);
      await bootSession().catch(() => {});
      await activateView(state.activeView).catch(() => {});
      connectEventStream();
    }
  });

  initModals({
    onJumpAi: jumpToAi,
    onTaskCreated: () => loadAiRail(),
    onProfileUpdated: bootSession,
  });
  initHome({ onNavigate: activateView, onJumpAi: jumpToAi });
  initAi();
  initKb();
  initCompute({ onJumpAi: jumpToAi });
  initSettings({ onOverviewDirty: loadHomeView });

  const ok = await bootSession();
  if (!ok) return;

  await activateView(resolveInitialView());
  connectEventStream();
}

// The diff and confirmation dialogs may open above the operator drawer.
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
      const cancel = dialog.querySelector('[id^="btn-close-"], #btn-confirm-cancel');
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
