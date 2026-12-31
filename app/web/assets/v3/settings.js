import {
  apiFetch,
  button,
  byId,
  canWrite,
  choices,
  copyText,
  download,
  edit,
  el,
  field,
  fmtRelativeAge,
  fmtRole,
  opOptions,
  panel,
  row,
  send,
  showToast,
  state,
  table,
  tabs,
} from './api.js?v=32';
import { batchManagement, versionChoices } from './batches.js?v=32';
import { auditPane } from './ledger.js?v=32';

const roles = { reader: '只读成员', contributor: '队员', maintainer: '队长' };

function displaySecret(title, value) {
  edit(title, [
    el('p', 'c-muted', '仅在本次显示，请妥善保存。'),
    el('code', 'code', value),
    button('复制', () => copyText(value)),
  ]);
}

function createInvite(reload) {
  edit(
    '创建邀请链接',
    [
      el('p', 'c-muted', '新成员入队后，还需部署方为其绑定材料权限。'),
      field('加入后的角色', 'role', 'contributor', { options: roles }),
      field('最多使用次数', 'max_uses', 1, { type: 'number', min: 1, max: 1000 }),
      field('有效期（小时）', 'expires_hours', 24, { type: 'number', min: 1, max: 2160 }),
    ],
    '生成链接',
    (data) => send('/api/v1/invites', 'POST', data),
    (result) => {
      reload();
      displaySecret('邀请链接', result.invite_url);
    },
  );
}

function invitePanel(invites, reload) {
  const active = invites.filter((i) => !i.expired && i.remaining_uses > 0);
  const block = panel('邀请链接', row(button('邀请成员', () => createInvite(reload), 'btn-primary')));
  if (active.length)
    block.append(
      table(
        ['角色', '可用次数', '到期时间', '操作'],
        active.map((i) => [
          fmtRole(i.role),
          i.remaining_uses,
          new Date(i.expires_at).toLocaleString('zh-CN'),
          button(
            '撤销',
            () =>
              edit(
                '撤销邀请',
                [el('p', '', '该邀请链接将立即失效。')],
                '撤销链接',
                () => send(`/api/v1/invites/${i.id}`, 'DELETE'),
                reload,
              ),
            'btn-danger',
          ),
        ]),
      ),
    );
  return block;
}

async function membersPane(pane) {
  const captain = state.isCaptain;
  const manage = captain && canWrite();
  const [{ items }, invites] = await Promise.all([
    apiFetch('/api/v1/team/members'),
    manage && apiFetch('/api/v1/invites'),
  ]);
  const reload = () => renderSettings('members');
  const slug = choices('源码授权算子', opOptions('选择授权算子'));
  const members = el('div');
  let version = versionChoices('');
  version.hidden = true;
  let grants = [];
  let request = 0;
  const loadGrants = async () => {
    const id = ++request;
    grants = [];
    if (slug.value) {
      members.replaceChildren(el('p', 'c-muted', '正在查询授权…'));
      try {
        const data = await apiFetch(
          `/api/v1/ledger/grants?op_slug=${encodeURIComponent(slug.value)}&problem_version_id=${version.value}`,
        );
        if (id !== request) return;
        grants = data.items;
      } catch (err) {
        if (id === request) members.replaceChildren(el('p', 'c-red', err.message));
        return;
      }
    }
    render();
  };
  const render = () => {
    const labels = ['成员', '账号', '角色', '上次登录'];
    if (manage) labels.push('角色管理');
    if (captain) labels.push('源码权限');
    const rows = items.map((m) => {
      const cells = [
        m.display_name,
        m.username,
        m.disabled_at ? '已停用' : fmtRole(m.role),
        fmtRelativeAge(m.last_login_at),
      ];
      if (captain) {
        cells[0] = row(
          m.display_name,
          button('复制用户 ID', () => copyText(m.user_id)),
        );
        const selected = slug.value;
        const allowed = grants.some((g) => g.op_slug === selected && g.user_id === m.user_id);
        if (!manage) {
          cells.push(!selected || m.disabled_at ? '—' : allowed ? '已授权' : '未授权');
          return cells;
        }
        const change = button('更改角色', () =>
          edit(
            '更改角色',
            [field(m.username, 'role', m.role, { options: roles })],
            '保存角色',
            (data) => send(`/api/v1/accounts/${m.user_id}`, 'PATCH', data),
            reload,
          ),
        );
        cells.push(m.is_current || m.disabled_at ? '—' : change);
        const action = allowed ? '收回授权' : '授权读取';
        cells.push(
          !selected || m.disabled_at
            ? '—'
            : button(
                action,
                () =>
                  edit(
                    action,
                    [
                      el(
                        'p',
                        '',
                        state.batch.name +
                          ' / ' +
                          selected +
                          ' 题版 v' +
                          version.value +
                          '　' +
                          m.display_name +
                          '（' +
                          m.username +
                          '）',
                      ),
                      el(
                        'p',
                        'c-muted',
                        allowed
                          ? '收回协作授权，提交者仍可访问自己的记录。'
                          : '成员可读取并导出该算子的源码。访问将记入审计。',
                      ),
                    ],
                    action,
                    () =>
                      send(`/api/v1/ledger/ops/${encodeURIComponent(selected)}/grant`, 'PUT', {
                        user_id: m.user_id,
                        problem_version_id: Number(version.value),
                        allowed: !allowed,
                      }),
                    loadGrants,
                  ),
                allowed ? 'btn-danger' : 'btn-soft',
              ),
        );
      }
      return cells;
    });
    members.replaceChildren(table(labels, rows));
  };
  slug.onchange = () => {
    const next = versionChoices(slug.value);
    next.onchange = loadGrants;
    next.hidden = !slug.value || next.length === 1;
    version.replaceWith(next);
    version = next;
    return loadGrants();
  };
  const directory = panel('战队成员');
  if (captain)
    directory.append(
      row(slug, version, el('span', 'c-muted', '源码读取与导出授权仅适用于当前批次所选题版。')),
    );
  directory.append(members);
  render();
  pane.append(directory);
  if (manage) pane.append(invitePanel(invites.items, reload));
}

