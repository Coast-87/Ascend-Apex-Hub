import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { resetWorkspaceState, state } from '../app/web/assets/v3/api.js';
import { loadResearchPage, renderResearchToolbar } from '../app/web/assets/v3/research.js';
import { buildServerScoringView } from '../app/web/assets/v3/scoring.js';
import { summarizeAttributeCoverage } from '../app/web/assets/v3/probe-review.js';
import {
  classifyReserveResponse,
  verifyCompleteResponse,
} from '../app/web/assets/v3/probe-tasks.js';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

test('D04: classifyReserveResponse handles all 5 actions and never completes existing_record.id', () => {
  const proceed = classifyReserveResponse({
    action: 'PROCEED',
    probe: { id: 'p-new-1' },
  });
  assert.equal(proceed.canComplete, true);
  assert.equal(proceed.probeId, 'p-new-1');

  const resumed = classifyReserveResponse({
    action: 'RESERVED',
    probe: { id: 'p-own-2' },
  });
  assert.equal(resumed.canComplete, true);
  assert.equal(resumed.probeId, 'p-own-2');
  assert.equal(resumed.kind, 'resumed');

  const reused = classifyReserveResponse({
    action: 'DUPLICATE_REUSED',
    existing_record: { id: 'p-old-99', score: 71.2 },
    existing_facts: [{ status: 'verified', fact_text: 'old fact' }],
  });
  assert.equal(reused.canComplete, false);
  assert.equal(reused.probeId, null);
  assert.equal(reused.kind, 'reused');
  assert.equal(reused.existingRecord.id, 'p-old-99');

  const inFlight = classifyReserveResponse({
    action: 'IN_FLIGHT_WAIT',
    in_flight_record: { id: 'p-run-3', author_name: 'peer' },
  });
  assert.equal(inFlight.canComplete, false);
  assert.equal(inFlight.probeId, null);
  assert.equal(inFlight.kind, 'in_flight');

  const capped = classifyReserveResponse({
    action: 'SOFT_PROBE_CAP_REACHED',
    message: 'cap reached',
  });
  assert.equal(capped.canComplete, false);
  assert.equal(capped.probeId, null);
  assert.equal(capped.kind, 'budget_cap');

  // Missing probe.id even on PROCEED must NOT claim success or fall back to existing_record.id
  const missingId = classifyReserveResponse({
    action: 'PROCEED',
    existing_record: { id: 'should-never-use' },
  });
  assert.equal(missingId.canComplete, false);
  assert.equal(missingId.probeId, null);
  assert.equal(missingId.kind, 'error');
});

test('D04: verifyCompleteResponse requires matching server-confirmed probe_id, op_slug, and status', () => {
  assert.equal(
    verifyCompleteResponse(
      { probe: { id: 'p-1', op_slug: '01-concatd', status: 'completed' } },
      'p-1',
      '01-concatd',
    ).ok,
    true,
  );
  assert.equal(
    verifyCompleteResponse(
      { probe: { id: 'p-other', op_slug: '01-concatd', status: 'completed' } },
      'p-1',
      '01-concatd',
    ).ok,
    false,
  );
  assert.equal(
    verifyCompleteResponse(
      { probe: { id: 'p-1', op_slug: '02-other', status: 'completed' } },
      'p-1',
      '01-concatd',
    ).ok,
    false,
  );
  assert.equal(
    verifyCompleteResponse(
      { probe: { id: 'p-1', op_slug: '01-concatd', status: 'reserved' } },
      'p-1',
      '01-concatd',
    ).ok,
    false,
  );
});

