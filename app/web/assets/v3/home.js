/* View 1: Home (Welcome + Leaderboard + Trend + Resource Rings + ROI Ops + Op Hologram Drawer) */

import {
  apiFetch,
  apiGetOptional,
  bucketStatusMeta,
  byId,
  clear,
  decisionMeta,
  el,
  fmtNum,
  fmtRelativeAge,
  greetingText,
  opOrder,
  showToast,
  state,
  svgEl,
  tagEl,
} from './api.js?v=10';
import { openDiffModal } from './modals.js?v=10';
import { renderOpResearchSummary } from './probe-review.js?v=10';
import { queryResearchView } from './research.js?v=10';

let drawerOpSlug = '';
let drawerTab = 'buckets';
let drawerDetail = null;
let drawerDossier = null;
let drawerProbes = [];
let drawerResearch = { scopesResp: null, researchResp: null, errorMessage: null };
let savedHomeNav = () => {};
let savedHomeJumpAi = () => {};

function isSealedOp(op) {
  if (typeof op.online_rank === 'number' && op.online_rank > 0 && op.online_rank <= 5) return true;
  return op.route_track === 'SEALED' || op.route_track === 'SATURATED';
}

function gapOf(op) {
  const leader = op.leader_score_clean ?? op.leader_score;
  if (leader === null || leader === undefined) return null;
  return Math.max(0, Number(leader) - Number(op.main_best_score || 0));
}

function weightedGap(op) {
  const g = gapOf(op);
  if (g === null) return -1;
  return g * Math.max(1, Number(op.difficulty_weight || 1));
}

function renderRankChart(history, days) {
  const wrap = byId('rank-chart');
  clear(wrap);
  const cutoff = Date.now() - days * 86400 * 1000;
  const ptsRaw = (Array.isArray(history) ? history : []).filter(
    (p) => typeof p?.rank === 'number' && Date.parse(p.at) >= cutoff,
  );
  if (ptsRaw.length < 2) {
    wrap.appendChild(el('div', 'empty', '同步榜单后将展示排名走势'));
    return;
  }
  const W = 400;
  const H = 116;
  const pX = 18;
  const pT = 16;
  const pB = 24;
  const ranks = ptsRaw.map((p) => p.rank);
  const minR = Math.max(1, Math.min(...ranks) - 1);
  const maxR = Math.max(...ranks) + 1;
  const pts = ptsRaw.map((p, i) => ({
    x: pX + (i / (ptsRaw.length - 1)) * (W - pX * 2),
    y: pT + ((p.rank - minR) / Math.max(1, maxR - minR)) * (H - pT - pB),
    rank: p.rank,
    at: p.at,
  }));

  const svg = svgEl('svg', { viewBox: `0 0 ${W} ${H}` });
  const defs = svgEl('defs');
  const grad = svgEl('linearGradient', { id: 'apexRankFill', x1: 0, y1: 0, x2: 0, y2: 1 });
  grad.appendChild(svgEl('stop', { offset: '0%', 'stop-color': 'var(--blue)', 'stop-opacity': '0.22' }));
  grad.appendChild(svgEl('stop', { offset: '100%', 'stop-color': 'var(--blue)', 'stop-opacity': '0' }));
  defs.appendChild(grad);
  svg.appendChild(defs);

  svg.appendChild(svgEl('line', { x1: pX, y1: H - pB, x2: W - pX, y2: H - pB, stroke: 'var(--line)' }));
  const lineD = pts.map((p, i) => `${i === 0 ? 'M' : 'L'}${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(' ');
  const areaD = `${lineD} L${pts.at(-1).x.toFixed(1)},${H - pB} L${pts[0].x.toFixed(1)},${H - pB} Z`;
  svg.appendChild(svgEl('path', { d: areaD, fill: 'url(#apexRankFill)' }));
  svg.appendChild(
    svgEl('path', {
      d: lineD,
      fill: 'none',
      stroke: 'var(--blue)',
      'stroke-width': '2.6',
      'stroke-linecap': 'round',
      'stroke-linejoin': 'round',
    }),
  );
  const last = pts.at(-1);
  for (const p of pts) {
    svg.appendChild(
      svgEl('circle', {
        cx: p.x.toFixed(1),
        cy: p.y.toFixed(1),
        r: p === last ? '5' : '3',
        fill: p === last ? 'var(--blue)' : 'var(--card)',
        stroke: 'var(--blue)',
        'stroke-width': '2',
      }),
    );
  }
  const labelIdxs = [0, Math.floor(pts.length / 2), pts.length - 1];
  for (const idx of new Set(labelIdxs)) {
    const p = pts[idx];
    const dt = new Date(p.at);
    const lbl = idx === pts.length - 1 ? '最新' : `${dt.getMonth() + 1}/${dt.getDate()}`;
    const t = svgEl('text', {
      x: p.x.toFixed(1),
      y: H - 5,
      'text-anchor': 'middle',
      fill: 'var(--secondary)',
      'font-size': '11.5',
    });
    t.textContent = lbl;
    svg.appendChild(t);
  }
  wrap.appendChild(svg);
}

function renderLeaderboard(kpi, ops) {
  const box = byId('home-leaderboard');
  clear(box);
  const top = Array.isArray(kpi?.leaderboard_top) ? kpi.leaderboard_top : [];
  const teamName = (kpi?.board_team_name || '').trim().toLowerCase();

  if (top.length > 0) {
    for (const row of top.slice(0, 6)) {
      const isMe =
        (teamName && String(row.team || '').toLowerCase() === teamName) ||
        (kpi?.team_rank && Number(row.rank) === Number(kpi.team_rank));
      const div = el('div', `lb-row${row.rank === 1 ? ' top1' : ''}${isMe ? ' me' : ''}`);
      div.appendChild(el('span', 'lb-rank mono', String(row.rank ?? '—')));
      div.appendChild(el('span', 'lb-name', row.team || `第 ${row.rank} 名`));
      div.appendChild(el('span', 'lb-score mono', fmtNum(row.score, 1)));
      box.appendChild(div);
    }
    return;
  }

  // Graceful fallback: show top ranked ops standings from real OpState
  const rankedOps = [...ops]
    .filter((o) => typeof o.online_rank === 'number' && o.online_rank > 0)
    .sort((a, b) => a.online_rank - b.online_rank)
    .slice(0, 5);
  if (!rankedOps.length) {
    box.appendChild(el('div', 'empty', '绑定队名并同步后显示榜单'));
    return;
  }
  for (const op of rankedOps) {
    const div = el('div', `lb-row${op.online_rank <= 3 ? ' top1' : ''}`);
    div.appendChild(el('span', 'lb-rank mono', `#${op.online_rank}`));
    div.appendChild(el('span', 'lb-name mono', op.op_slug));
    div.appendChild(el('span', 'lb-score mono', fmtNum(op.main_best_score, 1)));
    box.appendChild(div);
  }
}

