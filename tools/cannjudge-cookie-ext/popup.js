const BASE_URL = 'https://cannjudge.cn';
const LOGIN_URL = `${BASE_URL}/auth/login`;
const DEFAULT_PORT = 18765;
const STORAGE_KEY = 'cannjudge_ext_config_v1';
const NATIVE_HOST_NAME = 'com.ascend_apex.cannjudge_receiver';

const el = (id) => document.getElementById(id);

let currentCookies = [];
let hasAuthCookie = false;
let currentAuthStorage = {};
let lastDiagText = '';
let receiverSlots = null;
let receiverOnline = false;

function selectedSlot() {
  const checked = document.querySelector('input[name="slot"]:checked');
  return checked ? checked.value : 'main';
}

function slotDisplayName(slot) {
  return slot === 'probe' ? '探针号（probe）' : '主号（main）';
}

function normalizedPort() {
  const raw = Number.parseInt(el('input-port').value, 10);
  if (!Number.isInteger(raw) || raw < 1 || raw > 65535) return DEFAULT_PORT;
  return raw;
}

function receiverBaseUrl() {
  return `http://127.0.0.1:${normalizedPort()}`;
}

function formatBeijingTime(unixSec) {
  if (!unixSec || !Number.isFinite(unixSec)) return '会话期（无固定过期时间）';
  const dt = new Date(unixSec * 1000);
  const fmt = new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
  return `${fmt.format(dt)} 北京时间`;
}

function formatRemaining(unixSec) {
  if (!unixSec || !Number.isFinite(unixSec)) return '';
  const diffMin = Math.round((unixSec * 1000 - Date.now()) / 60000);
  if (diffMin <= 0) return '已过期';
  if (diffMin < 60) return `剩约 ${diffMin} 分钟`;
  if (diffMin < 48 * 60) {
    const h = Math.floor(diffMin / 60);
    const m = diffMin % 60;
    return m === 0 ? `剩约 ${h} 小时` : `剩约 ${h} 小时 ${m} 分钟`;
  }
  const days = Math.floor(diffMin / (24 * 60));
  const hrs = Math.floor((diffMin % (24 * 60)) / 60);
  return hrs === 0 ? `剩约 ${days} 天` : `剩约 ${days} 天 ${hrs} 小时`;
}

function showToast(text, kind) {
  const box = el('toast');
  box.textContent = text;
  box.className = `toast is-${kind}`;
}

function hideToast() {
  el('toast').className = 'toast hidden';
}

function setHero(dotKind, title, subtitle) {
  el('hero-dot').className = dotKind ? `status-dot is-${dotKind}` : 'status-dot';
  el('hero-title').textContent = title;
  el('hero-subtitle').textContent = subtitle;
}

function setReceiverPill(kind, text) {
  el('receiver-pill').className = `pill pill-${kind}`;
  el('receiver-pill-text').textContent = text;
}

function setSettingsOpen(open) {
  el('settings-panel').classList.toggle('hidden', !open);
  el('btn-toggle-settings').setAttribute('aria-expanded', String(open));
}

function updatePushLabelAndState() {
  const slot = selectedSlot();
  const uid = el('input-uid').value.trim();
  const hasAny = currentCookies.length > 0 || Object.keys(currentAuthStorage).length > 0;
  el('btn-export').disabled = !hasAny;
  el('btn-push').textContent = `推送到${slotDisplayName(slot)}`;
  el('btn-push').disabled = !(hasAny && uid.length > 0);
}

function renderSlotHint() {
  const hint = el('slot-hint');
  if (!receiverSlots) {
    hint.textContent = receiverOnline
      ? '填入配对口令后可查看本机槽位当前状态'
      : '启动接收器后可自动同步到本地会话文件';
    return;
  }
  const info = receiverSlots[selectedSlot()];
  if (!info || !info.exists) {
    hint.textContent = '当前槽位尚无会话文件，推送后自动创建';
    return;
  }
  const expSec = info.expires_at ? Date.parse(info.expires_at) / 1000 : null;
  const rem = expSec ? formatRemaining(expSec) : '未知';
  hint.textContent = `当前文件：${info.user_id_masked || '****'} · ${rem}`;
}