test('H11: summarizeAttributeCoverage separates attributes and never fabricates percentage', () => {
  const cov = summarizeAttributeCoverage({
    scope: { platform: 'p', competition_id: 'c', problem_id: '1', op_slug: 'demo' },
    items: [
      {
        kind: 'claim',
        attribute: 'totalNum',
        usable_as_confirmed: true,
        verdict: 'confirmed',
        acceptance: 'accepted',
        value_state: 'VALUE',
      },
      {
        kind: 'claim',
        attribute: 'dtype',
        usable_as_confirmed: false,
        verdict: 'unknown',
        acceptance: 'pending',
        value_state: 'UNTESTED',
      },
      {
        kind: 'claim',
        attribute: 'stride',
        usable_as_confirmed: false,
        verdict: 'range',
        acceptance: 'accepted',
        value_state: 'VALUE',
      },
      {
        kind: 'claim',
        attribute: 'mask',
        usable_as_confirmed: false,
        verdict: 'conflict',
        acceptance: 'pending',
        value_state: 'CONFLICT',
        conflicts: ['c-alt'],
      },
    ],
  });
  assert.equal(cov.showPercentage, false);
  assert.equal(cov.conflicts, 1);
  assert.equal(cov.attributes.length, 4);
  const byAttr = Object.fromEntries(cov.attributes.map((a) => [a.attribute, a]));
  assert.equal(byAttr.totalNum.confirmed, 1);
  assert.equal(byAttr.dtype.untested, 1);
  assert.equal(byAttr.stride.range, 1);
  assert.equal(byAttr.mask.conflict, 1);
});

test('H11: resetWorkspaceState increments workspaceEpoch and clears stale caches', () => {
  const before = state.workspaceEpoch;
  state.ops = [{ op_slug: 'stale-op' }];
  state.researchCache.scopes = [{ scope: { op_slug: 'stale-op' } }];
  state.probeOverview = { tasks: [{ task_id: 't1' }] };
  const after = resetWorkspaceState();
  assert.equal(after, before + 1);
  assert.deepEqual(state.ops, []);
  assert.deepEqual(state.researchCache.scopes, []);
  assert.equal(state.probeOverview, null);
});

test('D06 & H11 static checks: cache-busting coordinated, legacy commander copy retired, no scoring formulas in JS', () => {
  const html = fs.readFileSync(path.join(ROOT, 'app/web/index.html'), 'utf8');
  assert.match(html, /apex-v3\.css\?v=10/);
  assert.match(html, /v3\/main\.js\?v=12/);

  const legacyCmd = fs.readFileSync(path.join(ROOT, 'app/web/assets/commander.js'), 'utf8');
  assert.equal(legacyCmd.includes('X-Ray 不设门禁'), false);
  assert.equal(legacyCmd.includes('探针分析师会自动更新本题权重图'), false);
  assert.equal(legacyCmd.includes("await apiFetch('/api/v1/probes/complete'"), false);

  const scoringJs = fs.readFileSync(path.join(ROOT, 'app/web/assets/v3/scoring.js'), 'utf8');
  assert.equal(scoringJs.includes('Math.log'), false, 'Frontend must not recompute scoring formulas');

  const v3Dir = path.join(ROOT, 'app/web/assets/v3');
  for (const name of fs.readdirSync(v3Dir)) {
    if (!name.endsWith('.js') || name === 'api.js') continue;
    const text = fs.readFileSync(path.join(v3Dir, name), 'utf8');
    if (text.includes('./api.js')) {
      assert.match(text, /\.\/api\.js\?v=10/, `${name} must use coordinated api.js?v=10 import`);
    }
  }
});


function fixtureDOM(t) {
  const previous = globalThis.document;
  t.after(() => {
    if (previous === undefined) delete globalThis.document;
    else globalThis.document = previous;
  });
  globalThis.document = {
    createElement: () => ({
      children: [],
      appendChild(child) { this.children.push(child); },
      setAttribute(k, v) { this[k] = v; },
      addEventListener() {},
    }),
  };
  return globalThis.document.createElement('div');
}

test('Scoring displays server fields, including a zero gain and legacy aliases', (t) => {
  fixtureDOM(t);
  const show = (result) => JSON.stringify(buildServerScoringView({ result }));
  const text = show({ level: 'M2', recovery_pct: 84.25, model_level: 'M0' });
  assert.match(text, /能力 M2/);
  assert.match(text, /还原率 84.3%/);
  assert.match(show({ actual_delta: 0, recovery_pct: null, recovery_rate: 37 }), /未定义（实增为零）/);
  assert.match(show({ model_level: 'M1', recovery_rate: 25 }), /还原率 25.0%/);
});