const boardGuidance =
  '有多个批次、进入新阶段或更换题版后，请队长核对当前阶段的单题榜单并填写平台榜单编号。未绑定时仅显示平台累计成绩和本批次提测流水。';

function boardOperators(lines, mappings) {
  const slugPattern = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$/;
  const rows = (s) =>
    s
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean);
  const operators = new Map();
  for (const line of rows(lines)) {
    const [slug, weight, ...labels] = line.split(',');
    const op_slug = slug.trim();
    if (!slugPattern.test(op_slug)) throw Error('请核对算子编号 ' + op_slug);
    if (operators.has(op_slug)) throw Error('请勿重复配置同一题 ' + op_slug);
    const w = Number(weight);
    if (!Number.isInteger(w) || w < 1 || w > 100) throw Error('权重需要是 1 至 100 的整数');
    operators.set(op_slug, { op_slug, weight: w, display_name: labels.join(',').trim() || op_slug });
  }
  const assigned = new Set();
  for (const line of rows(mappings)) {
    const [slug, boardId, ...extra] = line.split(',').map((s) => s.trim());
    if (!boardId || extra.length || !slugPattern.test(boardId))
      throw Error(
        '请用英文逗号分隔算子编号与平台榜单编号。榜单编号以字母或数字开头，限 80 个字母、数字、点、下划线或连字符。',
      );
    if (boardId.toLowerCase() === 'total') throw Error('总榜编号 total 不能用于单题榜单。');
    const op = operators.get(slug);
    if (!op) throw Error('上方题目列表中没有算子 ' + slug + '，请添加题目或移除对应榜单。');
    if (op.board_id) throw Error('同一题只能填写一个平台榜单编号。');
    if (assigned.has(boardId.toLowerCase())) throw Error('同一平台榜单编号不能分配给两题。');
    assigned.add(boardId.toLowerCase());
    op.board_id = boardId;
  }
  return [...operators.values()];
}

function updateBoard(reload) {
  const { team_name, ops } = state.overview;
  const original = ops.map((o) => [o.op_slug, o.weight, o.display_name].join(',')).join('\n');
  const mappings = ops
    .filter((o) => o.board_id)
    .map((o) => [o.op_slug, o.board_id].join(','))
    .join('\n');
  edit(
    '绑定榜单与配置算子',
    [
      el('strong', '', state.batch.name + '　阶段 ' + state.batch.evaluation_round_id),
      field('线上榜单队名', 'team_name', team_name, { maxLength: 120, required: false }),
      field('每行填写算子编号、权重和名称，用英文逗号分隔', 'lines', original, {
        type: 'textarea',
        rows: 5,
        required: false,
        placeholder: '01-example,2,示例算子',
      }),
      field('单题榜单（选填），每行填写算子编号和平台榜单编号，用英文逗号分隔', 'board_ids', mappings, {
        type: 'textarea',
        rows: 3,
        required: false,
        placeholder: '01-example,board-01',
      }),
      el('p', 'c-muted', boardGuidance),
      el(
        'p',
        'c-muted',
        '同一平台榜单编号不能分配给不同题目或批次，也不能使用总榜编号 total。更改队名、题目或榜单映射会重新记录排名走势，提测账本保留。',
      ),
    ],
    '保存配置',
    (data) => {
      const body = { team_name: data.team_name.trim() };
      if (data.lines.trim() !== original.trim() || data.board_ids.trim() !== mappings)
        body.ops = boardOperators(data.lines, data.board_ids);
      else if (body.team_name === (team_name || '')) return false;
      return send('/api/v1/dashboard/board', 'PUT', body);
    },
    (result) => result !== false && reload(),
  );
}