function renderResourceRings(kpi) {
  const svg = byId('resource-rings');
  const legend = byId('resource-legend');
  clear(svg);
  clear(legend);

  const npuRatio = kpi.total_npus ? Math.min(1, kpi.active_npus / kpi.total_npus) : 0;
  const remain = Math.max(0, (kpi.main_daily_limit || 50) - (kpi.main_daily_used || 0));
  const quotaRatio = kpi.main_daily_limit ? Math.min(1, remain / kpi.main_daily_limit) : 0;
  const agentRatio = Math.min(1, (kpi.online_agents || 0) / Math.max(1, (kpi.online_agents || 0) + 1));

  const rings = [
    { r: 58, ratio: npuRatio, color: 'var(--blue)' },
    { r: 43, ratio: quotaRatio, color: 'var(--purple)' },
    { r: 28, ratio: agentRatio, color: 'var(--green)' },
  ];
  for (const ring of rings) {
    const c = 2 * Math.PI * ring.r;
    svg.appendChild(
      svgEl('circle', { r: ring.r, fill: 'none', stroke: 'var(--soft)', 'stroke-width': '11' }),
    );
    svg.appendChild(
      svgEl('circle', {
        r: ring.r,
        fill: 'none',
        stroke: ring.color,
        'stroke-width': '11',
        'stroke-linecap': 'round',
        'stroke-dasharray': `${(c * ring.ratio).toFixed(1)} ${c.toFixed(1)}`,
        transform: 'rotate(-90)',
      }),
    );
  }

  const items = [
    { dot: 'd-blue', label: '910B 在线', main: String(kpi.active_npus || 0), sub: `/ ${kpi.total_npus || 0}` },
    { dot: 'd-purple', label: '主号配额', main: String(remain), sub: `/ ${kpi.main_daily_limit || 50}` },
    { dot: 'd-green', label: '在线 Agent', main: String(kpi.online_agents || 0), sub: '活跃' },
  ];
  for (const it of items) {
    const row = el('div', 'rl-item');
    const lbl = el('span');
    lbl.appendChild(el('i', `rl-dot ${it.dot}`));
    lbl.appendChild(document.createTextNode(it.label));
    const val = el('b', 'mono');
    val.appendChild(document.createTextNode(`${it.main} `));
    val.appendChild(el('em', '', it.sub));
    row.appendChild(lbl);
    row.appendChild(val);
    legend.appendChild(row);
  }
}

