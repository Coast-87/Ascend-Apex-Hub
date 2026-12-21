const $ = (id) => document.getElementById(id);
let days = 7,
  history = [];
const colors = ['#057eff', '#9454ff', '#08c79b'];

function svg(tag, attrs) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  return node;
}
function chart() {
  const holder = $('rank-chart'),
    labels = $('rank-labels');
  const samples = history.filter((x) => Date.parse(x.at) >= Date.now() - days * 86400000);
  holder.replaceChildren();
  labels.replaceChildren();
  $('rank-change').textContent = '';
  if (samples.length < 2) {
    holder.textContent = samples.length ? '已有一次同步，等待下一条排名记录' : '这段时间还没有榜单记录';
    return;
  }
  const ranks = samples.map((x) => x.rank);
  const lo = Math.min(...ranks),
    hi = Math.max(...ranks),
    change = ranks[0] - ranks.at(-1);
  const delta = $('rank-change');
  delta.textContent = change ? (change > 0 ? '↑ ' : '↓ ') + Math.abs(change) : '持平';
  delta.classList.toggle('down', change < 0);
  const plot = svg('svg', {
    viewBox: '0 0 600 110',
    preserveAspectRatio: 'none',
    role: 'img',
    'aria-label': '排名从第 ' + ranks[0] + ' 到第 ' + ranks.at(-1),
  });
  const grad = svg('linearGradient', { id: 'under-line', x1: 0, y1: 0, x2: 0, y2: 1 });
  for (const i of [0, 1])
    grad.append(svg('stop', { offset: i, 'stop-color': colors[0], 'stop-opacity': i ? 0 : 0.17 }));
  plot.append(grad);
  const start = Date.parse(samples[0].at),
    duration = Date.parse(samples.at(-1).at) - start;
  const points = samples.map((x) => [
    5 + (585 * (Date.parse(x.at) - start)) / Math.max(duration, 1),
    hi === lo ? 55 : 11 + (84 * (x.rank - lo)) / (hi - lo),
  ]);
  const line = 'M' + points.join(' L');
  for (const y of [12, 40, 68, 96])
    plot.append(
      svg('path', {
        d: 'M0 ' + y + ' H600',
        stroke: 'currentColor',
        'stroke-dasharray': '3 4',
        opacity: 0.14,
      }),
    );
  plot.append(
    svg('path', { d: line + ' V110 H5 Z', fill: 'url(#under-line)' }),
    svg('path', {
      d: line,
      fill: 'none',
      stroke: colors[0],
      'stroke-width': 3,
      'stroke-linejoin': 'round',
      'vector-effect': 'non-scaling-stroke',
    }),
  );
  for (const [i, [cx, cy]] of points.entries()) {
    const last = i === points.length - 1;
    const dot = svg('circle', { cx, cy, r: last ? 5 : 4, fill: colors[0], opacity: last ? 1 : 0 });
    const title = svg('title', {});
    title.textContent = new Date(samples[i].at).toLocaleString() + ' · #' + ranks[i];
    dot.append(title);
    plot.append(dot);
  }
  holder.append(plot);
  const count = Math.min(6, samples.length);
  for (let i = 0; i < count; i++) {
    const label = document.createElement('span');
    const d = new Date(start + (duration * i) / (count - 1));
    label.textContent =
      days === 1 ? d.toTimeString().slice(0, 5) : d.getMonth() + 1 + '/' + d.getDate();
    labels.append(label);
  }
}

export function renderOverview(k) {
  history = k.rank_history || [];
  $('rank-title').textContent = k.estimated_rank ? '战队排名估算' : '战队总排名';
  chart();
  const rings = $('resource-rings'),
    values = $('resource-values');
  rings.replaceChildren();
  values.replaceChildren();
  const items = [
    ['在线 NPU', k.active_npus, k.total_npus],
    ['认领中 / 在线 Agent', k.leased_agents, k.online_agents],
    [
      '主号剩余额度',
      k.main_daily_limit == null ? null : Math.max(0, k.main_daily_limit - k.main_daily_used),
      k.main_daily_limit,
    ],
  ];
  items.forEach(([label, n, total], i) => {
    const radius = 70 - 18 * i,
      rate = total ? Math.max(0, Math.min(1, n / total)) : 0;
    const attrs = { cx: 80, cy: 80, r: radius, fill: 'none', stroke: colors[i], 'stroke-width': 14 };
    rings.append(svg('circle', { ...attrs, opacity: 0.12 }));
    if (rate)
      rings.append(
        svg('circle', {
          ...attrs,
          pathLength: 100,
          'stroke-dasharray': rate * 100 + ' 100',
          'stroke-linecap': 'round',
          transform: 'rotate(-90 80 80)',
        }),
      );
    const row = document.createElement('div'),
      b = document.createElement('b');
    b.textContent = (n ?? '—') + ' / ' + (total ?? '—');
    row.append(label, b);
    values.append(row);
  });
}
export function initWorkbench(activate) {
  document
    .querySelectorAll('.nav-tab')
    .forEach((b) =>
      b.prepend(
        document
          .querySelector('.mobile-nav-item[data-tab="' + b.dataset.tab + '"] svg')
          .cloneNode(true),
      ),
    );
  const icons = [
    'M2 12h5l3-8 4 16 3-8h5',
    'M6 5h12v16H6z M9 5V2h6v3 M9 10h6 M9 15h6',
    'M6 6v12 M6 12q12 0 12-6 M4 4a2 2 0 1 0 4 0a2 2 0 1 0-4 0 M16 4a2 2 0 1 0 4 0a2 2 0 1 0-4 0 M4 20a2 2 0 1 0 4 0a2 2 0 1 0-4 0',
  ];
  document.querySelectorAll('[data-jump]').forEach((b, i) => {
    if (b.dataset.dest) {
      const mark = svg('svg', {
        viewBox: '0 0 24 24',
        stroke: 'currentColor',
        'stroke-width': 1.8,
        fill: 'none',
        'aria-hidden': true,
      });
      mark.append(svg('path', { d: icons[i] }));
      b.prepend(mark);
    }
    b.onclick = () => {
      activate(b.dataset.jump);
      if (b.dataset.dest) $(b.dataset.dest)?.closest('.panel-card')?.scrollIntoView({ block: 'start' });
    };
  });
  $('rank-range').onclick = (e) => {
    if (!e.target.dataset.days) return;
    days = Number(e.target.dataset.days);
    for (const b of $('rank-range').children) b.setAttribute('aria-pressed', b === e.target);
    chart();
  };
}