function cookieToRecord(c) {
  const domain = c.domain || '';
  const expires = typeof c.expirationDate === 'number' && c.expirationDate > 0
    ? Math.floor(c.expirationDate)
    : null;
  return {
    version: 0,
    name: c.name,
    value: c.value,
    port: null,
    port_specified: false,
    domain,
    domain_specified: true,
    domain_initial_dot: domain.startsWith('.'),
    path: c.path || '/',
    path_specified: true,
    secure: Boolean(c.secure),
    expires,
    discard: expires === null,
    comment: null,
    comment_url: null,
    rest: {},
    rfc2109: false,
  };
}

function buildSessionPayload() {
  const doc = {
    version: 1,
    base_url: BASE_URL,
    user_id: el('input-uid').value.trim(),
    logged_in_at: Date.now() / 1000,
    cookies: currentCookies.map(cookieToRecord),
  };
  if (Object.keys(currentAuthStorage).length > 0) {
    doc.auth_storage = currentAuthStorage;
  }
  return doc;
}

async function saveConfig() {
  await chrome.storage.local.set({
    [STORAGE_KEY]: {
      port: normalizedPort(),
      token: el('input-token').value.trim(),
      slot: selectedSlot(),
    },
  });
}

async function loadConfig() {
  const data = await chrome.storage.local.get(STORAGE_KEY);
  const cfg = data[STORAGE_KEY] || {};
  el('input-port').value = cfg.port || DEFAULT_PORT;
  el('input-token').value = cfg.token || '';
  const slot = cfg.slot === 'probe' ? 'probe' : 'main';
  const radio = document.querySelector(`input[name="slot"][value="${slot}"]`);
  if (radio) radio.checked = true;
}

async function readPageStateFromOpenTab() {
  const empty = {
    tabFound: false,
    userId: '',
    localKeys: [],
    sessionKeys: [],
    authStorage: {},
  };
  try {
    const tabs = await chrome.tabs.query({
      url: [`${BASE_URL}/*`, 'https://*.cannjudge.cn/*'],
    });
    for (const tab of tabs) {
      if (!tab.id) continue;
      try {
        const res = await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          func: () => {
            const tokenKeyRe = /(token|auth|jwt|session|credential|access)/i;
            const collectKeys = (store) => {
              const keys = [];
              try {
                for (let i = 0; i < store.length; i += 1) {
                  const k = store.key(i);
                  if (k) keys.push(k);
                }
              } catch {
                // Ignore storage errors.
              }
              return keys.sort();
            };

            let userId = '';
            const authStorage = {};
            const localKeys = collectKeys(localStorage);
            const sessionKeys = collectKeys(sessionStorage);

            try {
              const rawUser = localStorage.getItem('cannjudge_user');
              if (rawUser) {
                const obj = JSON.parse(rawUser);
                userId = String(obj._id || obj.id || obj.userId || '').trim();
              }
            } catch {
              // Ignore parse errors.
            }
            if (!userId) {
              for (const k of localKeys) {
                if (!/user/i.test(k)) continue;
                try {
                  const obj = JSON.parse(localStorage.getItem(k) || 'null');
                  if (obj && typeof obj === 'object') {
                    const candidate = String(obj._id || obj.id || obj.userId || '').trim();
                    if (candidate) {
                      userId = candidate;
                      break;
                    }
                  }
                } catch {
                  // Ignore non-JSON user keys.
                }
              }
            }

            for (const [scope, store, keys] of [
              ['localStorage', localStorage, localKeys],
              ['sessionStorage', sessionStorage, sessionKeys],
            ]) {
              for (const k of keys) {
                if (!tokenKeyRe.test(k)) continue;
                try {
                  const val = store.getItem(k);
                  if (val && val.length > 0 && val.length <= 16384) {
                    authStorage[`${scope}:${k}`] = val;
                  }
                } catch {
                  // Ignore storage errors.
                }
              }
            }

            return {
              tabFound: true,
              userId,
              localKeys: localKeys.map((k) => `${k}(${(localStorage.getItem(k) || '').length})`),
              sessionKeys: sessionKeys.map((k) => `${k}(${(sessionStorage.getItem(k) || '').length})`),
              authStorage,
            };
          },
        });
        if (res?.[0]?.result) return res[0].result;
      } catch {
        // Ignore restricted tabs.
      }
    }
  } catch {
    // Ignore tab query errors.
  }
  return empty;
}