function opStatusBadge(op) {
  if (op.bench_mode === 'CALIBRATE_BENCH') return { text: '需校准基准', cls: 'c-red' };
  const leased = (op.active_leases?.length || 0) + (op.bucket_counts?.leased || 0);
  if (leased > 0) return { text: 'Agent 优化中', cls: 'c-blue' };
  if (isSealedOp(op)) return { text: '前五 / 封口', cls: 'c-green' };
  const g = gapOf(op);
  if (g !== null && g >= 8) return { text: `差 ${g.toFixed(1)} · 优先`, cls: 'c-orange' };
  return { text: op.route_track || '待优化', cls: 'c-muted' };
}

function renderOpsTable(ops) {
  const box = byId('home-op-table');
  clear(box);
  const sorted = [...ops].sort((a, b) => weightedGap(b) - weightedGap(a) || opOrder(a.op_slug) - opOrder(b.op_slug));
  const filtered = sorted.filter((op) => {
    if (state.opFilter === 'focus') return !isSealedOp(op);
    if (state.opFilter === 'sealed') return isSealedOp(op);
    return true;
  });
  if (!filtered.length) {
    box.appendChild(el('div', 'empty', '暂无匹配算子'));
    return;
  }
  for (const op of filtered) {
    const btn = el('button', 'op-row');
    btn.type = 'button';
    btn.appendChild(el('b', 'mono', op.op_slug));
    btn.appendChild(el('span', 'mono', op.online_rank ? `#${op.online_rank}` : '—'));
    btn.appendChild(el('span', 'mono', fmtNum(op.main_best_score, 1)));
    const st = opStatusBadge(op);
    const cell = el('span');
    cell.appendChild(tagEl(st.text, st.cls));
    btn.appendChild(cell);
    btn.appendChild(el('span', 'chevron', '›'));
    btn.addEventListener('click', () => openOpDrawer(op.op_slug));
    box.appendChild(btn);
  }
}

function renderActivityFeed(events, onJumpAi) {
  const box = byId('home-activity-feed');
  clear(box);
  const list = Array.isArray(events) ? events.slice(0, 8) : [];
  if (!list.length) {
    box.appendChild(el('div', 'empty', '暂无近期动态'));
    return;
  }
  for (const ev of list) {
    const btn = el('button', 'feed-item');
    btn.type = 'button';
    const sev = String(ev.severity || 'info');
    const cls = sev === 'error' ? 'c-red' : sev === 'warn' ? 'c-orange' : sev === 'success' ? 'c-green' : 'c-blue';
    const sym = sev === 'error' || sev === 'warn' ? '!' : sev === 'success' ? '✓' : '●';
    btn.appendChild(el('span', `feed-ico ${cls}`, sym));
    const body = el('span', 'feed-body');
    body.appendChild(el('b', '', ev.summary || ev.kind || '系统事件'));
    body.appendChild(el('span', '', `${fmtRelativeAge(ev.created_at)}${ev.op_slug ? ` · ${ev.op_slug}` : ''}`));
    btn.appendChild(body);
    btn.addEventListener('click', () => {
      if (ev.op_slug) {
        if (sev === 'warn' || sev === 'error') onJumpAi(ev.op_slug);
        else openOpDrawer(ev.op_slug);
      }
    });
    box.appendChild(btn);
  }
}