function updatePolicy(config, reload) {
  const number = { type: 'number', min: 0, max: 100000 };
  edit(
    '赛事安全策略',
    [
      field('写锁时长（分钟）', 'lock_minutes', config.lock_minutes, {
        type: 'number',
        min: 30,
        max: 180,
      }),
      field('主号每日额度', 'daily_main', config.daily_main, number),
      field('探针号每日额度', 'daily_probe', config.daily_probe, number),
      field('主号每日恢复预留', 'recovery_reserve', config.recovery_reserve, number),
      field('截榜保护', 'cutoff_locked', String(config.cutoff_locked), {
        options: { false: '关闭', true: '开启，仅允许恢复' },
      }),
    ],
    '保存策略',
    (data) =>
      send('/api/v1/ledger/policy', 'PUT', { ...data, cutoff_locked: data.cutoff_locked === 'true' }),
    reload,
  );
}

function registerTemplate() {
  edit(
    '登记可信参考',
    [
      field('算子', 'op_slug', '', { options: opOptions('选择算子') }),
      field('参考资料 JSON', 'reference', '', {
        type: 'textarea',
        rows: 7,
        placeholder:
          '{"problem_id":"...","template":[{"path":"...","editable":true,"content":"..."}],"public":{},"probe_shell":{}}',
      }),
      el(
        'p',
        'c-muted',
        '仅填写官方模板、公开参考和独立探针壳。请核对文件内容与路径，不得放入主线源码。保存将更新本题的提测校验依据。',
      ),
    ],
    '确认登记',
    ({ op_slug, reference }) => {
      let data;
      try {
        data = JSON.parse(reference);
      } catch {
        throw Error('参考资料需要有效的 JSON');
      }
      return send(`/api/v1/submissions/reference/${encodeURIComponent(op_slug)}`, 'PUT', data);
    },
    (result) =>
      edit('已登记可信参考', [
        el('p', '', '将下列摘要写入独立探针工作区的 .probe-shell-only 文件。'),
        el('code', 'code', result.shell_sha256),
        button('复制摘要', () => copyText(result.shell_sha256)),
      ]),
  );
}

async function policyPane(pane) {
  const config = await apiFetch('/api/v1/ledger/policy');
  const reload = () => byId('btn-global-refresh').click();
  const binding = panel(
    '线上榜单',
    el('p', '', state.overview.team_name || '尚未绑定队名'),
    el(
      'span',
      'c-muted',
      '已登记 ' +
        state.ops.length +
        ' 题，已绑定单题榜单 ' +
        state.overview.ops.filter((o) => o.board_id).length +
        ' 题。',
    ),
    el('p', 'c-muted', state.batch.read_only ? '历史批次保留归档前的榜单记录。' : boardGuidance),
  );
  const safety = panel(
    '全队安全策略',
    el('span', 'c-muted', '主号和探针号分别计费，每个账号的额度由各批次共享。'),
    table(
      ['写锁时长', '主号每日额度', '探针号每日额度', '恢复预留', '截榜保护'],
      [
        [
          config.lock_minutes + ' 分钟',
          config.daily_main,
          config.daily_probe,
          config.recovery_reserve,
          config.cutoff_locked ? '开启' : '关闭',
        ],
      ],
    ),
  );
  if (state.isCaptain && canWrite()) {
    binding.append(
      row(
        button('绑定队名与题目', () => updateBoard(reload), 'btn-primary'),
        button('登记可信参考', registerTemplate),
      ),
    );
    safety.append(row(button('修改策略', () => updatePolicy(config, reload))));
  }
  pane.append(batchManagement(), binding, safety);
}