async function fetchAllCannjudgeCookies() {
  const queries = [
    chrome.cookies.getAll({ domain: 'cannjudge.cn' }),
    chrome.cookies.getAll({ url: `${BASE_URL}/` }),
    chrome.cookies.getAll({ url: `${BASE_URL}/api` }),
  ];
  const results = await Promise.all(queries.map((p) => p.catch(() => [])));
  const seen = new Set();
  const merged = [];
  for (const list of results) {
    for (const c of list) {
      if (!c || !c.domain) continue;
      if (c.domain !== 'cannjudge.cn' && !c.domain.endsWith('.cannjudge.cn')) continue;
      const key = `${c.domain}\t${c.path || '/'}\t${c.name}`;
      if (seen.has(key)) continue;
      seen.add(key);
      merged.push(c);
    }
  }
  return merged;
}

async function captureCookies() {
  hideToast();
  const refreshBtn = el('btn-refresh');
  refreshBtn.classList.add('is-spinning');
  try {
    currentCookies = await fetchAllCannjudgeCookies();
    const auth = currentCookies.find((c) => c.name === 'cannjudge_auth' && c.value);
    hasAuthCookie = Boolean(auth);

    const pageState = await readPageStateFromOpenTab();
    currentAuthStorage = pageState.authStorage || {};
    const authStorageKeys = Object.keys(currentAuthStorage);

    const cookieNames = currentCookies.map(
      (c) => `${c.name}@${c.path || '/'}(${(c.value || '').length})`,
    );
    lastDiagText = [
      `cookies(${cookieNames.length}): ${cookieNames.join(', ') || '(无)'}`,
      `localStorage(${pageState.localKeys.length}): ${pageState.localKeys.join(', ') || (pageState.tabFound ? '(无)' : '(未打开 cannjudge.cn 标签页)')}`,
      `sessionStorage(${pageState.sessionKeys.length}): ${pageState.sessionKeys.join(', ') || (pageState.tabFound ? '(无)' : '(未打开 cannjudge.cn 标签页)')}`,
      `captured_auth_storage: ${authStorageKeys.join(', ') || '(无)'}`,
    ].join('\n');
    el('diag-pre').textContent = lastDiagText;
    el('diag-summary').textContent = `明细：${currentCookies.length} 个 Cookie · ${authStorageKeys.length} 个 Token 键`;

    if (pageState.userId) {
      el('input-uid').value = pageState.userId;
    }

    if (auth) {
      const expSec = auth.expirationDate;
      const expired = typeof expSec === 'number' && expSec * 1000 <= Date.now();
      const rem = formatRemaining(expSec);
      const expLabel = formatBeijingTime(expSec);
      if (expired) {
        setHero('err', 'cannjudge_auth 已过期', `${expLabel} · 请重新登录`);
      } else if (!el('input-uid').value.trim()) {
        setHero('warn', '已捕获 Cookie，缺 User ID', `请打开 cannjudge.cn 页面或手动填写`);
      } else {
        setHero('ok', `已捕获 · ${rem || '有效'}`, `到期：${expLabel} · 长度 ${auth.value.length}`);
      }
    } else if (currentCookies.length > 0 || authStorageKeys.length > 0) {
      setHero(
        'warn',
        '未见 cannjudge_auth',
        `已抓到 ${currentCookies.length} 个 Cookie / ${authStorageKeys.length} 个 Token 键，可推送或查看明细`,
      );
    } else {
      setHero('warn', '未抓到登录态', '请打开 cannjudge.cn 完成登录后点刷新');
    }
  } catch (err) {
    currentCookies = [];
    currentAuthStorage = {};
    hasAuthCookie = false;
    setHero('err', '读取登录态失败', String(err?.message || err));
  } finally {
    refreshBtn.classList.remove('is-spinning');
    updatePushLabelAndState();
  }
}

