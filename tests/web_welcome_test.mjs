import assert from 'node:assert/strict';
import test from 'node:test';

import { samples } from '../app/web/assets/v3/home.js';
import { clockAt, nextSceneChange, weatherIcon } from '../app/web/assets/v3/welcome-clock.js';
import { resources } from '../app/web/assets/v3/welcome.js';

const midnight = Date.parse('2026-12-26T16:00:00Z');
const hour = 3_600_000;

test('welcome uses the Beijing calendar and updates the greeting at each boundary', () => {
  const start = clockAt(midnight);
  assert.equal(start.day, '2026-12-27');
  assert.equal(start.weekday, '星期日');
  assert.equal(start.time, '00:00');
  for (const [h, greeting, scene] of [
    [0, '晚上好', 'night'],
    [6, '早上好', 'day'],
    [11, '中午好', 'day'],
    [14, '下午好', 'day'],
    [18, '晚上好', 'night'],
  ]) {
    const clock = clockAt(midnight + h * hour);
    assert.equal(clock.greeting, greeting);
    assert.equal(clock.scene, scene);
  }
});

test('a manual scene ends at the next dawn or dusk, including across midnight', () => {
  const dawn = midnight + 6 * hour;
  const dusk = dawn + 12 * hour;
  assert.equal(nextSceneChange(dawn - 1), dawn);
  assert.equal(nextSceneChange(dawn), dusk);
  assert.equal(nextSceneChange(dusk - 1), dusk);
  assert.equal(nextSceneChange(dusk), dawn + 24 * hour);
  assert.equal(nextSceneChange(midnight + 24 * hour), dawn + 24 * hour);
});

test('weather symbols reflect the scene and preserve precipitation and fog', () => {
  assert.equal(weatherIcon('clear', 'light'), 'day');
  assert.equal(weatherIcon('clear', 'dark'), 'night');
  for (const kind of ['rain', 'snow', 'fog']) {
    assert.equal(weatherIcon(kind, 'dark'), kind);
  }
  assert.equal(weatherIcon('storm', 'light'), 'rain');
});

test('resource cards distinguish 910B from all nodes, and missing quota from exhausted quota', () => {
  const kpi = {
    active_npus: 3,
    total_npus: 4,
    main_submitters: 1,
    main_daily_used: 7,
    main_daily_limit: 10,
  };
  assert.deepEqual(resources(kpi, { online: 0, total: 1 }), {
    hardware: '910B',
    online: 0,
    total: 1,
    remaining: 3,
    limit: 10,
  });
  assert.deepEqual(resources({ ...kpi, main_submitters: 0 }, { online: 0, total: 0 }), {
    hardware: 'NPU',
    online: 3,
    total: 4,
    remaining: null,
    limit: null,
  });
  assert.equal(resources({ ...kpi, main_daily_used: 12 }).remaining, 0);
  assert.equal(resources({ ...kpi, main_daily_used: null }).remaining, null);
});

test('trend samples keep observed zero scores and omit unknown ranks and out-of-range points', () => {
  const now = Date.now();
  const at = (hours) => new Date(now + hours * hour).toISOString();
  const history = [
    { at: at(1), score: 123, rank: 1 },
    { at: at(-1), score: 42, rank: 5 },
    { at: at(-2), score: 0, rank: 0 },
    { at: at(-24 * 8), score: 19, rank: 6 },
  ];
  assert.deepEqual(samples(history, 'rank', 7), [{ time: now - hour, value: 5 }]);
  assert.deepEqual(samples(history, 'score', 7), [
    { time: now - 2 * hour, value: 0 },
    { time: now - hour, value: 42 },
  ]);
  assert.deepEqual(samples(null, 'score', 7), []);
});
