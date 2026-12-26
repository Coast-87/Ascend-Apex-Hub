// Both consoles use deployment status, never a personal quick token.
const quote = (s) => "'" + String(s).replaceAll("'", "'\\''") + "'";

export function judgeSnippet({ origin, kind, session, daemon = false }, channels) {
  if (channels === undefined) return { text: '正在核对提测通道…', enabled: false };
  if (!channels) return { text: '无法核对提测权限，请检查空间授权后重新打开接入页。', enabled: false };
  if (!['probe', 'main'].includes(kind) || channels[kind] !== true) {
    const name = kind === 'main' ? '主号' : '探针号';
    return { text: name + '提测通道未启用或当前身份无权使用。请联系部署方核对通道开关和专用提测凭证。', enabled: false };
  }
  const file = '~/.apex-edge/apex_edge.py';
  return {
    enabled: true,
    text: [
      '# 在部署方已配置 APEX_EDGE_JUDGE_KIND=' + kind + ' 和专用 APEX_JUDGE_TOKEN 的提测机执行',
      'mkdir -p ~/.apex-edge && curl -fsSL ' + quote(origin + '/api/v1/edge/apex_edge.py') + ' -o ' + file + ' &&',
      'APEX_HUB_TOKEN="${APEX_JUDGE_TOKEN:?需要专用提测令牌}" python3 ' + file +
        ' run' + (daemon ? ' --daemon' : '') + ' --role submitter --kind ' + kind +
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
