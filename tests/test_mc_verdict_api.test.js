'use strict';
const test = require('node:test');
const assert = require('node:assert');
const { buildMcPayload, loadMcVerdicts, loadMcDeprecated, mcDeprecatedSet } = require('../src/lib/mc_verdict_api');

const T = '2026-12-08T00:00:00Z';
test('no verdict rows -> null', () => {
  assert.strictEqual(buildMcPayload([]), null);
  assert.strictEqual(buildMcPayload(undefined), null);
});
test('mixed cells: any pass wins, ALL row supplies stats', () => {
  const p = buildMcPayload([
    { regime: 'ALL', verdict: 'fail', q_luck: 0.2, p_pos: 0.5, ci05: -0.4, ci95: 1.1, computed_at: T },
    { regime: 'LOW_VOL', verdict: 'pass' }, { regime: 'CRISIS', verdict: 'insufficient' }]);
  assert.strictEqual(p.verdict, 'pass');
  assert.deepStrictEqual(p.cells, { LOW_VOL: 'pass', CRISIS: 'insufficient' });
  assert.strictEqual(p.q_luck, 0.2); assert.strictEqual(p.ci05, -0.4); assert.strictEqual(p.computed_at, T);
});
test('fail beats non-pass statuses; unsupported before insufficient', () => {
  assert.strictEqual(buildMcPayload([{ regime: 'HIGH_VOL', verdict: 'fail' }, { regime: 'CRISIS', verdict: 'insufficient' }]).verdict, 'fail');
  assert.strictEqual(buildMcPayload([{ regime: 'HIGH_VOL', verdict: 'insufficient' }, { regime: 'CRISIS', verdict: 'unsupported' }]).verdict, 'unsupported');
});
test('no ALL row -> null stats; Decimal-like strings coerced, junk -> null', () => {
  const p = buildMcPayload([{ regime: 'LOW_VOL', verdict: 'fail', q_luck: 0.01 }]);
  assert.deepStrictEqual([p.q_luck, p.p_pos, p.ci05, p.ci95, p.computed_at], [null, null, null, null, null]);
  const q = buildMcPayload([{ regime: 'ALL', verdict: 'pass', q_luck: '0.05', p_pos: 'x', ci05: NaN }]);
  assert.strictEqual(q.q_luck, 0.05); assert.strictEqual(q.p_pos, null); assert.strictEqual(q.ci05, null);
});
test('deprecated-by-MC flag only for latest action deprecate', () => {
  const s = mcDeprecatedSet([{ strategy_id: 'A', action: 'deprecate' }, { strategy_id: 'B', action: 'resurrect' }, { strategy_id: 'C', action: 'cell_off' }]);
  assert.deepStrictEqual([...s], ['A']);
});
test('loaders group rows per strategy and fail open', async () => {
  const q = async () => ({ rows: [
    { strategy_id: 'ZZT1', regime: 'ALL', verdict: 'pass', ci05: 0.1, ci95: 1 },
    { strategy_id: 'ZZT1', regime: 'LOW_VOL', verdict: 'pass' },
    { strategy_id: 'ZZT2', regime: 'ALL', verdict: 'insufficient' }] });
  const m = await loadMcVerdicts(q);
  assert.strictEqual(m.ZZT1.verdict, 'pass'); assert.strictEqual(m.ZZT2.verdict, 'insufficient');
  const bad = async () => { throw new Error('relation does not exist'); };
  const warns = []; const w = console.warn; console.warn = (x) => warns.push(x);
  try {
    assert.deepStrictEqual(await loadMcVerdicts(bad), {});
    assert.strictEqual((await loadMcDeprecated(bad)).size, 0);
  } finally { console.warn = w; }
  assert.strictEqual(warns.length, 1, 'logs once');
});

test('payload carries enforced (ALL row, else any row) and reads every current row', async () => {
  assert.strictEqual(buildMcPayload([{ regime: 'ALL', verdict: 'fail', config: { enforced: false } },
    { regime: 'LOW_VOL', verdict: 'fail', config: { enforced: true } }]).enforced, false);
  assert.strictEqual(buildMcPayload([{ regime: 'LOW_VOL', verdict: 'fail', enforced: true }]).enforced, true);
  assert.strictEqual(buildMcPayload([{ regime: 'LOW_VOL', verdict: 'fail' }]).enforced, false);
  let sql = '';
  await loadMcVerdicts(async (s) => { sql = s; return { rows: [] }; });
  assert.ok(/enforced/.test(sql) && !/WHERE/.test(sql));
});
