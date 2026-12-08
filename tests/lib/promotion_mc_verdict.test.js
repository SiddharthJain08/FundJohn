// tests/lib/promotion_mc_verdict.test.js
// Monte Carlo Stage 1, Task 8: promotion requires the current strategy-level
// MC verdict != 'fail'. No rows / insufficient / unverifiable / unsupported
// promote as today; OPENCLAW_MC_GATE=0 skips the check; a query error fails
// OPEN; benchmark sleeves are exempt. Fully mocked dbQuery — no real DB.
'use strict';
process.env.OPENCLAW_PROMOTION_BENCH_GATE = '0';   // isolate the MC leg from the bench leg
const test = require('node:test');
const assert = require('node:assert/strict');
const ps = require('../../src/lib/promotion_service');

const RUN = { run_id: 7, total_sharpe: 1, total_max_dd_pct: 10, total_trades: 500, config_json: {} };
const SLEEVES = [{ regime_state: 'LOW_VOL', sharpe: 1.2, trade_count: 300, max_dd_pct: 5, calmar: 2 }];

// verdicts: array of {regime, verdict} | 'throw'; sleeve: registry flag
function mk({ verdicts = [], sleeve = false } = {}) {
  const calls = [];
  const q = async (sql) => {
    calls.push(sql);
    if (/strategy_mc_verdicts_current/.test(sql)) {
      if (verdicts === 'throw') throw new Error('relation "strategy_mc_verdicts_current" does not exist');
      return { rows: verdicts };
    }
    if (/strategy_backtest_runs/.test(sql)) return { rows: [RUN] };
    if (/strategy_backtest_regimes/.test(sql)) return { rows: SLEEVES };
    if (/strategy_registry/.test(sql)) return { rows: sleeve ? [{ '?column?': 1 }] : [] };
    return { rows: [] };
  };
  q.calls = calls;
  return q;
}
const V = (pairs) => Object.entries(pairs).map(([regime, verdict]) => ({ regime, verdict }));
const FAIL = V({ LOW_VOL: 'fail', HIGH_VOL: 'insufficient', ALL: 'fail' });

async function both(q) {
  const g = await ps.evaluatePromotionGate({ dbQuery: q, sid: 'ZZT1', instrumentClass: 'equity', force: false });
  const c = await ps.computeQualifyingRegimes({ dbQuery: q, sid: 'ZZT1', instrumentClass: 'equity' });
  return { g, c };
}

test.beforeEach(() => { process.env.OPENCLAW_MC_GATE = '1'; });

test('strategy-level fail blocks promotion in both gate paths', async () => {
  const { g, c } = await both(mk({ verdicts: FAIL }));
  assert.equal(g.pass, false);
  assert.deepEqual(g.failedGates, ['mc_verdict_fail']);
  assert.deepEqual(c.qualifying, []);
  assert.equal(c.mc_verdict_fail, true);
});

test('named-regime mode is blocked too', async () => {
  const g = await ps.evaluatePromotionGate({ dbQuery: mk({ verdicts: FAIL }), sid: 'ZZT1',
    instrumentClass: 'equity', force: false, eligibleRegimes: ['LOW_VOL'] });
  assert.equal(g.pass, false);
  assert.deepEqual(g.failedGates, ['mc_verdict_fail']);
});

test('a pass row anywhere makes the strategy pass (judge_strategy mirror)', async () => {
  const { g, c } = await both(mk({ verdicts: V({ LOW_VOL: 'pass', HIGH_VOL: 'fail', ALL: 'fail' }) }));
  assert.equal(g.pass, true);
  assert.deepEqual(c.qualifying, ['LOW_VOL']);
});

for (const [name, verdicts] of [
  ['no rows', []],
  ['insufficient', V({ LOW_VOL: 'insufficient', ALL: 'insufficient' })],
  ['unverifiable', V({ LOW_VOL: 'unverifiable', ALL: 'unverifiable' })],
  ['unsupported', V({ LOW_VOL: 'unsupported', ALL: 'unsupported' })],
]) {
  test(`${name} promotes as today`, async () => {
    const { g, c } = await both(mk({ verdicts }));
    assert.equal(g.pass, true);
    assert.deepEqual(g.qualifyingRegimes, ['LOW_VOL']);
    assert.deepEqual(c.qualifying, ['LOW_VOL']);
    assert.equal(c.mc_verdict_fail, undefined);
  });
}

test('OPENCLAW_MC_GATE=0 skips the check (no verdict query)', async () => {
  process.env.OPENCLAW_MC_GATE = '0';
  const q = mk({ verdicts: FAIL });
  const { g, c } = await both(q);
  assert.equal(g.pass, true);
  assert.deepEqual(c.qualifying, ['LOW_VOL']);
  assert.ok(!q.calls.some(s => /strategy_mc_verdicts/.test(s)));
});

test('query error fails OPEN', async () => {
  const { g, c } = await both(mk({ verdicts: 'throw' }));
  assert.equal(g.pass, true);
  assert.deepEqual(c.qualifying, ['LOW_VOL']);
});

test('benchmark sleeve is exempt', async () => {
  const { g, c } = await both(mk({ verdicts: FAIL, sleeve: true }));
  assert.equal(g.pass, true);
  assert.deepEqual(c.qualifying, ['LOW_VOL']);
});

test('sleeve lookup only when the verdict is fail', async () => {
  const q = mk({ verdicts: [] });
  await both(q);
  assert.ok(!q.calls.some(s => /strategy_registry/.test(s)));
});

test('force still bypasses everything', async () => {
  const g = await ps.evaluatePromotionGate({ dbQuery: mk({ verdicts: FAIL }), sid: 'ZZT1',
    instrumentClass: 'equity', force: true });
  assert.equal(g.pass, true);
});