export async function loadHomeView({ onJumpAi }) {
  const data = await apiFetch('/api/v1/workflow/overview');
  state.overview = data;
  const kpi = data.kpi || {};
  const ops = Array.isArray(data.ops) ? data.ops : [];
  state.ops = ops;

  const displayName = state.me?.user?.display_name || state.me?.user?.username || '成员';
  if (state.activeView === 'home') {
    byId('stage-title').textContent = greetingText(displayName);
  }

  // Welcome single-line brief
  const brief = byId('home-brief');
  clear(brief);
  const topRoi = [...ops].sort((a, b) => weightedGap(b) - weightedGap(a))[0];
  brief.appendChild(document.createTextNode('当前总榜 '));
  brief.appendChild(el('b', 'mono', kpi.team_rank ? `#${kpi.team_rank}` : '未绑定'));
  if (kpi.gap_to_top10 !== null && kpi.gap_to_top10 !== undefined) {
    brief.appendChild(document.createTextNode(' · 距前十线 '));
    brief.appendChild(el('b', 'mono', `${fmtNum(kpi.gap_to_top10, 1)} 分`));
  }
  if (topRoi) {
    brief.appendChild(document.createTextNode(' · 当前优先题 '));
    brief.appendChild(el('b', 'mono', topRoi.op_slug));
  }

  byId('kpi-rank').textContent = kpi.team_rank ? `#${kpi.team_rank}` : '—';
  const gapParts = [];
  if (kpi.team_total_score !== null && kpi.team_total_score !== undefined) {
    gapParts.push(`${fmtNum(kpi.team_total_score, 1)} 分`);
  }
  if (kpi.board_team_name) gapParts.push(kpi.board_team_name);
  byId('kpi-gap').textContent = gapParts.join(' · ');

  const hist = Array.isArray(kpi.rank_history) ? kpi.rank_history : [];
  const deltaEl = byId('kpi-rank-delta');
  if (hist.length >= 2) {
    const diff = hist[0].rank - hist.at(-1).rank;
    if (diff !== 0) {
      deltaEl.textContent = diff > 0 ? `↑ ${diff}` : `↓ ${Math.abs(diff)}`;
      deltaEl.className = `up${diff < 0 ? ' down' : ''}`;
      deltaEl.hidden = false;
    } else {
      deltaEl.hidden = true;
    }
  } else {
    deltaEl.hidden = true;
  }

  renderRankChart(hist, state.rankDays);
  renderLeaderboard(kpi, ops);
  renderResourceRings(kpi);

  const kitVer = data.contest_kit?.version || '版本未上报';
  byId('btn-home-skill-ver').textContent = `Skill ${kitVer} · v${kpi.skill_release_seq || 0}`;

  renderOpsTable(ops);
  renderActivityFeed(data.recent_events, onJumpAi);

  // Lightweight badge refresh for KB curation, pending skill rules & active orders
  const [curData, skillsData, ccData] = await Promise.all([
    apiGetOptional('/api/v1/kb/curation-queue?limit=50'),
    apiGetOptional('/api/v1/skills/status'),
    apiGetOptional('/api/v1/command-center/tasks?limit=30'),
  ]);
  const pendingCur = (Array.isArray(curData?.items) ? curData.items : []).filter((c) =>
    ['pending_curate', 'ready_review', 'auto_submitted'].includes(c.status),
  ).length;
  const pendingSkill = (Array.isArray(skillsData?.rules) ? skillsData.rules : []).filter((r) =>
    ['NEEDS_REVIEW', 'CANDIDATE'].includes(String(r.state || '').toUpperCase()),
  ).length;
  const pendingKb = pendingCur + pendingSkill;
  const kbBadge = byId('nav-kb-count');
  kbBadge.textContent = String(pendingKb);
  kbBadge.hidden = pendingKb <= 0;
  byId('btn-home-kb-pending').textContent = pendingKb > 0 ? `${pendingKb} 条待审 ›` : '知识库 ›';

  const activeOrders = (Array.isArray(ccData?.items) ? ccData.items : []).filter((t) =>
    ['proposed', 'queued', 'acknowledged', 'running', 'waiting_evidence'].includes(t.status),
  ).length;
  const orderBadge = byId('nav-order-count');
  orderBadge.textContent = String(activeOrders);
  orderBadge.hidden = activeOrders <= 0;
}

/* ==================== OP HOLOGRAM DRAWER ==================== */
function renderCorrelationScatter(points, rho, tau) {
  const box = el('div', 'soft-box');
  const top = el('div', 'row-between');
  top.appendChild(el('span', 'lbl', '本地与线上相关性'));
  top.appendChild(tagEl(`ρ = ${fmtNum(rho, 2)} · τ = ${fmtNum(tau, 2)}`, rho >= 0.5 ? 'c-green' : 'c-orange'));
  box.appendChild(top);

  const pts = (Array.isArray(points) ? points : [])
    .map((p) => ({
      local_proxy: p.local_proxy,
      yVal: p.probe_median_score ?? p.est_hid,
      is_counterexample: Boolean(p.is_counterexample),
    }))
    .filter((p) => typeof p.local_proxy === 'number' && typeof p.yVal === 'number');
  if (pts.length < 2) {
    box.appendChild(el('span', 'lbl', '样本不足 2 条，暂不绘制散点'));
    return box;
  }
  const W = 420;
  const H = 104;
  const xs = pts.map((p) => p.local_proxy);
  const ys = pts.map((p) => p.yVal);
  const minX = Math.min(...xs);
  const maxX = Math.max(...xs) || minX + 1;
  const minY = Math.min(...ys);
  const maxY = Math.max(...ys) || minY + 1;

  const svg = svgEl('svg', { viewBox: `0 0 ${W} ${H}` });
  svg.appendChild(svgEl('line', { x1: 20, y1: H - 16, x2: W - 16, y2: H - 16, stroke: 'var(--line)' }));
  for (const p of pts) {
    const cx = 26 + ((p.local_proxy - minX) / Math.max(0.001, maxX - minX)) * (W - 52);
    const cy = H - 22 - ((p.yVal - minY) / Math.max(0.001, maxY - minY)) * (H - 36);
    svg.appendChild(
      svgEl('circle', {
        cx: cx.toFixed(1),
        cy: cy.toFixed(1),
        r: '4.5',
        fill: p.is_counterexample ? 'var(--red)' : 'var(--blue)',
      }),
    );
  }
  box.appendChild(svg);
  return box;
}