test('Research errors replace stale rows and appear in the toolbar', async (t) => {
  fixtureDOM(t);
  const cache = { data: { items: [{ id: 'old' }] } };
  for (const view of ['evidence_trace', 'case_profile']) {
    let called = false;
    Object.assign(cache, await loadResearchPage({ view }, async () => {
      called = true;
      throw new Error('fixture error');
    }));
    assert.equal(called, view !== 'evidence_trace');
    assert.equal(cache.data, null);
    const root = document.createElement('div');
    renderResearchToolbar(root, { scopes: [{ scope: {} }], error: cache.error });
    const alert = root.children.find((node) => node.role === 'alert');
    assert.match(alert.textContent, called ? /fixture error/ : /选择一条研究条目/);
    Object.assign(cache, await loadResearchPage({ view, entryId: 'current' }, async () => ({ items: [] })));
    assert.equal(cache.error, null);
    assert.deepEqual(cache.data, { items: [] });
  }
});

test('Judge onboarding stays closed on errors, quotes session paths and uses only dedicated credentials', async () => {
  const { judgeSnippet, judgeStatus, channelText } = await import('../app/web/assets/judge-onboarding.js');
  const opts = { origin: 'https://hub.invalid', kind: 'probe', session: "~/a'b $(echo unsafe)" };
  for (const value of [undefined, null, {}, { main: true }, { probe: 'true' }]) {
    const result = judgeSnippet(opts, value);
    assert.equal(result.enabled, false);
    assert.doesNotMatch(result.text, /curl|python3|APEX_HUB_TOKEN/);
  }
  assert.equal(judgeSnippet({ ...opts, kind: 'main' }, { probe: true }).enabled, false);
  assert.equal(channelText({ main: false, probe: true }), '探针号已启用 · 主号关闭');
  for (const daemon of [false, true]) {
    const result = judgeSnippet({ ...opts, daemon }, { probe: true });
    assert.equal(result.enabled, true);
    assert.equal(result.text.includes('--daemon'), daemon);
    assert.match(result.text, /--role submitter --kind probe/);
    assert.match(result.text, /APEX_JUDGE_TOKEN/);
    assert.ok(result.text.endsWith("--session '~/a'\\''b $(echo unsafe)'"));
  }
  let latest, finish;
  const refresh = judgeStatus(() => new Promise((resolve) => { finish = resolve; }), (v) => { latest = v; });
  const old = refresh(true);
  await refresh(false);
  finish({ main: true });
  await old;
  assert.equal(latest, undefined);
  const fail = judgeStatus(async () => { throw Error('denied'); }, (v) => { latest = v; });
  await fail(true);
  assert.equal(latest, null);
});

test('Local probe enrollment uses the existing environment only, with an explicit preflight', async () => {
  const { judgeSnippet } = await import('../app/web/assets/judge-onboarding.js');
  const args = {origin: 'https://hub.invalid', kind:'probe', session:"~/a'b $(echo nope)", daemon:true, checkOnly:true};
  for (const state of ['READY','SPACE_ENABLED']) {
    const status = {probe:true,main:true,probe_enrollment:state,binding:{account_fingerprint:'sensitive'}};
    const check = judgeSnippet(args, status);
    assert.equal(check.enabled, true);
    assert.match(check.text, /APEX_HUB_TOKEN.*--check-enrollment --role submitter --kind probe/);
    assert.doesNotMatch(check.text, /--daemon|sensitive|--token|apx_|ajp_/);
    const run = judgeSnippet({...args,checkOnly:false},status);
    assert.match(run.text, /--daemon --role submitter --kind probe/);
    assert.doesNotMatch(run.text, /--check-enrollment/);
    const main = judgeSnippet({...args,kind:'main'},status);
    assert.match(main.text, /APEX_JUDGE_TOKEN:\?/);
    assert.doesNotMatch(main.text, /APEX_HUB_TOKEN:\?/);
  }
  for (const state of ['CHANNEL_CLOSED','PROBE_SESSION_DISABLED','PROBE_GRANT_EXPIRED','NO_ACTIVE_PROBE_GRANT']) {
    const check = judgeSnippet(args,{probe:false,probe_enrollment:state});
    assert.equal(check.enabled,false);
    assert.doesNotMatch(check.text,/python3|curl/);
  }
  const html = fs.readFileSync(path.join(ROOT,'app/web/index.html'),'utf8');
  assert.match(html,/id="ob-sub-mode".*value="check".*value="run"/);
});
