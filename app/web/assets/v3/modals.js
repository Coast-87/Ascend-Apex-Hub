/* Global Overlays: Onboarding (4-in-1), Diff Viewer, Profile, New Task, Confirm */

import {
  apiFetch,
  byId,
  clear,
  copyText,
  el,
  fmtRole,
  showToast,
  state,
} from './api.js?v=13';

import { judgeSnippet, judgeStatus } from '../judge-onboarding.js?v=2';

let channels;
const refreshChannels = judgeStatus(apiFetch, (result) => {
  channels = result;
  renderOnboardSnippet();
});
function refreshTab() {
  const epoch = state.workspaceEpoch;
  refreshChannels(onboardTab === 'submitter', () => epoch === state.workspaceEpoch);
}

let onboardTab = 'mcp';
let onboardToken = '';
let issuing = false;
let diffOpSlug = '';

function shellArg(value) {
  return "'" + String(value).replaceAll("'", "'\\''") + "'";
}

function originUrl() {
  return window.location.origin;
}

function renderOnboardSnippet() {
  const tok = onboardToken || '<YOUR_TOKEN>';
  const shellToken = onboardToken || '"${APEX_HUB_TOKEN:?请先设置个人接入凭证}"';
  const hub = originUrl();
  const oauth = state.me?.mcp_oauth;
  const gemini = onboardTab === 'gemini' && Boolean(oauth?.resource);
  byId('ob-gemini').hidden = !oauth?.resource;
  byId('ob-token').hidden = gemini;
  byId('ob-gemini-opts').hidden = !gemini;
  byId('btn-copy-onboard').textContent = gemini ? '复制配置' : '复制命令';
  byId('ob-npu-opts').hidden = onboardTab !== 'npu';
  byId('ob-sub-opts').hidden = onboardTab !== 'submitter';

  byId('btn-issue-token').disabled = issuing || onboardTab === 'submitter' || gemini;
  byId('onboard-token-val').textContent = onboardTab === 'submitter'
    ? (byId('ob-sub-kind').value === 'main'
      ? '主号仅限独立提测令牌'
      : '探针端可复用获准的 Apex Key，也可使用专用令牌')
    : onboardToken ? onboardToken.slice(0, 18) + '...' : '点击右侧生成个人接入凭证';
  byId('btn-copy-onboard').disabled = false;
  let code = '';
  if (gemini) {
    const client = byId('ob-gemini-client');
    client.hidden = !oauth.google_redirects;
    const web = oauth.google_redirects && client.value === 'web';
    byId('ob-gemini-help').textContent = web
      ? '将地址粘贴到 Gemini 的自定义应用，在 Hub 登录并选择已授权的 Agent。'
      : '合并到 ~/.gemini/settings.json，重启 Gemini CLI，执行 /mcp auth ascend-apex，在浏览器中选择已授权的 Agent。';
    code = web ? oauth.resource : JSON.stringify(
      { mcpServers: { 'ascend-apex': { httpUrl: oauth.resource } } }, null, 2,
    );
  } else if (onboardTab === 'mcp') {
    code = JSON.stringify(
      {
        mcpServers: {
          'ascend-apex': {
            url: `${hub}/api/mcp`,
            headers: { Authorization: `Bearer ${tok}` },
          },
        },
      },
      null,
      2,
    );
  } else if (onboardTab === 'coder') {
    code = [
      '# 在项目根目录执行，APEX_CODER_ADAPTER 需指向支持 JSON 输入输出的本地适配器。',
      `python3 -m clients.apex_edge run --role coder \\`,
      `  --hub-url ${hub} \\`,
      `  --token ${shellToken} \\`,
      '  --agent-cmd "${APEX_CODER_ADAPTER:?请先设置适配器绝对路径}" --max-rounds 20',
    ].join('\n');
  } else if (onboardTab === 'npu') {
    const vis = byId('ob-npu-vis').value || 'team_shared';
    const dev = byId('ob-npu-dev').value || '0';
    const name = byId('ob-npu-name').value.trim() || `npu-910b-${dev}`;
    code = [
      `mkdir -p ~/.apex-edge && curl -fsSL ${hub}/api/v1/edge/apex_edge.py -o ~/.apex-edge/apex_edge.py`,
      `python3 ~/.apex-edge/apex_edge.py run --role npu \\`,
      `  --hub-url ${hub} --token ${shellToken} \\`,
      `  --device-id ${dev} --name ${shellArg(name)} --visibility ${vis}`,
    ].join('\n');
  } else {
    const kind = byId('ob-sub-kind').value || 'probe';
    const spath = byId('ob-sub-path').value.trim() || '~/.cannjudge/session.json';
    const snippet = judgeSnippet({ origin: hub, kind, session: spath, checkOnly: byId('ob-sub-mode').value === 'check' }, channels);
    code = snippet.text;
    byId('btn-copy-onboard').disabled = !snippet.enabled;
  }
  byId('onboard-code').textContent = code;
}

