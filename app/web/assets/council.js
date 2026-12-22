import { renderMarkdown } from './markdown.js?v=1';

const roles = {
  commander: ['凌峰', '总指挥', 'ling', '阿峰', '总指挥'],
  supervisor: ['知衡', '单题监督', 'heng', '监督'],
  probe_analyst: ['回声', '探针分析', 'echo', '探针'],
};
const all = Object.keys(roles);
const choices = { ...roles, all: ['全体', '回声、知衡独立分析，凌峰汇总', 'ling'] };
const states = {
  queued: '排队中',
  running: '正在分析',
  completed: '已完成',
  partial: '部分成员未回复',
  failed: '本轮未完成',
  stale: '依据已变化，请重新讨论',
  cancelled: '已停止',
};
const ongoing = (r) => ['queued', 'running'].includes(r?.status);
const names = (ids) => ids.map((id) => '@' + roles[id][0]).join(' ');
const time = (at) =>
  new Date(at).toLocaleString('zh-CN', {
    month: 'numeric',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });

function parse(text, selected) {
  const ids = new Set();
  const question = text
    .replace(/(凌峰|阿峰|总指挥|知衡|监督|回声|探针|全体)(?=[@＠])/gu, '$1 ')
    .replace(/(^|\s)[@＠](凌峰|阿峰|总指挥|知衡|监督|回声|探针|全体)/gu, (_, space, name) => {
      const id = all.find((k) => roles[k].includes(name));
      for (const k of id ? [id] : all) ids.add(k);
      return space;
    })
    .trim();
  return { question, participants: ids.size ? [...ids] : selected };
}

function requestId() {
  const b = crypto.getRandomValues(new Uint8Array(16));
  b[6] = (b[6] & 15) | 64;
  b[8] = (b[8] & 63) | 128;
  return Array.from(
    b,
    (n, i) => ([4, 6, 8, 10].includes(i) ? '-' : '') + n.toString(16).padStart(2, '0'),
  ).join('');
}