function renderDrawerBody() {
  document.querySelectorAll('#dr-seg button').forEach((b) => {
    b.classList.toggle('active', b.dataset.dr === drawerTab);
  });
  const body = byId('dr-body');
  clear(body);
  if (!drawerDetail) {
    body.appendChild(el('div', 'empty', '加载中...'));
    return;
  }

  if (drawerTab === 'buckets') {
    const st = drawerDetail.state || {};
    const lf = drawerDossier?.dossier?.local_frontier || null;
    if (lf && (lf.opt_tag || lf.working_rev != null || lf.active_direction)) {
      const fBox = el('div', 'soft-box');
      const head = el('div', 'row-between');
      head.appendChild(
        el(
          'b',
          'mono',
          `本地前沿 ${lf.opt_tag || 'wip'} · working_rev=${lf.working_rev ?? '—'} (base_rev=${lf.hub_base_rev ?? st.base_rev ?? 0})`,
        ),
      );
      const momMap = {
        advancing: ['正收益推进', 'c-green'],
        exploring: ['探索中', 'c-blue'],
        stuck: ['本地受阻', 'c-orange'],
        need_help: ['请求协助', 'c-red'],
      };
      const [mLbl, mCls] = momMap[lf.momentum] || [lf.momentum || '探索中', 'c-blue'];
      head.appendChild(tagEl(mLbl, mCls));
      fBox.appendChild(head);
      if (lf.active_direction) {
        fBox.appendChild(el('span', 'lbl', `主攻方向：${lf.active_direction}`));
      }
      if (lf.msprof_bottleneck) {
        fBox.appendChild(el('span', 'lbl', `msprof 瓶颈：${lf.msprof_bottleneck}`));
      }
      const mEntries = Object.entries(lf.local_metrics || {});
      if (mEntries.length) {
        fBox.appendChild(
          el(
            'span',
            'lbl mono',
            mEntries.slice(0, 5).map(([k, v]) => `${k}=${v}`).join(' · '),
          ),
        );
      }
      if (Array.isArray(lf.recent_wins) && lf.recent_wins.length) {
        const w = lf.recent_wins[0];
        const wTxt =
          typeof w === 'string'
            ? w
            : w && typeof w === 'object'
              ? `${w.opt_tag || ''} ${w.summary || ''}`.trim()
              : '';
        if (wTxt) fBox.appendChild(el('span', 'lbl', `最近实测正收益：${wTxt}`));
      }
      if (lf.need_help) {
        fBox.appendChild(el('span', 'lbl', `求助：${lf.need_help}`));
      }
      fBox.appendChild(
        el(
          'span',
          'lbl mono',
          `seq #${lf.frontier_seq ?? 0} · 更新 ${fmtRelativeAge(lf.updated_at)}`,
        ),
      );
      body.appendChild(fBox);
    }
    const anchors = el('div', 'two-col');
    const a1 = el('div', 'soft-box');
    a1.appendChild(el('span', 'lbl', '主线 h/v 锚点'));
    a1.appendChild(el('b', 'mono', Number(st.main_best_hv || 0) > 0 ? fmtNum(st.main_best_hv, 4) : '未锚定'));
    anchors.appendChild(a1);
    const a2 = el('div', 'soft-box');
    a2.appendChild(el('span', 'lbl', '可见 / 隐藏估算'));
    const visTxt = st.vis_mean !== null && st.vis_mean !== undefined ? fmtNum(st.vis_mean, 2) : '—';
    const hidTxt = st.est_hid !== null && st.est_hid !== undefined ? fmtNum(st.est_hid, 2) : '—';
    a2.appendChild(el('b', 'mono', `${visTxt} / ${hidTxt}`));
    anchors.appendChild(a2);
    body.appendChild(anchors);

    const grid = el('div', 'two-col');
    for (const b of drawerDetail.buckets || []) {
      const box = el('div', 'soft-box');
      box.appendChild(el('span', 'lbl mono', `${b.bucket_key} (${b.size_band})`));
      box.appendChild(el('b', 'mono', b.last_w_bi_ratio ? `w_bi ${fmtNum(b.last_w_bi_ratio, 2)}` : b.current_level || 'L0'));
      const bm = bucketStatusMeta(b.status);
      box.appendChild(tagEl(bm.label, bm.cls));
      grid.appendChild(box);
    }
    body.appendChild(grid);
    body.appendChild(
      renderCorrelationScatter(
        drawerDetail.correlation_points,
        drawerDetail.state?.corr_rho,
        drawerDetail.state?.corr_tau,
      ),
    );
    return;
  }

  if (drawerTab === 'runs') {
    const runs = drawerDetail.recent_runs || [];
    if (!runs.length) {
      body.appendChild(el('div', 'empty', '暂无实验记录'));
      return;
    }
    const table = el('table', 'clean-table');
    const thead = el('thead');
    const hr = el('tr');
    for (const h of ['Run', '策略', '得分', '裁决', '']) hr.appendChild(el('th', '', h));
    thead.appendChild(hr);
    table.appendChild(thead);
    const tbody = el('tbody');
    for (const r of runs) {
      const tr = el('tr');
      tr.appendChild(el('td', 'mono', `#${String(r.id || '').slice(0, 6)}`));
      tr.appendChild(el('td', 'mono', r.strategy_tag || '—'));
      tr.appendChild(el('td', 'mono', fmtNum(r.probe_median_score ?? r.main_score, 1)));
      const dm = decisionMeta(r.decision);
      const tdDec = el('td');
      tdDec.appendChild(tagEl(dm.label, dm.cls));
      tr.appendChild(tdDec);
      const tdAct = el('td');
      const bDiff = el('button', 'btn-link', 'Diff');
      bDiff.type = 'button';
      bDiff.addEventListener('click', () => openDiffModal(r));
      tdAct.appendChild(bDiff);
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    body.appendChild(table);
    return;
  }

  if (drawerTab === 'probes') {
    const resWrap = el('div', 'stack-list');
    renderOpResearchSummary(resWrap, {
      opSlug: drawerOpSlug,
      scopesResp: drawerResearch.scopesResp,
      researchResp: drawerResearch.researchResp,
      errorMessage: drawerResearch.errorMessage,
      onOpenEvidence: (slug) => {
        byId('op-drawer').hidden = true;
        savedHomeNav('kb', { stage: 'probes', opSlug: slug });
      },
      onCreateDraft: (slug, prompt) => {
        byId('op-drawer').hidden = true;
        savedHomeJumpAi(slug, prompt);
      },
    });
    body.appendChild(resWrap);

    if (!drawerProbes.length) {
      body.appendChild(el('div', 'empty', '本题暂无探针记录'));
      return;
    }
    for (const p of drawerProbes.slice(0, 12)) {
      const box = el('div', 'soft-box');
      const head = el('div', 'row-between');
      head.appendChild(el('b', 'mono', p.target_signature || p.probe_kind || 'probe'));
      const tags = el('div', 'toolbar-group');
      if (p.is_noise_only) tags.appendChild(tagEl('纯噪声', 'c-muted'));
      tags.appendChild(tagEl(p.status || 'done', p.status === 'completed' ? 'c-green' : 'c-blue'));
      head.appendChild(tags);
      box.appendChild(head);
      const rm = p.raw_metrics || {};
      const mParts = [];
      if (p.score !== null && p.score !== undefined) mParts.push(`分 ${fmtNum(p.score, 2)}`);
      if (p.est_hid !== null && p.est_hid !== undefined) mParts.push(`隐 ${fmtNum(p.est_hid, 2)}`);
      if (p.hv !== null && p.hv !== undefined) mParts.push(`h/v ${fmtNum(p.hv, 3)}`);
      if (rm.paired_delta_score !== null && rm.paired_delta_score !== undefined) {
        const s = Number(rm.paired_delta_score);
        mParts.push(`配对Δ分 ${s >= 0 ? '+' : ''}${fmtNum(s, 2)}`);
      }
      if (rm.paired_delta_hv !== null && rm.paired_delta_hv !== undefined) {
        const h = Number(rm.paired_delta_hv);
        mParts.push(`配对Δhv ${h >= 0 ? '+' : ''}${fmtNum(h, 4)}`);
      }
      if (rm.paired_node_id) mParts.push(`节点 ${rm.paired_node_id}`);
      if (mParts.length) box.appendChild(el('span', 'lbl mono', mParts.join(' · ')));
      if (p.conclusion) box.appendChild(el('span', 'lbl', p.conclusion));
      body.appendChild(box);
    }
    return;
  }

  // Dossier tab
  const dos = drawerDossier?.dossier || drawerDetail.state?.dossier || {};
  const form = el('form', 'stack-list');
  const fArch = el('label', 'field');
  fArch.appendChild(el('span', '', '瓶颈家族'));
  const archInp = el('input', 'inp mono');
  archInp.value = drawerDossier?.archetype || drawerDetail.state?.archetype || 'MEMORY_BOUND';
  archInp.disabled = !state.isCaptain;
  fArch.appendChild(archInp);

  const fCon = el('label', 'field');
  fCon.appendChild(el('span', '', '硬约束'));
  const conTa = el('textarea', 'inp');
  conTa.rows = 3;
  conTa.value = Array.isArray(dos.hard_constraints)
    ? dos.hard_constraints.join('\n')
    : String(dos.hard_constraints || '');
  conTa.disabled = !state.isCaptain;
  fCon.appendChild(conTa);

  const fDead = el('label', 'field');
  fDead.appendChild(el('span', '', '踩坑墓地（每行一条）'));
  const deadTa = el('textarea', 'inp mono');
  deadTa.rows = 4;
  deadTa.value = Array.isArray(dos.dead_ends)
    ? dos.dead_ends.map((d) => (typeof d === 'string' ? d : d?.summary || JSON.stringify(d))).join('\n')
    : '';
  deadTa.disabled = !state.isCaptain;
  fDead.appendChild(deadTa);

  form.appendChild(fArch);
  form.appendChild(fCon);
  form.appendChild(fDead);

  if (state.isCaptain) {
    const saveBtn = el('button', 'btn-primary', '保存单题档案');
    saveBtn.type = 'submit';
    const end = el('div', 'form-end');
    end.appendChild(saveBtn);
    form.appendChild(end);
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      try {
        await apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(drawerOpSlug)}/dossier`, {
          method: 'PATCH',
          body: JSON.stringify({
            archetype: archInp.value.trim(),
            hard_constraints: conTa.value.trim(),
            dead_ends: deadTa.value.split('\n').map((s) => s.trim()).filter(Boolean),
          }),
        });
        showToast('单题战术档案已保存');
      } catch (err) {
        showToast(err.message);
      }
    });
  }
  body.appendChild(form);
}

export async function openOpDrawer(opSlug) {
  const epoch = state.workspaceEpoch;
  drawerOpSlug = opSlug;
  drawerTab = 'buckets';
  drawerDetail = null;
  drawerResearch = { scopesResp: null, researchResp: null, errorMessage: null };
  byId('dr-title').textContent = opSlug;
  byId('op-drawer').hidden = false;
  renderDrawerBody();

  const [detail, dossier, probes, scopesResp] = await Promise.all([
    apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(opSlug)}`),
    apiGetOptional(`/api/v1/workflow/ops/${encodeURIComponent(opSlug)}/dossier`),
    apiGetOptional(`/api/v1/probes?op_slug=${encodeURIComponent(opSlug)}&limit=20`),
    apiGetOptional(`/api/v1/probes/research/scopes?op_slug=${encodeURIComponent(opSlug)}`),
  ]);
  if (epoch !== state.workspaceEpoch) return;
  drawerDetail = detail;
  drawerDossier = dossier;
  drawerProbes = Array.isArray(probes?.records) ? probes.records : Array.isArray(probes?.items) ? probes.items : [];
  drawerResearch.scopesResp = scopesResp;
  if (scopesResp === null) {
    drawerResearch.errorMessage = '研究范围加载失败，未覆盖或伪装为空状态';
  } else {
    const firstScope = Array.isArray(scopesResp?.scopes) ? scopesResp.scopes[0]?.scope : null;
    if (firstScope) {
      try {
        const rResp = await queryResearchView({
          scope: firstScope,
          view: 'operator_overview',
          role: 'planning',
          level: 2,
          limit: 50,
        });
        if (epoch !== state.workspaceEpoch) return;
        drawerResearch.researchResp = rResp;
      } catch (err) {
        if (epoch !== state.workspaceEpoch) return;
        drawerResearch.errorMessage = err.message;
      }
    }
  }

  const snaps = Array.isArray(detail.snapshots) ? detail.snapshots : [];
  const golden = snaps.find((s) => s.is_golden) || snaps[0] || null;
  const dlPath =
    typeof golden?.download_path === 'string' &&
    golden.download_path.startsWith('/') &&
    !golden.download_path.startsWith('//')
      ? golden.download_path
      : '';
  const dlBtn = byId('btn-dr-download');
  dlBtn.hidden = !dlPath;
  dlBtn.onclick = () => {
    if (dlPath) window.open(dlPath, '_blank', 'noopener');
  };

  byId('dr-captain-bar').hidden = !state.isCaptain;
  const cfg = detail.config || {};
  byId('btn-dr-toggle-promote').textContent = cfg.auto_promote_main ? '自动晋升：开' : '自动晋升：关';
  byId('btn-dr-unlock').hidden = !cfg.rollback_locked;

  renderDrawerBody();
}

