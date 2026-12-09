'use strict';
const test = require('node:test');
const assert = require('node:assert');
const { mapExitSearchRow, loadExitSearches, mapTunedRow, loadTunedParams } = require('../src/lib/mc_exit_search_api');

test('maps chosen JSONB metrics and columns', () => {
  const r = mapExitSearchRow({ strategy_id: 'ZZT1', decision: 'apply', applied: true, pbo: '0.12',
    chosen: { stop_scale: 1.25, target_scale: '0.8', baseline_sharpe: 0.4, candidate_sharpe: 0.7, p_improve: 0.93, dsr: 0.5, confirm_sharpe: 0.6 },
    reasons: ['ok', 'apply:x'], computed_at: '2026-12-08T00:00:00Z' });
  assert.deepStrictEqual([r.stop_scale, r.target_scale, r.pbo, r.confirm_sharpe], [1.25, 0.8, 0.12, 0.6]);
  assert.strictEqual(r.applied, true);
  assert.deepStrictEqual(r.reasons, ['ok', 'apply:x']);
});
test('null-safe: missing chosen/reasons, junk numbers', () => {
  const r = mapExitSearchRow({ strategy_id: 'ZZT2', applied: null, pbo: 'x', chosen: null, reasons: null });
  assert.strictEqual(r.applied, false); assert.strictEqual(r.decision, null);
  assert.deepStrictEqual([r.pbo, r.stop_scale, r.dsr, r.computed_at], [null, null, null, null]);
  assert.deepStrictEqual(r.reasons, []);
  assert.strictEqual(mapExitSearchRow({ strategy_id: 'Z', chosen: '{"dsr":1}' }).dsr, 1);
});
test('loader maps rows, filters on stage/superseded, fails open', async () => {
  let sql = '';
  const rows = await loadExitSearches(async (s) => { sql = s; return { rows: [{ strategy_id: 'ZZT1', applied: false, chosen: { dsr: 0.2 } }] }; }, 7);
  assert.strictEqual(rows[0].dsr, 0.2);
  assert.ok(/stage = \$2/.test(sql) && /NOT superseded/.test(sql));
  const w = console.warn; console.warn = () => {};
  try { assert.deepStrictEqual(await loadExitSearches(async () => { throw new Error('x'); }), []); }
  finally { console.warn = w; }
});
test('recent-changes route + render carry the stop/target scale deltas', () => {
  const fs = require('node:fs');
  const path = require('node:path');
  const route = fs.readFileSync(path.join(__dirname, '../src/channels/api/routes_regime_proposals.js'), 'utf8');
  for (const k of ['stop_scale_before', 'stop_scale_after', 'target_scale_before', 'target_scale_after']) {
    assert.ok(route.includes(' AS ' + k), k);
  }
  assert.ok(/before_row->>'stop_scale'/.test(route) && /after_row ->>'target_scale'/.test(route));
  const srv = fs.readFileSync(path.join(__dirname, '../src/channels/api/server.js'), 'utf8');
  assert.ok(srv.includes("_delta('stop×',   a.stop_scale_before,   a.stop_scale_after"));
  assert.ok(srv.includes("_delta('target×', a.target_scale_before, a.target_scale_after"));
});
test('param stage: parameterised stage, winner params and search metrics mapped', async () => {
  let args = null;
  const rows = await loadExitSearches(async (_s, a) => { args = a; return { rows: [{ strategy_id: 'ZZT3', decision: 'candidate', pbo: 0.1,
    chosen: { params: { n_long: 3 }, defaults_sharpe: 0.5, defaults_engine_sharpe: 0.4, candidate_engine_sharpe: 0.9, n_variants: 24, p_reality: 0.03, p_improve: 0.95 } }] }; }, 30, 'param');
  assert.deepStrictEqual(args, [30, 'param']);
  assert.deepStrictEqual([rows[0].params, rows[0].defaults_sharpe, rows[0].defaults_engine_sharpe, rows[0].candidate_engine_sharpe, rows[0].n_variants, rows[0].p_reality],
    [{ n_long: 3 }, 0.5, 0.4, 0.9, 24, 0.03]);
  await loadExitSearches(async (_s, a) => { args = a; return { rows: [] }; }, 30, "x'; DROP");
  assert.deepStrictEqual(args, [30, 'exit']);
  assert.strictEqual(mapExitSearchRow({ strategy_id: 'Z', chosen: { params: [1] } }).params, null);
});

test('tuned params loader: non-empty rows only, mapped, fails open', async () => {
  let sql = '';
  const rows = await loadTunedParams(async (s) => { sql = s; return { rows: [
    { strategy_id: 'ZZT1', params: '{"a": 2}', set_by: 'mc_param_search:operator:t', set_at: '2026-12-09', run_id: 'r1', n_trials: '16' },
    { strategy_id: 'ZZT2', params: {}, set_by: 'x', set_at: null, run_id: null, n_trials: null },
  ] }; });
  assert.ok(/params <> '\{\}'::jsonb/.test(sql) && /n_trials/.test(sql));
  assert.strictEqual(rows.length, 1);
  assert.deepStrictEqual(rows[0], { strategy_id: 'ZZT1', params: { a: 2 }, set_by: 'mc_param_search:operator:t', set_at: '2026-12-09', run_id: 'r1', n_trials: 16 });
  assert.strictEqual(mapTunedRow({ strategy_id: 'Z', params: 'junk' }).n_trials, null);
  const w = console.warn; console.warn = () => {};
  try { assert.deepStrictEqual(await loadTunedParams(async () => { throw new Error('x'); }), []); }
  finally { console.warn = w; }
});
test('dashboard: tuned-params route + escaped table hidden when empty', () => {
  const fs = require('node:fs');
  const path = require('node:path');
  const srv = fs.readFileSync(path.join(__dirname, '../src/channels/api/server.js'), 'utf8');
  assert.ok(srv.includes("app.get('/api/mc/tuned-params'"));
  assert.ok(srv.indexOf('id="mc-tp-table"') < srv.indexOf('id="mc-ps-table"'));
  assert.ok(srv.includes('<div id="mc-tp-wrap" style="display:none">'));
  assert.ok(/function _mcRenderTunedParams[\s\S]*?wrap\.style\.display = 'none'/.test(srv));
});