export function initCouncil({ apiFetch, byId, makeEl: el, showToast, state }) {
  const $ = (id) => byId('co-' + id);
  const input = $('input'),
    log = $('log'),
    picker = $('picker');
  const api = (path, method = 'GET', body) =>
    apiFetch('/api/v1/council' + path, {
      method,
      body: JSON.stringify(body),
      headers: {
        'X-Apex-Council': [
          state.me.user.user_id,
          state.activeWorkspace.space_id,
          state.activeWorkspace.team_id,
        ].join('/'),
      },
    });
  const drafts = new Map(),
    remembered = new Map();
  let data,
    topic = { op_slug: '', bucket_key: '' },
    selected = ['commander'],
    poll,
    busy = false;
  let menu = [],
    index = 0,
    match,
    previous = '',
    generation = 0;
  const scope = () => JSON.stringify(topic);
  const draftKey = () => scope() + (data?.thread_id || '');
  const active = () => data?.rounds.at(-1);
  const version = () => ({ revision: data.revision, evidence: data.evidence });
  const path = () => '/threads/' + data.thread_id;
  const visible = () => state.activeTab === 'commander' && !byId('council').hidden;
  const save = () => {
    if (data) drafts.set(draftKey(), { text: input.value, selected });
  };

  function avatar(k, face) {
    const img = el('img');
    img.alt = '';
    img.src = '/manage/assets/' + (face || roles[k][2]) + '.png?v=1';
    return img;
  }
  function button(label, action) {
    const b = el('button', '', label);
    b.type = 'button';
    b.onclick = action;
    return b;
  }
  function chooseRecipients(ids) {
    selected = ids;
    input.value = parse(input.value, ids).question;
    picker.hidden = true;
    people();
    input.focus();
  }
  function people() {
    const ids = parse(input.value, selected).participants;
    $('people').replaceChildren(
      ...all.map((k) => {
        const b = button(roles[k][0], () => {
          const chosen = ids.includes(k) ? ids.filter((x) => x !== k) : [...ids, k];
          chooseRecipients(chosen.length ? chosen : [k]);
        });
        b.title = roles[k][1];
        b.prepend(avatar(k));
        b.setAttribute('aria-pressed', ids.includes(k));
        return b;
      }),
    );
    $('people').append(
      button('全体', () => {
        chooseRecipients(all);
      }),
    );
  }
  function controls() {
    const pending = ongoing(active());
    for (const id of ['op', 'bucket', 'thread', 'new', 'delete', 'edit', 'forget', 'mention', 'send'])
      $(id).disabled = busy || !data;
    $('delete').hidden = !data?.thread_id;
    input.disabled = !data || busy;
    $('people').inert = input.disabled;
    $('send').textContent = pending ? '停止' : '发送 ↑';
    $('status').textContent = !data
      ? '正在连接…'
      : pending
        ? states[active().status] + ' · ' + names(active().participants)
        : '个人会话 · 仅提供建议';
  }
  function select(id, list, value, placeholder) {
    $(id).replaceChildren(
      ...(placeholder ? [new Option(placeholder, '')] : []),
      ...list.map((x) => new Option(x.title || x, x.id || x)),
    );
    $(id).value = value || '';
  }
  function facts(f) {
    const box = el('div', 'co-source');
    for (const x of f.standings)
      box.append(el('div', '', x.op + ' · rev ' + x.rev + ' · ' + x.score + ' 分'));
    if (f.bucket_state)
      box.append(
        el('div', '', f.bucket + ' · ' + f.bucket_state.level + ' · ' + f.bucket_state.status),
      );
    for (const x of f.runs || [])
      box.append(
        el(
          'div',
          '',
          '实验 ' +
            x.id.slice(0, 8) +
            ' · ' +
            (x.strategy || x.decision) +
            ' · ' +
            (x.proxy ?? '无本地分'),
        ),
      );
    for (const x of f.probes || [])
      box.append(el('div', '', '探针 ' + x.id.slice(0, 8) + ' · ' + (x.score ?? '无实测分')));
    if (!box.childElementCount) box.append('还没有可用记录');
    box.append(
      el(
        'div',
        '',
        '知识版本 ' + f.knowledge.head_seq + ' · 撤销版本 ' + f.knowledge.invalidation_epoch,
      ),
    );
    return box;
  }
  function renderRound(r) {
    const box = el('article'),
      pending = ongoing(r);
    box.id = 'round-' + r.id;
    box.append(
      el('small', 'co-me', names(r.participants) + '  ·  ' + time(r.created_at)),
      el('div', 'co-question', r.question),
    );
    if (!r.current) box.append(el('small', 'co-hint', '历史版本 · 不再带入后续对话'));
    if (pending) {
      const line = el('div', 'co-answer');
      for (const id of r.participants) line.append(avatar(id, id === 'commander' ? 'focus' : null));
      line.append(states[r.status] + '…');
      box.append(line);
    }
    for (const a of r.result.answers || []) {
      const k = a.role,
        [name, title] = roles[k];
      const line = el('div', 'co-answer'),
        body = el('div', 'co-answer-body');
      const head = el('div', 'co-answer-head');
      head.append(
        el('b', 'co-answer-name', name),
        el('small', 'co-answer-meta', title + ' · ' + time(r.result.finished_at)),
      );
      line.append(avatar(k, k === 'commander' ? (a.error ? 'paused' : 'smile') : null), body);
      const answerText = String(a.text || '');
      body.append(
        head,
        answerText.trim()
          ? renderMarkdown(answerText.slice(0, 16000), { className: 'md-rich co-answer-md' })
          : el('p', 'co-hint', a.error || ''),
      );
      if (a.text) {
        const detail = el('details');
        detail.append(
          el(
            'summary',
            '',
            '查看依据 · ' + (a.history?.length || 0) + ' 轮前文' + (a.used_note ? ' · 个人约定' : ''),
          ),
        );
        detail.append(
          el(
            'div',
            '',
            a.model +
              (a.shared_profile ? ' · 复用总指挥配置' : '') +
              ' · 证据 ' +
              r.evidence.slice(0, 8) +
              ' · 记忆 v' +
              r.revision,
          ),
        );
        for (const h of a.history || []) {
          const ref = data.rounds.find((t) => t.id === h.id);
          detail.append(
            button(
              (h.excerpt ? '摘录' : '原文') + ' · ' + (ref?.question.slice(0, 24) || h.id.slice(0, 8)),
              () => byId('round-' + h.id)?.scrollIntoView({ block: 'center' }),
            ),
          );
        }
        detail.append(facts(r.result.sources));
        body.append(detail);
      }
      body.append(
        button('回复 ' + name, () => {
          chooseRecipients([k]);
        }),
      );
      box.append(line);
    }
    if (!pending && r.status !== 'completed') {
      box.append(
        el('small', 'co-hint', states[r.status] + ' · 本轮不进入追问'),
        button('重新讨论', () => {
          if (input.value && !confirm('替换当前草稿？')) return;
          input.value = r.question;
          selected = r.participants;
          people();
          input.focus();
        }),
      );
    }
    return box;
  }
  function renderCurrent() {
    const root = $('current'), slug = topic.op_slug, op = state.opConfigMap.get(slug);
    const row = (data.sources.standings || []).find(x => x.op === slug);
    root.replaceChildren(el('h3', '', slug ? '当前算子' : '全局总览'));
    if (!slug) { root.append(el('small', '', '选择算子可查看单题指标')); return; }
    const stats = el('div', 'co-stats');
    for (const [label,val] of [['排名',op?.online_rank ? '#'+op.online_rank : '—'],['最高分',row?.score ?? op?.main_best_score ?? '—'],['相关性 ρ',op?.corr_rho?.toFixed?.(2) ?? '—']]) { const cell=el('div'); cell.append(el('small','',label),el('b','',val)); stats.append(cell); }
    root.append(el('strong','',op?.display_name || slug),stats);
  }
  function render() {
    renderCurrent();
    select('op', data.ops, topic.op_slug, '全局总览');
    select('bucket', data.buckets, topic.bucket_key, '全部分桶');
    $('bucket').hidden = !data.buckets.length;
    select('thread', data.threads, data.thread_id, data.threads.length ? '' : '新会话');
    $('topic').textContent =
      (topic.op_slug || '全局总览') +
      (topic.bucket_key ? ' / ' + topic.bucket_key : '') +
      ' · ' +
      data.evidence.slice(0, 8);
    $('note').textContent = data.note
      ? (data.note_current ? '' : '依据已变化，待重新确认\n') + data.note
      : '还没有约定';
    $('edit').textContent = data.note ? '编辑并确认' : '添加约定';
    $('forget').hidden = !data.note;
    $('facts').replaceChildren(facts(data.sources));
    const fingerprint = JSON.stringify([
      draftKey(),
      data.evidence,
      data.revision,
      data.rounds.map((r) => [r.id, r.status]),
    ]);
    if (previous !== fingerprint) {
      const follow = log.scrollHeight - log.scrollTop - log.clientHeight < 90 || !previous;
      previous = fingerprint;
      log.replaceChildren(...data.rounds.map(renderRound));
      if (data.truncated) log.prepend(el('small', '', '显示最近 50 轮'));
      if (!data.rounds.length) {
        const welcome = el('div', 'co-welcome');
        welcome.append(
          avatar('commander'),
          el('h2', '', '我是凌峰，你的总指挥。'),
          el('p', '', '想先讨论哪道题？可以单独问我，也可以邀请知衡和回声一起分析。'),
        );
        for (const [k, label] of [
          ['supervisor', '知衡 · 复核实验条件'],
          ['probe_analyst', '回声 · 核对探针结果'],
        ]) {
          const b = button(label, () => {
            chooseRecipients([k]);
          });
          b.prepend(avatar(k));
          welcome.append(b);
        }
        log.append(welcome);
      }
      if (follow) log.scrollTop = log.scrollHeight;
    }
    people();
  }

  async function refresh(id = remembered.get(scope()), restore = false) {
    const params = new URLSearchParams(topic);
    if (id) params.set('thread_id', id);
    const token = ++generation;
    const next = await api('?' + params);
    if (token !== generation) return;
    data = next;
    if (retry && data.rounds.some((r) => r.request_id === retry.id)) retry = null;
    remembered.set(scope(), data.thread_id);
    if (restore) {
      const last = data.rounds.at(-1);
      const draft = drafts.get(draftKey());
      input.value = draft?.text || '';
      selected = draft?.selected || last?.participants || ['commander'];
      previous = '';
      picker.hidden = true;
    }
    render();
  }
  async function run(fn) {
    if (busy) return;
    clearTimeout(poll);
    generation++;
    busy = true;
    controls();
    try {
      await fn();
    } catch (e) {
      showToast(e.message, 'error');
      if (e.status === 409) await refresh().catch(() => {});
      if ([403, 404].includes(e.status)) {
        data = null;
        remembered.delete(scope());
        log.replaceChildren();
        $('thread').replaceChildren();
        if (e.status === 403) {
          drafts.clear();
          remembered.clear();
          $('topic').replaceChildren();
          $('value').value = '';
        }
        $('note').replaceChildren();
        $('facts').replaceChildren();
        input.value = '';
        previous = '';
      }
    } finally {
      busy = false;
      controls();
      if (!data) {
        $('status').textContent = '加载失败';
        $('send').textContent = '重试';
        $('send').disabled = false;
      }
      schedulePoll();
    }
  }
  function schedulePoll() {
    clearTimeout(poll);
    if (ongoing(active()))
      poll = setTimeout(async () => {
        if (!visible() || busy) return;
        const token = generation + 1;
        try {
          await refresh();
        } catch (e) {
          if (token !== generation) return;
          if (e.status === 403 || e.status === 404) return run(() => refresh());
          showToast('会话连接中断，正在重试', 'warn');
        }
        if (token === generation) {
          controls();
          schedulePoll();
        }
      }, 1800);
  }
  function switchTo(next, id) {
    save();
    run(async () => {
      topic = next;
      data = null;
      previous = '';
      log.replaceChildren();
      $('note').replaceChildren();
      $('facts').replaceChildren();
      input.value = '';
      await refresh(id, true);
    });
  }
  $('op').onchange = () => switchTo({ op_slug: $('op').value, bucket_key: '' });
  $('bucket').onchange = () => switchTo({ ...topic, bucket_key: $('bucket').value });
  $('thread').onchange = () => switchTo(topic, $('thread').value);
  async function create() {
    const { thread_id } = await api('/threads', 'POST', topic);
    return thread_id;
  }
  async function ensure() {
    if (!data.thread_id) {
      data.thread_id = await create();
      remembered.set(scope(), data.thread_id);
      drafts.delete(scope());
    }
  }
  $('new').onclick = () =>
    run(async () => {
      save();
      const id = await create();
      if (!data.thread_id) drafts.delete(scope());
      await refresh(id, true);
    });
  const info = $('info');
  function toggle(open) {
    info.hidden = !open;
    $('toggle').setAttribute('aria-expanded', open);
  }
  toggle(!matchMedia('(max-width: 980px)').matches);
  $('toggle').onclick = () => toggle(info.hidden);

  function confirmChange(title, description, value, callback) {
    const dialog = $('confirm');
    $('title').textContent = title;
    $('explain').textContent = description;
    $('value').hidden = value === null;
    $('value').required = value !== null;
    $('value').value = value || '';
    dialog.returnValue = '';
    dialog.onclose = () => {
      if (dialog.returnValue === 'ok') run(() => callback($('value').value.trim()));
    };
    dialog.showModal();
  }
  $('delete').onclick = () => {
    const target = path(),
      key = draftKey();
    confirmChange(
      '删除当前会话？',
      '本次会话的所有轮次将被删除。个人约定仍然保留。',
      null,
      async () => {
        await api(target, 'DELETE');
        drafts.delete(key);
        remembered.delete(scope());
        await refresh(null, true);
      },
    );
  };
  function memory(value, fromInput = false) {
    const v = version();
    const forget = value === null;
    confirmChange(
      forget ? '忘记个人约定？' : '确认记住这条约定',
      forget
        ? '以后不再引用，历史消息仍会保留。'
        : $('topic').textContent + ' · 仅本人在此范围内沿用，确认后会替换原约定并重新开始上下文。',
      value,
      async (note) => {
        if (!forget && !note) return;
        await ensure();
        await api(path() + '/memory', 'PUT', { ...v, note, confirmed: true });
        if (fromInput) input.value = '';
        await refresh();
        showToast(forget ? '已忘记' : '已记住');
      },
    );
  }
  $('edit').onclick = () => memory(data.note);
  $('forget').onclick = () => memory(null);

  let retry;
  function send() {
    if (!data || busy) return;
    picker.hidden = true;
    if (ongoing(active()))
      return run(async () => {
        await api('/rounds/' + active().id + '/cancel', 'POST');
        retry = null;
        await refresh();
      });
    const message = parse(input.value, selected);
    const note = message.question.match(/^记住[：:]\s*([\s\S]+)/u);
    if (note) {
      if (note[1].length > 500) return showToast('个人约定最多 500 字', 'warn');
      return memory(note[1], true);
    }
    if (/(^|\s)[@＠]/u.test(message.question)) return showToast('请从点名列表选择顾问', 'warn');
    if (!message.question) {
      selected = message.participants;
      input.value = '';
      people();
      return;
    }
    run(async () => {
      await ensure();
      const body = { ...version(), ...message };
      const key = draftKey() + JSON.stringify(body);
      if (retry?.key !== key) retry = { key, id: requestId() };
      await api(path() + '/rounds', 'POST', { ...body, request_id: retry.id });
      retry = null;
      selected = message.participants;
      input.value = '';
      save();
      previous = '';
      await refresh();
    }).then(() => input.focus());
  }
  $('send').onclick = () => (data ? send() : run(() => refresh(undefined, true)));
  function choose(id) {
    input.setRangeText('@' + choices[id][0] + ' ', match.index, match.end, 'end');
    picker.hidden = true;
    input.focus();
    people();
  }
  function suggest() {
    people();
    const before = input.value.slice(0, input.selectionStart);
    const m = before.match(/(?<!\S)[@＠]([^\s@＠]*)$/u);
    picker.hidden = true;
    if (!m) return;
    match = { index: m.index, end: before.length };
    menu = Object.keys(choices).filter((id) => choices[id].some((x) => x.startsWith(m[1])));
    if (!menu.length) return;
    index = 0;
    picker.hidden = false;
    picker.replaceChildren(
      ...menu.map((id) => {
        const [name, desc] = choices[id];
        const b = button(name, () => choose(id));
        b.setAttribute('role', 'option');
        b.id = 'co-choice-' + id;
        if (id !== 'all') b.prepend(avatar(id));
        b.append(el('small', '', desc));
        return b;
      }),
    );
    highlight();
  }
  function highlight() {
    input.setAttribute('aria-activedescendant', 'co-choice-' + menu[index]);
    [...picker.children].forEach((b, i) => b.setAttribute('aria-selected', i === index));
  }
  input.onfocus = () => {
    if (matchMedia('(max-width: 650px)').matches)
      input.closest('.co-compose').scrollIntoView({ block: 'nearest' });
  };
  input.oninput = (e) => {
    if (!e.isComposing) suggest();
  };
  input.setAttribute('aria-controls', 'co-picker');
  input.setAttribute('aria-autocomplete', 'list');
  input.oncompositionend = suggest;
  input.onkeydown = (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if (!picker.hidden) {
      if (e.key === 'Escape') {
        picker.hidden = true;
        return;
      }
      if (['ArrowUp', 'ArrowDown'].includes(e.key)) {
        e.preventDefault();
        index = (index + (e.key === 'ArrowUp' ? -1 : 1) + menu.length) % menu.length;
        highlight();
        return;
      }
      if (['Tab', 'Enter'].includes(e.key)) {
        e.preventDefault();
        choose(menu[index]);
        return;
      }
    }
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      if (!ongoing(active())) send();
    }
  };
  $('mention').onclick = () => {
    input.focus();
    input.setRangeText(
      (/\S$/.test(input.value.slice(0, input.selectionStart)) ? ' ' : '') + '@',
      input.selectionStart,
      input.selectionEnd,
      'end',
    );
    suggest();
  };
  document.addEventListener('pointerdown', (e) => {
    if (!picker.contains(e.target) && e.target !== $('mention')) picker.hidden = true;
  });
  return {
    openOperator: (op_slug) => {
      if (busy) return false;
      switchTo({ op_slug, bucket_key: '' });
      return true;
    },
    open: () => {
      if (data && document.activeElement === input) return;
      run(() => refresh(remembered.get(scope()), !data));
    },
  };
}