function issueToken() {
  const options = { read: '只读' };
  if (canWrite()) options.write = '读写';
  edit(
    '签发个人接入凭证',
    [
      field('权限', 'scope', 'read', { options }),
      field('有效天数', 'days', 7, { type: 'number', min: 1, max: 30 }),
      el('p', 'c-muted', '请联系部署方为签发的 Agent 绑定材料权限。实际提测还需相应通道的专用令牌。'),
    ],
    '签发凭证',
    ({ scope, days }) =>
      send('/api/v1/my-tokens', 'POST', {
        label: 'web-mcp',
        days,
        scopes: scope === 'read' ? ['knowledge:read'] : ['knowledge:read', 'proposals:write'],
      }),
    ({ id, token }) =>
      edit('个人接入凭证', [
        el('strong', '', 'Agent UUID'),
        el('p', 'c-muted', '请将这个编号交给部署方登记材料权限。'),
        el('code', 'code', id),
        button('复制 Agent UUID', () => copyText(id)),
        el('strong', '', '私密令牌'),
        el('p', 'c-muted', '仅在本次显示。请保存在本机密钥管理器，切勿分享给他人。'),
        el('code', 'code', token),
        button('复制私密令牌', () => copyText(token)),
      ]),
  );
}

function connectPane(pane) {
  const hub = location.origin;
  const oauth = state.me.mcp_oauth;
  const json = JSON.stringify(
    {
      mcpServers: {
        'ascend-apex': { url: `${hub}/api/mcp`, headers: { Authorization: 'Bearer <个人接入凭证>' } },
      },
    },
    null,
    2,
  );
  const mcp = panel(
    'MCP 与 Gemini OAuth',
    el('p', '', '将配置合并到 MCP 客户端，替换个人凭证占位符。'),
    el(
      'p',
      'c-muted',
      `调用工具时传入 batch_id=${state.batch.batch_id}，写入时同时传入 revision=${state.batch.revision}。变更阶段或题版后请重新获取当前值。`,
    ),
    row(
      button('签发个人凭证', issueToken, 'btn-primary'),
      button('复制 MCP 配置', () => copyText(json)),
    ),
  );
  if (oauth?.resource) {
    const gemini = JSON.stringify(
      { mcpServers: { 'ascend-apex': { httpUrl: oauth.resource } } },
      null,
      2,
    );
    mcp.append(
      el(
        'p',
        'c-muted',
        '将 Gemini 配置合并到 ~/.gemini/settings.json，重启后执行 /mcp auth ascend-apex 并选择本人 Agent。',
      ),
      row(
        button('复制 Gemini CLI 配置', () => copyText(gemini)),
        oauth.google_redirects && button('复制 Gemini 网页地址', () => copyText(oauth.resource)),
      ),
    );
  } else mcp.append(el('p', 'c-muted', '部署方尚未启用 Gemini OAuth。'));
  const cookie = panel(
    'Cookie 浏览器同步插件',
    el(
      'p',
      '',
      '在 Chrome 或 Edge 扩展页开启开发者模式，载入解压目录。根据包内说明安装本机接收器，再登录 CANNJudge 并选择主号或探针号。',
    ),
    row(download('下载浏览器插件', '/api/v1/tools/cookie.zip')),
  );
  const cli = panel(
    '本地提测 CLI',
    el(
      'p',
      '',
      '本机需 Python 3.10 及以上版本。设置 APEX_HUB_URL、APEX_HUB_TOKEN、APEX_EDGE_JUDGE_KIND 和通道专用 APEX_JUDGE_TOKEN。',
    ),
    el('code', 'code', `export APEX_HUB_URL=${hub}\npython3 apex_submit.py --help`),
    el(
      'p',
      'c-muted',
      '在战队总览打开算子并领取写锁。按提测窗口给出的命令启动本机服务，核对预检和审批说明后再确认提测。',
    ),
    row(download('下载提测 CLI', '/api/v1/submissions/apex_submit.py')),
  );
  pane.append(mcp, cookie, cli);
}

let active = 'members';
export function renderSettings(selected = active) {
  const root = byId('view-settings');
  root.replaceChildren(
    tabs(
      {
        members: '成员与权限',
        policy: '赛事策略',
        audit: '合规审计',
        ...(!state.batch.read_only && { connect: '接入向导' }),
      },
      selected,
      (key, pane) => {
        active = key;
        if (key === 'members') return membersPane(pane);
        if (key === 'policy') return policyPane(pane);
        if (key === 'connect') return connectPane(pane);
        const logs = panel('安全与合规审计');
        pane.append(logs);
        return auditPane(logs);
      },
    ),
  );
}
