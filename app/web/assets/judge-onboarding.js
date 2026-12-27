// Never interpolate browser tokens, cookies or fingerprints into shell commands.
const quote = (s) => "'" + String(s).replaceAll("'", "'\\''") + "'";

export function judgeSnippet({ origin, kind, session, daemon = false, checkOnly = false }, channels) {
  if (channels === undefined) return { text: '正在核对提测通道…', enabled: false };
  if (!channels) return { text: '无法核对提测权限，请检查空间授权后重新打开接入页。', enabled: false };
  const probe = kind === 'probe';
  const state = probe ? channels.probe_enrollment : undefined;
  const reasons = {
    CHANNEL_CLOSED: '空间探针通道未开启，请核对 judge_channels.probe。',
    PROBE_SESSION_DISABLED: '部署方尚未配置探针会话密钥 APEX_JUDGE_SESSION_KEY。',
    PROBE_KEY_NOT_ENROLLED: '请部署方为已有 Apex Key 的 agent_id 配置 probe_enrollment，无需新建长期 Key。',
    PROBE_GRANT_EXPIRED: '此 Key 的探针端授权已过期，请部署方复核。',
    NO_ACTIVE_PROBE_GRANT: '当前空间没有有效的本地探针端授权，请核对授权及有效期。',
  };
  if (!['probe', 'main'].includes(kind) || channels[kind] !== true) {
    return { text: reasons[state] || (probe ? '探针号' : '主号') + '提测通道未启用或当前身份无权使用。请核对通道开关和当前凭证的授权。', enabled: false };
  }
  const local = probe && ['READY', 'SPACE_ENABLED'].includes(state);
  const file = '~/.apex-edge/apex_edge.py';
  const source = local
    ? 'APEX_HUB_TOKEN="${APEX_JUDGE_TOKEN:-${APEX_HUB_TOKEN:?请设置获准的现有 Apex Key}}"'
    : 'APEX_HUB_TOKEN="${APEX_JUDGE_TOKEN:?需要专用提测令牌}"';
  return {
    enabled: true,
    text: [
      local
        ? '# 获准队员复用本机 APEX_HUB_TOKEN。若已设置 APEX_JUDGE_TOKEN，优先使用专用令牌。'
        : '# ' + (reasons[state] || '') + '此命令需要已绑定的专用 APEX_JUDGE_TOKEN。',
      '# 先在本机单独执行 export APEX_EDGE_JUDGE_KIND=' + kind + ' 明确选择通道。' +
        (checkOnly ? '只检查接入，不注册、不领取。' : '启动后会轮询并处理获准的任务。'),
      'mkdir -p ~/.apex-edge && curl -fsSL ' + quote(origin + '/api/v1/edge/apex_edge.py') + ' -o ' + file + ' &&',
      source + ' python3 ' + file +
        ' run' + (checkOnly ? ' --check-enrollment' : daemon ? ' --daemon' : '') + ' --role submitter --kind ' + kind +
        ' --hub-url ' + quote(origin) + ' --session ' + quote(session),
    ].join('\n'),
  };
}

// Discard a late response after a tab or space switch. Never keep an old command on error.
export function judgeStatus(fetchStatus, render) {
  let generation = 0;
  return async (active, current = () => true) => {
    const id = ++generation;
    render(undefined);
    if (!active) return;
    let result = null;
    try {
      result = await fetchStatus('/api/v1/judge/channels');
    } catch {
      // Disabled on an older Hub, denied request or transport failure.
    }
    if (id === generation && current()) render(result || null);
  };
}

export function channelText(lanes) {
  if (!lanes) return '提测通道状态未知';
  return ['probe', 'main'].map((k) => (k === 'probe' ? '探针号' : '主号') + (lanes[k] === true ? '已启用' : '关闭')).join(' · ');
}
