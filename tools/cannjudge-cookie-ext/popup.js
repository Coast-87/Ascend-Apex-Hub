const BASE_URL = 'https://cannjudge.cn';
const LOGIN_URL = `${BASE_URL}/auth/login`;
const DEFAULT_PORT = 18765;
const STORAGE_KEY = 'cannjudge_ext_config_v1';

const el = (id) => document.getElementById(id);

let currentCookies = [];
let hasAuthCookie = false;
let currentAuthStorage = {};
let lastDiagText = '';
let receiverSlots = null;

function selectedSlot() {
  const checked = document.querySelector('input[name="slot"]:checked');
  return checked ? checked.value : 'main';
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
  const diffMin = Math.round((unixSec * 1000 - Date.now()) / 60000);
  let tail = '';
  if (diffMin <= 0) {
    tail = '（已过期）';
  } else if (diffMin < 60) {
    tail = `（剩约 ${diffMin} 分钟）`;
  } else {
    const h = Math.floor(diffMin / 60);
    const m = diffMin % 60;
    tail = m === 0 ? `（剩约 ${h} 小时）` : `（剩约 ${h} 小时 ${m} 分钟）`;
  }
  return `${fmt.format(dt)} 北京时间${tail}`;
}

function showMessage(text, kind) {
  const box = el('message');
  box.textContent = text;
  box.className = `message is-${kind}`;
}

function hideMessage() {
  el('message').className = 'message hidden';
}

function setStatusLine(text, kind) {
  const box = el('cookie-status');
  box.textContent = text;
  box.className = kind ? `status-line is-${kind}` : 'status-line';
}

function updateButtons() {
  const uid = el('input-uid').value.trim();
  const hasAnyMaterial = currentCookies.length > 0 || Object.keys(currentAuthStorage).length > 0;
  el('btn-export').disabled = !hasAnyMaterial;
  el('btn-push').disabled = !(hasAnyMaterial && uid.length > 0);
}

function renderSlotHint() {
  const hint = el('slot-hint');
  if (!receiverSlots) {
    hint.textContent = '';
    return;
  }
  const info = receiverSlots[selectedSlot()];
  if (!info) {
    hint.textContent = '';
    return;
  }
  if (!info.exists) {
    hint.textContent = '当前槽位尚无会话文件，推送后将自动创建。';
    return;
  }
  const uid = info.user_id_masked || '未知';
  const exp = info.expires_at ? formatBeijingTime(Date.parse(info.expires_at) / 1000) : '未知';
  hint.textContent = `当前文件：账号 ${uid}，到期 ${exp}`;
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
                // Ignore storage access errors.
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
              // Ignore JSON parse errors.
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
                  // Ignore storage access errors.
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
        // Ignore tabs where scripting is unavailable.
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
  hideMessage();
  setStatusLine('正在读取 cannjudge.cn 登录态…', '');
  try {
    currentCookies = await fetchAllCannjudgeCookies();
    const auth = currentCookies.find((c) => c.name === 'cannjudge_auth' && c.value);
    hasAuthCookie = Boolean(auth);
    el('meta-count').textContent = String(currentCookies.length);

    const pageState = await readPageStateFromOpenTab();
    currentAuthStorage = pageState.authStorage || {};
    const authStorageKeys = Object.keys(currentAuthStorage);

    const cookieNames = currentCookies.map(
      (c) => `${c.name}@${c.path || '/'}(${(c.value || '').length})`,
    );
    const diagLines = [
      `cookies(${cookieNames.length}): ${cookieNames.join(', ') || '(无)'}`,
      `localStorage(${pageState.localKeys.length}): ${pageState.localKeys.join(', ') || (pageState.tabFound ? '(无)' : '(未打开 cannjudge.cn 标签页)')}`,
      `sessionStorage(${pageState.sessionKeys.length}): ${pageState.sessionKeys.join(', ') || (pageState.tabFound ? '(无)' : '(未打开 cannjudge.cn 标签页)')}`,
      `captured_auth_storage: ${authStorageKeys.join(', ') || '(无)'}`,
    ];
    lastDiagText = diagLines.join('\n');
    el('diag-summary').textContent =
      `Cookie: ${currentCookies.map((c) => c.name).join(', ') || '无'} | ` +
      `Token键: ${authStorageKeys.map((k) => k.split(':').slice(1).join(':')).join(', ') || '无'}`;

    if (pageState.userId) {
      el('input-uid').value = pageState.userId;
    }

    if (auth) {
      const expired = typeof auth.expirationDate === 'number' && auth.expirationDate * 1000 <= Date.now();
      el('meta-expiry').textContent = formatBeijingTime(auth.expirationDate);
      if (expired) {
        setStatusLine('检测到 cannjudge_auth，但已过期，请重新登录。', 'err');
      } else if (!el('input-uid').value.trim()) {
        setStatusLine('已抓到 cannjudge_auth，但未读到 User ID（请打开 cannjudge.cn 或手动填写）。', 'warn');
      } else {
        setStatusLine(`已抓到 cannjudge_auth（长度 ${auth.value.length}）`, 'ok');
      }
    } else if (currentCookies.length > 0 || authStorageKeys.length > 0) {
      el('meta-expiry').textContent = '-';
      setStatusLine(
        `未见 cannjudge_auth，但已抓到 ${currentCookies.length} 个 Cookie 和 ${authStorageKeys.length} 个疑似 Token 键（可推送或点「复制诊断」排查）。`,
        'warn',
      );
    } else {
      el('meta-expiry').textContent = '-';
      setStatusLine('未抓到 cannjudge.cn 登录态，请先打开登录页完成华为/GitCode/密码登录。', 'warn');
    }
  } catch (err) {
    currentCookies = [];
    currentAuthStorage = {};
    hasAuthCookie = false;
    setStatusLine(`读取登录态失败：${err?.message || err}`, 'err');
  }
  updateButtons();
}