async function checkReceiver() {
  receiverSlots = null;
  receiverOnline = false;
  setReceiverPill('muted', '检测中');
  const token = el('input-token').value.trim();
  const headers = token ? { Authorization: `Bearer ${token}` } : {};
  try {
    const resp = await fetch(`${receiverBaseUrl()}/health`, {
      method: 'GET',
      headers,
      cache: 'no-store',
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    receiverOnline = true;
    el('autostart-bar').classList.add('hidden');
    if (data.slots) {
      receiverSlots = data.slots;
      setReceiverPill('ok', '已连接');
    } else if (token) {
      setReceiverPill('err', '口令无效');
      setSettingsOpen(true);
    } else {
      setReceiverPill('muted', '待配口令');
      el('autostart-label').textContent = '接收器在线，尚未填入配对口令';
      el('btn-start-receiver').textContent = '自动获取口令';
      el('autostart-bar').classList.remove('hidden');
    }
  } catch {
    setReceiverPill('err', '未启动');
    el('autostart-label').textContent = '本地接收器未启动';
    el('btn-start-receiver').textContent = '启动接收器';
    el('autostart-bar').classList.remove('hidden');
  }
  renderSlotHint();
}

function sendNative(payload) {
  return new Promise((resolve, reject) => {
    if (!chrome.runtime?.sendNativeMessage) {
      reject(new Error('当前扩展未启用 nativeMessaging 权限，请在 chrome://extensions 重载扩展'));
      return;
    }
    chrome.runtime.sendNativeMessage(NATIVE_HOST_NAME, payload, (resp) => {
      const err = chrome.runtime.lastError;
      if (err) {
        reject(new Error(err.message));
        return;
      }
      resolve(resp || {});
    });
  });
}

async function startReceiverViaNativeHost() {
  hideToast();
  const btn = el('btn-start-receiver');
  btn.disabled = true;
  const oldLabel = btn.textContent;
  btn.textContent = '正在启动…';
  try {
    const resp = await sendNative({ action: 'start', port: normalizedPort() });
    if (!resp.ok) {
      throw new Error(resp.error || '启动失败');
    }
    if (resp.token) {
      el('input-token').value = resp.token;
      await saveConfig();
    }
    await checkReceiver();
    showToast(
      resp.state === 'already_running'
        ? '接收器已在运行，已自动同步配对口令。'
        : '接收器已启动，并已自动填入配对口令。',
      'ok',
    );
  } catch (err) {
    const msg = String(err?.message || err);
    if (/not found|forbidden|native messaging host/i.test(msg)) {
      setSettingsOpen(true);
      showToast('尚未安装自动启动组件：请展开下方「连接设置」复制安装命令执行一次。', 'err');
    } else {
      showToast(`启动失败：${msg}`, 'err');
    }
  } finally {
    btn.disabled = false;
    btn.textContent = oldLabel;
  }
}

async function pushToReceiver() {
  hideToast();
  const token = el('input-token').value.trim();
  const uid = el('input-uid').value.trim();
  const slot = selectedSlot();

  if (currentCookies.length === 0 && Object.keys(currentAuthStorage).length === 0) {
    showToast('没有可推送的 Cookie 或 Token 键，请先登录后刷新。', 'err');
    return;
  }
  if (!uid) {
    showToast('缺少 User ID，请打开 cannjudge.cn 标签页或手动填写。', 'err');
    return;
  }
  if (!token) {
    setSettingsOpen(true);
    showToast('缺少配对口令：可点「启动接收器」自动获取，或在设置中手动粘贴。', 'err');
    return;
  }

  await saveConfig();
  const btn = el('btn-push');
  btn.disabled = true;
  btn.textContent = '正在推送…';
  try {
    const payload = {
      slot,
      base_url: BASE_URL,
      user_id: uid,
      cookies: currentCookies.map(cookieToRecord),
    };
    if (Object.keys(currentAuthStorage).length > 0) {
      payload.auth_storage = currentAuthStorage;
    }
    const resp = await fetch(`${receiverBaseUrl()}/v1/session`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${token}`,
      },
      body: JSON.stringify(payload),
    });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(body.error || `接收器返回 HTTP ${resp.status}`);
    }
    const expSec = body.expires_at ? Date.parse(body.expires_at) / 1000 : null;
    const tail = expSec ? ` · ${formatRemaining(expSec)}` : '';
    const warn = body.warning ? `（注意：${body.warning}）` : '';
    showToast(`已更新${slotDisplayName(body.slot)} · ${body.user_id_masked}${tail}${warn}`, 'ok');
    await checkReceiver();
  } catch (err) {
    showToast(`推送失败：${err?.message || err}`, 'err');
  } finally {
    updatePushLabelAndState();
  }
}

function exportJson() {
  const slot = selectedSlot();
  const payload = buildSessionPayload();
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = slot === 'probe' ? 'probe_session.json' : 'session.json';
  a.click();
  URL.revokeObjectURL(url);
  showToast(`已导出 ${a.download}，请放入提测端配置路径并执行 chmod 600。`, 'ok');
}

function installCommand() {
  const id = chrome.runtime?.id || '<扩展ID>';
  return `python3 tools/cannjudge-cookie-ext/install_native_host.py --extension-id ${id}`;
}

document.addEventListener('DOMContentLoaded', async () => {
  await loadConfig();
  el('ext-id-text').textContent = chrome.runtime?.id || '未知';
  updatePushLabelAndState();
  await Promise.all([captureCookies(), checkReceiver()]);

  el('btn-refresh').addEventListener('click', captureCookies);
  el('btn-start-receiver').addEventListener('click', startReceiverViaNativeHost);
  el('btn-login').addEventListener('click', () => chrome.tabs.create({ url: LOGIN_URL }));
  el('btn-push').addEventListener('click', pushToReceiver);
  el('btn-export').addEventListener('click', exportJson);
  el('input-uid').addEventListener('input', updatePushLabelAndState);

  el('btn-toggle-settings').addEventListener('click', () => {
    const isHidden = el('settings-panel').classList.contains('hidden');
    setSettingsOpen(isHidden);
  });

  el('btn-eye').addEventListener('click', () => {
    const inp = el('input-token');
    inp.type = inp.type === 'password' ? 'text' : 'password';
  });

  el('btn-copy-diag').addEventListener('click', async (ev) => {
    ev.preventDefault();
    ev.stopPropagation();
    if (!lastDiagText) return;
    try {
      await navigator.clipboard.writeText(lastDiagText);
      showToast('已复制无明文诊断（仅含键名与长度）。', 'ok');
    } catch {
      showToast('复制失败，请展开明细手动复制。', 'err');
    }
  });

  el('btn-copy-install').addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(installCommand());
      showToast('已复制安装命令（如需指定 .secrets 路径，追加 --main-path / --probe-path）。', 'ok');
    } catch {
      showToast('复制失败，请参考 README.md 手动运行。', 'err');
    }
  });

  el('input-port').addEventListener('change', async () => {
    await saveConfig();
    await checkReceiver();
  });
  el('input-token').addEventListener('change', async () => {
    await saveConfig();
    await checkReceiver();
  });
  document.querySelectorAll('input[name="slot"]').forEach((radio) => {
    radio.addEventListener('change', async () => {
      await saveConfig();
      updatePushLabelAndState();
      renderSlotHint();
    });
  });
});
