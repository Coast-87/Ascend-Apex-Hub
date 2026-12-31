import test from 'node:test';
import assert from 'node:assert/strict';
import {
  requiresReview,
  reviewLabel,
  lockText,
  submissionContext,
} from '../app/web/assets/v3/ledger.js';
import { parseResult, parsePoints } from '../app/web/assets/v3/kb.js';
import { currentVersion, contextLabel } from '../app/web/assets/v3/batches.js';
import { apiFetch, batchHeaders, canWrite, query, state } from '../app/web/assets/v3/api.js';

test('restoring the golden source on a new revision resolves the pending item', () => {
  const golden = { rev: 1, sha256: 'a', result: 'AC', score: 90 };
  const latest = { ...golden, rev: 3 };
  assert.equal(requiresReview({}), false);
  assert.equal(requiresReview({ latest }), true);
  assert.equal(requiresReview({ latest, golden }), false);
  assert.equal(requiresReview({ latest: { ...latest, sha256: 'b' }, golden }), true);
  assert.equal(requiresReview({ latest: { ...latest, result: 'TLE' }, golden }), true);
});

test('lock status expires with elapsed time', () => {
  assert.equal(lockText({ expires_at: new Date(0).toISOString() }), '写锁已到期');
  assert.match(
    lockText({ holder: '示例', expires_at: new Date(Date.now() + 59000).toISOString() }),
    /示例.*1 分钟/,
  );
});

test('probe result sends a numeric series and nonnegative bucket counts', () => {
  const result = { vis_times: '0, 0.7，2.4 ', buckets: '{"small":0,"other":2}', delta_wall: -0.01 };
  assert.deepEqual(parseResult(result), {
    vis_times: [0, 0.7, 2.4],
    buckets: { small: 0, other: 2 },
    delta_wall: -0.01,
  });
  for (const buckets of ['{}', '[]', 'null', '{"a":-2}', '{"b":"3"}']) {
    assert.throws(() => parseResult({ ...result, buckets }));
  }
  for (const vis_times of ['', ',', '1 -2', '3NaN', 'Infinity']) {
    assert.throws(() => parseResult({ ...result, vis_times }));
  }
});

test('query omits empty filters but preserves zero offset and encodes search terms', () => {
  assert.equal(String(query({ offset: 0, q: 'a&b', result: '', track: undefined })), 'offset=0&q=a%26b');
});

test('same source is still pending if a retest regresses or has no score', () => {
  const golden = { rev: 1, sha256: 'a', result: 'AC', score: 90 };
  const latest = { ...golden, rev: 2, score: 70 };
  assert.equal(requiresReview({ latest, golden }), true);
  assert.equal(reviewLabel({ latest, golden }), '已退化，待回滚');
  const unscored = { ...latest, score: null, result: 'UNSCORED' };
  assert.equal(requiresReview({ latest: unscored, golden }), true);
  assert.equal(reviewLabel({ latest: unscored, golden }), '已通过，待补分');
  assert.equal(requiresReview({ latest: { ...latest, score: 0 }, golden }), true);
  assert.equal(requiresReview({ latest: { ...latest, score: 90 }, golden }), false);
});

test('a lower AC score in a new evaluation round requires calibration, not a rollback', () => {
  const golden = { rev: 1, sha256: 'a', result: 'AC', score: 90, evaluation_round_id: 1 };
  const latest = { ...golden, rev: 2, score: 70, evaluation_round_id: 2 };
  const op = { latest, golden, evaluation_round_id: 2, needs_recalibration: true };
  assert.equal(requiresReview({ ...op, latest: golden }), true);
  assert.equal(reviewLabel({ ...op, latest: golden }), '原黄金版待复测');
  assert.equal(reviewLabel({ ...op, can_promote: true }), '待校准黄金版');
  assert.equal(
    reviewLabel({ ...op, golden: null, latest: golden, needs_recalibration: false }),
    '需在当前阶段复测',
  );
});

test('batch request headers and the local bridge pin the displayed context', () => {
  const batch = { batch_id: 'b2', revision: 6, evaluation_round_id: 3, problem_versions: { x: 4 } };
  const scope = { batch_id: 'b2', evaluation_round_id: 3, problem_version_id: 4 };
  const op = { ...scope, op_slug: 'x' };
  assert.deepEqual(batchHeaders(batch), {
    'X-Apex-Batch': 'b2',
    'X-Apex-Revision': '6',
    'X-Apex-Round': '3',
  });
  assert.equal(currentVersion('constructor', batch), 1);
  assert.match(contextLabel(op), /题版 v4.*阶段 3/);
  assert.deepEqual(submissionContext(op, batch), scope);
  assert.throws(() => submissionContext(op, { ...batch, read_only: true }), /只读/);
  for (const changed of [
    { batch_id: 'b1' },
    { evaluation_round_id: 2 },
    { problem_version_id: 1 },
    { problem_version_id: undefined },
  ])
    assert.throws(() => submissionContext({ ...op, ...changed }, batch), /重新加载/);
});

test('archived batches block workbench writes for both captains and contributors', async (t) => {
  const previous = { ...state };
  t.after(() => Object.assign(state, previous));
  for (const role of ['maintainer', 'contributor']) {
    state.activeWorkspace = { role };
    state.batch = { batch_id: 'b1', read_only: true };
    assert.equal(canWrite(), false);
    await assert.rejects(apiFetch('/api/v1/facts/probes', { method: 'POST' }), /只读/);
    state.batch = { batch_id: 'b2', read_only: false };
    assert.equal(canWrite(), true);
  }
  state.activeWorkspace = { role: 'reader' };
  assert.equal(canWrite(), false);
});

test('public results accept a subset of released points with optional details', () => {
  assert.deepEqual(parsePoints('1,13,10,3x2,f16\n2\t12\t8', 3), [
    { point_id: 1, time_i: 13, best_time_i: 10, shape: '3x2', dtype: 'f16' },
    { point_id: 2, time_i: 12, best_time_i: 8 },
  ]);
  assert.equal(parsePoints('1\t4\t3\t[16,32]', 1)[0].shape, '[16,32]');
  for (const bad of [
    '',
    '3,1,2',
    '1,0,1',
    '1,1,0',
    '0,1,2',
    '1,1,Infinity',
    '1,1,1\n1,2,3',
    '1,2,3,4,5,6',
  ])
    assert.throws(() => parsePoints(bad, 2));
});