async function checkReceiver() {
  const badge = el('receiver-badge');
  badge.textContent = '检测中';
  badge.className = 'badge badge-muted';
  receiverSlots = null;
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
    if (data.slots) {
      receiverSlots = data.slots;
      badge.textContent = '接收器在线';
      badge.className = 'badge badge-ok';
    } else if (token) {
      badge.textContent = '口令待确认';
      badge.className = 'badge badge-err';
    } else {
      badge.textContent = '在线·缺口令';
      badge.className = 'badge badge-muted';
    }
  } catch {
    badge.textContent = '接收器未启动';
    badge.className = 'badge badge-err';
  }
  renderSlotHint();
}

async function pushToReceiver() {
  hideMessage();
  const token = el('input-token').value.trim();
  const uid = el('input-uid').value.trim();
  const slot = selectedSlot();

  if (currentCookies.length === 0 && Object.keys(currentAuthStorage).length === 0) {
    showMessage('未检测到 cannjudge.cn Cookie 或疑似 Token 键，无法推送。', 'err');
    return;
  }
  if (!uid) {
    showMessage('请先填写或打开 cannjudge.cn 页面自动读取 User ID。', 'err');
    return;
  }
  if (!token) {
    showMessage('请填写本地接收器启动时打印的配对口令（Bearer Token）。', 'err');
    return;
  }

  await saveConfig();
  el('btn-push').disabled = true;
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
    const exp = body.expires_at ? formatBeijingTime(Date.parse(body.expires_at) / 1000) : '未知';
    const warn = body.warning ? ` 注意：${body.warning}` : '';
    showMessage(
      `已写入槽位 ${body.slot}（账号 ${body.user_id_masked}，Cookie ${body.cookie_count} 个，到期 ${exp}）。${warn}`,
      'ok',
    );
    await checkReceiver();
  } catch (err) {
    showMessage(`推送失败：${err?.message || err}`, 'err');
  } finally {
    updateButtons();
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
  showMessage(`已导出 ${a.download}，请放入提测端配置路径并执行 chmod 600。`, 'ok');
}

document.addEventListener('DOMContentLoaded', async () => {
  await loadConfig();
  await Promise.all([captureCookies(), checkReceiver()]);

  el('btn-refresh').addEventListener('click', captureCookies);
  el('btn-copy-diag').addEventListener('click', async () => {
    if (!lastDiagText) return;
    try {
      await navigator.clipboard.writeText(lastDiagText);
      showMessage('已复制诊断信息（仅含键名与长度，不含任何 Cookie / Token 明文）。', 'ok');
    } catch {
      showMessage('复制失败，请手动查看浏览器控制台权限。', 'err');
    }
  });
  el('btn-login').addEventListener('click', () => {
    chrome.tabs.create({ url: LOGIN_URL });
  });
  el('btn-push').addEventListener('click', pushToReceiver);
  el('btn-export').addEventListener('click', exportJson);
  el('input-uid').addEventListener('input', updateButtons);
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
      renderSlotHint();
    });
  });
});