export function openOnboardModal(initialTab = 'mcp') {
  onboardTab = initialTab;
  byId('ob-sub-mode').value = 'check';
  document.querySelectorAll('#onboard-seg button').forEach((b) => {
    b.classList.toggle('active', b.dataset.ob === onboardTab);
  });
  refreshTab();
  byId('modal-onboard').hidden = false;
}

export async function openDiffModal(run) {
  let detail = run || {};
  if (!detail.diff_patch && !detail.patch_text && detail.id) {
    try {
      const fetched = await apiFetch(`/api/v1/workflow/runs/${encodeURIComponent(detail.id)}`);
      if (fetched) detail = { ...detail, ...fetched };
    } catch (err) {
      showToast(`无法读取改动详情：${err.message}`);
      return;
    }
  }
  diffOpSlug = detail.op_slug || '';
  byId('diff-title').textContent = `${detail.op_slug || ''} · #${String(detail.id || '').slice(0, 8)}`;
  const metaBox = byId('diff-meta-box');
  clear(metaBox);
  metaBox.appendChild(el('b', '', detail.hypothesis || '单变量优化改动'));
  if (detail.fail_reason) {
    metaBox.appendChild(el('span', 'lbl c-red', detail.fail_reason));
  }
  const pre = byId('diff-content');
  clear(pre);
  const patch = String(detail.diff_patch || detail.patch_text || '(无改动内容)');
  for (const line of patch.split('\n')) {
    const cls = line.startsWith('+') && !line.startsWith('+++')
      ? 'diff-line-add'
      : line.startsWith('-') && !line.startsWith('---')
        ? 'diff-line-del'
        : '';
    pre.appendChild(el('span', cls, line || ' '));
  }
  byId('modal-diff').hidden = false;
}

export function openProfileModal() {
  const user = state.me?.user || {};
  byId('profile-display-name').value = user.display_name || user.username || '';
  byId('profile-username').textContent = user.username || '--';
  byId('profile-role').textContent = fmtRole(state.activeWorkspace?.role);
  byId('profile-cur-pwd').value = '';
  byId('profile-new-pwd').value = '';
  byId('modal-profile').hidden = false;
}

export function openNewTaskModal(prefill = {}) {
  const sel = byId('nt-op');
  clear(sel);
  for (const op of state.ops) {
    const opt = el('option', '', op.op_slug);
    opt.value = op.op_slug;
    if (prefill.op_slug && prefill.op_slug === op.op_slug) opt.selected = true;
    sel.appendChild(opt);
  }
  if (!sel.options.length && prefill.op_slug) {
    const opt = el('option', '', prefill.op_slug);
    opt.value = prefill.op_slug;
    sel.appendChild(opt);
  }
  byId('nt-kind').value = prefill.task_kind || 'RUN_EXPERIMENT';
  byId('nt-title').value = prefill.title || '';
  byId('nt-goal').value = prefill.goal || prefill.hypothesis || '';
  byId('nt-path').value = prefill.target_path || '';
  byId('modal-task').hidden = false;
}