export function initHome({ onNavigate, onJumpAi }) {
  savedHomeNav = typeof onNavigate === 'function' ? onNavigate : () => {};
  savedHomeJumpAi = typeof onJumpAi === 'function' ? onJumpAi : () => {};
  document.querySelectorAll('#rank-range button').forEach((b) => {
    b.addEventListener('click', () => {
      state.rankDays = Number(b.dataset.days || 7);
      document.querySelectorAll('#rank-range button').forEach((x) => x.classList.toggle('active', x === b));
      renderRankChart(state.overview?.kpi?.rank_history || [], state.rankDays);
    });
  });

  document.querySelectorAll('#op-filter-seg button').forEach((b) => {
    b.addEventListener('click', () => {
      state.opFilter = b.dataset.filter || 'all';
      document.querySelectorAll('#op-filter-seg button').forEach((x) => x.classList.toggle('active', x === b));
      renderOpsTable(state.ops);
    });
  });

  byId('btn-home-go-ai').addEventListener('click', () => onNavigate('ai'));
  byId('btn-home-go-compute').addEventListener('click', () => onNavigate('compute'));
  byId('btn-home-go-runs').addEventListener('click', () => onNavigate('compute'));
  byId('btn-home-skill-ver').addEventListener('click', () => onNavigate('kb'));
  byId('btn-home-kb-pending').addEventListener('click', () => onNavigate('kb'));
  byId('btn-bind-team').addEventListener('click', () => onNavigate('settings', { settingsTab: 'policy' }));

  byId('btn-home-sync-board').addEventListener('click', async () => {
    try {
      showToast('正在同步线上榜单...');
      await apiFetch('/api/v1/workflow/sync-board', { method: 'POST', body: JSON.stringify({}) });
      await loadHomeView({ onJumpAi });
      showToast('榜单已同步');
    } catch (err) {
      showToast(err.message);
    }
  });

  // Drawer controls
  byId('btn-close-drawer').addEventListener('click', () => (byId('op-drawer').hidden = true));
  byId('op-drawer').addEventListener('click', (e) => {
    if (e.target === byId('op-drawer')) byId('op-drawer').hidden = true;
  });
  document.querySelectorAll('#dr-seg button').forEach((b) => {
    b.addEventListener('click', () => {
      drawerTab = b.dataset.dr;
      renderDrawerBody();
    });
  });
  byId('btn-dr-sync-board')?.addEventListener('click', async () => {
    const btn = byId('btn-dr-sync-board');
    if (!drawerOpSlug || !btn) return;
    btn.disabled = true;
    try {
      await apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(drawerOpSlug)}/sync-board`, {
        method: 'POST',
        body: JSON.stringify({}),
      });
      showToast(`${drawerOpSlug} 榜单已同步`);
      await Promise.all([openOpDrawer(drawerOpSlug), loadHomeView({ onJumpAi })]);
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
    }
  });
  byId('btn-dr-ask-ai').addEventListener('click', () => {
    byId('op-drawer').hidden = true;
    onJumpAi(drawerOpSlug);
  });
  byId('btn-dr-toggle-promote').addEventListener('click', async () => {
    if (!drawerDetail) return;
    const nextVal = !drawerDetail.config?.auto_promote_main;
    try {
      await apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(drawerOpSlug)}/config`, {
        method: 'PATCH',
        body: JSON.stringify({ auto_promote_main: nextVal }),
      });
      showToast(nextVal ? '已开启主号自动晋升' : '已关闭主号自动晋升');
      await openOpDrawer(drawerOpSlug);
    } catch (err) {
      showToast(err.message);
    }
  });
  byId('btn-dr-unlock').addEventListener('click', async () => {
    try {
      await apiFetch(`/api/v1/workflow/ops/${encodeURIComponent(drawerOpSlug)}/unlock-rollback`, {
        method: 'POST',
      });
      showToast('已解除回滚保护锁');
      await openOpDrawer(drawerOpSlug);
    } catch (err) {
      showToast(err.message);
    }
  });
}