export function initModals({ onJumpAi, onTaskCreated, onProfileUpdated }) {
  // Onboarding
  byId('btn-open-onboard').addEventListener('click', () => openOnboardModal('mcp'));
  byId('home-onboard').addEventListener('click', () => openOnboardModal('mcp'));
  byId('btn-close-onboard').addEventListener('click', () => (byId('modal-onboard').hidden = true));
  byId('btn-done-onboard').addEventListener('click', () => (byId('modal-onboard').hidden = true));
  byId('modal-onboard').addEventListener('click', (e) => {
    if (e.target === byId('modal-onboard')) byId('modal-onboard').hidden = true;
  });
  document.querySelectorAll('#onboard-seg button').forEach((b) => {
    b.addEventListener('click', () => {
      onboardTab = b.dataset.ob;
      document.querySelectorAll('#onboard-seg button').forEach((x) => {
        x.classList.toggle('active', x === b);
      });
      refreshTab();
    });
  });
  byId('ob-sub-kind').addEventListener('change', () => { byId('ob-sub-mode').value = 'check'; });
  ['ob-gemini-client', 'ob-npu-vis', 'ob-npu-dev', 'ob-npu-name', 'ob-sub-kind', 'ob-sub-path', 'ob-sub-mode'].forEach((id) => {
    byId(id).addEventListener('input', renderOnboardSnippet);
    byId(id).addEventListener('change', renderOnboardSnippet);
  });
  byId('btn-issue-token').addEventListener('click', async (event) => {
    if (issuing || onboardTab === 'submitter' || onboardTab === 'gemini') return;
    issuing = true;
    event.currentTarget.disabled = true;
    try {
      const res = await apiFetch('/api/v1/onboarding/quick-token', {
        method: 'POST',
        body: JSON.stringify({ label: `web-${onboardTab}`, days: 7 }),
      });
      if (!res?.token) throw new Error('未收到接入凭证');
      onboardToken = res.token;
      byId('onboard-token-val').textContent = `${onboardToken.slice(0, 18)}...`;
      renderOnboardSnippet();
      await copyText(onboardToken, '已生成并复制个人接入凭证');
    } catch (err) {
      showToast(err.message);
    } finally {
      issuing = false;
      renderOnboardSnippet();
    }
  });
  byId('btn-copy-onboard').addEventListener('click', () => {
    if (!byId('btn-copy-onboard').disabled) copyText(byId('onboard-code').textContent, '已复制接入配置');
  });

  // Diff modal
  byId('btn-close-diff').addEventListener('click', () => (byId('modal-diff').hidden = true));
  byId('btn-diff-cancel').addEventListener('click', () => (byId('modal-diff').hidden = true));
  byId('modal-diff').addEventListener('click', (e) => {
    if (e.target === byId('modal-diff')) byId('modal-diff').hidden = true;
  });
  byId('btn-diff-ask-ai').addEventListener('click', () => {
    byId('modal-diff').hidden = true;
    onJumpAi(diffOpSlug, '请分析刚才这条失败/无增益实验的 diff 根因，并给出下一步单变量改进工单。');
  });

  // Profile modal
  byId('btn-open-profile').addEventListener('click', openProfileModal);
  byId('btn-close-profile').addEventListener('click', () => (byId('modal-profile').hidden = true));
  byId('modal-profile').addEventListener('click', (e) => {
    if (e.target === byId('modal-profile')) byId('modal-profile').hidden = true;
  });
  byId('profile-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const displayName = byId('profile-display-name').value.trim();
    const curPwd = byId('profile-cur-pwd').value;
    const newPwd = byId('profile-new-pwd').value;
    if (newPwd && !curPwd) {
      showToast('修改密码请先输入当前密码');
      return;
    }
    try {
      if (displayName) {
        await apiFetch('/api/v1/auth/profile', {
          method: 'PATCH',
          body: JSON.stringify({ display_name: displayName }),
        });
      }
      if (newPwd) {
        await apiFetch('/api/v1/auth/change-password', {
          method: 'POST',
          body: JSON.stringify({ current_password: curPwd, new_password: newPwd }),
        });
      }
      byId('modal-profile').hidden = true;
      showToast('个人账户已更新');
      await onProfileUpdated();
    } catch (err) {
      showToast(err.message);
    }
  });
  byId('btn-logout').addEventListener('click', async () => {
    try {
      await apiFetch('/api/v1/auth/logout', { method: 'POST' });
    } finally {
      window.location.replace('/login');
    }
  });

  // New task modal
  byId('btn-close-task').addEventListener('click', () => (byId('modal-task').hidden = true));
  byId('btn-cancel-task').addEventListener('click', () => (byId('modal-task').hidden = true));
  byId('modal-task').addEventListener('click', (e) => {
    if (e.target === byId('modal-task')) byId('modal-task').hidden = true;
  });
  byId('new-task-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const opSlug = byId('nt-op').value;
    const body = {
      op_slug: opSlug,
      task_kind: byId('nt-kind').value,
      title: byId('nt-title').value.trim(),
      goal: byId('nt-goal').value.trim(),
      hypothesis: byId('nt-goal').value.trim().slice(0, 600),
      target_path: byId('nt-path').value.trim(),
      requested_op_slug: opSlug,
      scope_policy: 'STRICT_OP',
    };
    try {
      await apiFetch('/api/v1/command-center/tasks', {
        method: 'POST',
        body: JSON.stringify(body),
      });
      byId('modal-task').hidden = true;
      showToast('指挥工单已创建');
      await onTaskCreated();
    } catch (err) {
      showToast(err.message);
    }
  });

  // Confirm modal
  byId('btn-confirm-cancel').addEventListener('click', () => {
    byId('modal-confirm').hidden = true;
    state.confirmHandler = null;
  });
  byId('btn-confirm-ok').addEventListener('click', async () => {
    const fn = state.confirmHandler;
    byId('modal-confirm').hidden = true;
    state.confirmHandler = null;
    if (fn) {
      try {
        await fn();
      } catch (err) {
        showToast(err.message);
      }
    }
  });
}
