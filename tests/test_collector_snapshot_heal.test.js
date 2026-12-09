'use strict';

/**
 * Snapshot self-heal: a ticker that still holds an 'alpaca-snapshot' (partial
 * intraday) row in the trailing sessions is re-requested at the collect
 * regardless of data_coverage, so the final daily bar replaces it.
 * Stubbed store + stubbed snapshot-key reader + fake CLI — no DB, no master.
 * Run: nice -n 19 node --test tests/test_collector_snapshot_heal.test.js
 */

const { test, beforeEach, afterEach } = require('node:test');
const assert = require('node:assert/strict');
const fs     = require('node:fs');
const os     = require('node:os');
const path   = require('node:path');

const root = path.resolve(__dirname, '..');
const dir  = fs.mkdtempSync(path.join(os.tmpdir(), 'snap-heal-'));
const bin  = path.join(dir, 'alpaca');
// Fake CLI: log argv, answer every call with an empty bars payload.
fs.writeFileSync(bin, `#!/bin/bash\nprintf '%s\\n' "$*" >> "${dir}/argv.log"\necho '{"bars":{},"next_page_token":null}'\n`);
fs.chmodSync(bin, 0o755);
process.env.ALPACA_CLI_BIN = bin;

const collector = require(path.join(root, 'src/pipeline/collector.js'));
const store     = require(path.join(root, 'src/pipeline/store.js'));

const ENV = ['OPENCLAW_SNAPSHOT_BARS_HEAL_DAYS', 'OPENCLAW_CRYPTO_BARS_HEAL_DAYS', 'OPENCLAW_PRICES_MULTI_BARS'];
let saved, savedEnv, msgs, fills, gapsByTicker, keyCalls;
const calls = () => (fs.existsSync(path.join(dir, 'argv.log'))
  ? fs.readFileSync(path.join(dir, 'argv.log'), 'utf8').trim().split('\n').map((l) => l.split(' ')) : []);
const flag = (a, f) => a[a.indexOf(f) + 1];

// Wed 2026-12-09 13:30 ET (session in progress) unless a test says otherwise.
const MIDDAY = new Date('2026-12-09T18:30:00Z');
const AFTER_CLOSE = new Date('2026-12-09T21:15:00Z');

beforeEach(() => {
  fs.rmSync(path.join(dir, 'argv.log'), { force: true });
  msgs = []; fills = []; gapsByTicker = {}; keyCalls = [];
  savedEnv = Object.fromEntries(ENV.map((k) => [k, process.env[k]]));
  for (const k of ENV) delete process.env[k];
  saved = { getGaps: store.getGaps, logRun: store.logRun, flushPrices: store.flushPrices, upsertPrices: store.upsertPrices, getUniverseTickers: store.getUniverseTickers };
  store.getGaps = async (t) => gapsByTicker[t] || [];
  store.logRun = async () => {};
  store.flushPrices = async () => ({ flushed: 0 });
  store.upsertPrices = async (t, bars) => bars.length;
  collector._testHooks.now = () => MIDDAY;
  collector._testHooks.snapshotKeys = async (from, to) => { keyCalls.push([from, to]); return {}; };
  collector._testHooks.fillMarketTicker = async (category, ticker, from, to) => { fills.push({ category, ticker, from, to }); return 1; };
  collector.setBroadcast((m) => msgs.push(m.message));
});
afterEach(() => {
  Object.assign(store, saved);
  for (const k of Object.keys(collector._testHooks)) delete collector._testHooks[k];
  collector.setBroadcast(null);
  for (const k of ENV) { if (savedEnv[k] === undefined) delete process.env[k]; else process.env[k] = savedEnv[k]; }
});

test('SNAPSHOT_SOURCE matches the store constant', () => {
  assert.equal(collector.SNAPSHOT_SOURCE, store.SNAPSHOT_SOURCE);
});

test('snapshotHealDays parsing: default 5, 0 disables, junk/negative -> 5', () => {
  assert.equal(collector.snapshotHealDays({}), 5);
  assert.equal(collector.snapshotHealDays({ OPENCLAW_SNAPSHOT_BARS_HEAL_DAYS: '0' }), 0);
  assert.equal(collector.snapshotHealDays({ OPENCLAW_SNAPSHOT_BARS_HEAL_DAYS: '3' }), 3);
  assert.equal(collector.snapshotHealDays({ OPENCLAW_SNAPSHOT_BARS_HEAL_DAYS: 'x' }), 5);
  assert.equal(collector.snapshotHealDays({ OPENCLAW_SNAPSHOT_BARS_HEAL_DAYS: '-2' }), 5);
});

test('_snapshotHealFrom counts N weekdays back from today (weekends skipped)', () => {
  assert.equal(collector._snapshotHealFrom('2026-12-09', 5), '2026-12-02'); // Wed -> prev Wed
  assert.equal(collector._snapshotHealFrom('2026-12-07', 1), '2026-12-04'); // Mon -> Fri
  assert.equal(collector._snapshotHealFrom('2026-12-06', 2), '2026-12-03'); // Sun -> Thu
});

test('_snapshotHealRanges: per-ticker span of past snapshot dates; today excluded before the close', async () => {
  collector._testHooks.snapshotKeys = async (from, to) => {
    keyCalls.push([from, to]);
    return { '2026-12-03': ['AAA'], '2026-12-07': ['AAA', 'BBB'], '2026-12-08': ['BBB'], '2026-12-09': ['AAA', 'CCC'] };
  };
  const h = await collector._snapshotHealRanges();
  assert.deepEqual(keyCalls, [['2026-12-02', '2026-12-09']], 'one bounded read of the trailing window');
  assert.deepEqual([...h.ranges], [
    ['AAA', { from: '2026-12-03', to: '2026-12-07' }],
    ['BBB', { from: '2026-12-07', to: '2026-12-08' }],
  ]);
  assert.equal(h.rows, 4);
  assert.equal(h.days, 5);
});

test('_snapshotHealRanges: after the close today\'s snapshot rows are healed too', async () => {
  collector._testHooks.now = () => AFTER_CLOSE;
  collector._testHooks.snapshotKeys = async () => ({ '2026-12-09': ['AAA'] });
  const h = await collector._snapshotHealRanges();
  assert.deepEqual([...h.ranges], [['AAA', { from: '2026-12-09', to: '2026-12-09' }]]);
});

test('_snapshotHealRanges: heal days 0 -> no read, empty; a failing read -> empty, never throws', async () => {
  process.env.OPENCLAW_SNAPSHOT_BARS_HEAL_DAYS = '0';
  let h = await collector._snapshotHealRanges();
  assert.equal(h.ranges.size, 0);
  assert.deepEqual(keyCalls, []);
  delete process.env.OPENCLAW_SNAPSHOT_BARS_HEAL_DAYS;
  collector._testHooks.snapshotKeys = async () => { throw new Error('python died'); };
  h = await collector._snapshotHealRanges();
  assert.equal(h.ranges.size, 0);
});

test('equity collect: a COVERED ticker holding a snapshot row is re-requested; a clean covered ticker is skipped', async () => {
  collector._testHooks.snapshotKeys = async () => ({ '2026-12-07': ['AAA'], '2026-12-08': ['AAA', 'ZZZ'] });
  await collector.runHistoricalPrices(7, ['AAA', 'BBB']);
  const mb = calls().filter((a) => a[1] === 'multi-bars');
  assert.equal(mb.length, 1);
  assert.equal(flag(mb[0], '--symbols'), 'AAA');
  assert.equal(flag(mb[0], '--start'), '2026-12-07');
  assert.equal(flag(mb[0], '--end'), '2026-12-08');
  assert.equal(flag(mb[0], '--adjustment'), 'split');
  assert.equal(flag(mb[0], '--feed'), 'sip');
  const line = msgs.filter((m) => m.includes('snapshot self-heal'));
  assert.equal(line.length, 1, 'exactly one notify line');
  assert.match(line[0], /1 ticker\(s\) \/ 2 partial bar\(s\)/);
  assert.match(line[0], /trailing 5 sessions/);
  assert.ok(msgs.some((m) => m.includes('1/2 tickers skipped')));
});

test('equity collect: heal range merges with a coverage gap into ONE request', async () => {
  gapsByTicker.AAA = [{ from: '2026-12-09', to: '2026-12-09' }];
  collector._testHooks.snapshotKeys = async () => ({ '2026-12-08': ['AAA'] });
  await collector.runHistoricalPrices(7, ['AAA']);
  const mb = calls().filter((a) => a[1] === 'multi-bars');
  assert.equal(mb.length, 1);
  assert.equal(flag(mb[0], '--start'), '2026-12-08');
  assert.equal(flag(mb[0], '--end'), '2026-12-09');
});

test('equity collect, per-ticker path (OPENCLAW_PRICES_MULTI_BARS=0): same heal', async () => {
  process.env.OPENCLAW_PRICES_MULTI_BARS = '0';
  collector._testHooks.snapshotKeys = async () => ({ '2026-12-08': ['AAA'] });
  await collector.runHistoricalPrices(7, ['AAA', 'BBB']);
  const single = calls().filter((a) => a[1] === 'bars');
  assert.deepEqual(single.map((a) => [flag(a, '--symbol'), flag(a, '--start'), flag(a, '--end')]),
    [['AAA', '2026-12-08', '2026-12-08']]);
});

test('no snapshot rows -> a normal collect is unchanged: covered skipped, gaps fetched as-is, no heal line', async () => {
  gapsByTicker.BBB = [{ from: '2026-12-09', to: '2026-12-09' }];
  await collector.runHistoricalPrices(7, ['AAA', 'BBB']);
  const mb = calls().filter((a) => a[1] === 'multi-bars');
  assert.equal(mb.length, 1);
  assert.deepEqual([flag(mb[0], '--symbols'), flag(mb[0], '--start'), flag(mb[0], '--end')], ['BBB', '2026-12-09', '2026-12-09']);
  assert.ok(!msgs.some((m) => m.includes('snapshot self-heal')));
});

test('heal days 0 -> covered ticker with a snapshot row is skipped (kill switch)', async () => {
  process.env.OPENCLAW_SNAPSHOT_BARS_HEAL_DAYS = '0';
  collector._testHooks.snapshotKeys = async () => ({ '2026-12-08': ['AAA'] });
  await collector.runHistoricalPrices(7, ['AAA']);
  assert.equal(calls().length, 0);
});

test('market collect: covered index / ETF with a snapshot row are re-requested through their own provider', async () => {
  process.env.OPENCLAW_CRYPTO_BARS_HEAL_DAYS = '0';
  collector._testHooks.snapshotKeys = async () => ({ '2026-12-08': ['^VIX', 'SPY', 'BTC-USD'] });
  await collector.runMarketPricesNonEquity(['SPY', 'QQQ', '^VIX', 'BTC-USD']);
  assert.deepEqual(fills, [
    { category: 'etf', ticker: 'SPY', from: '2026-12-08', to: '2026-12-08' },
    { category: 'crypto', ticker: 'BTC-USD', from: '2026-12-08', to: '2026-12-08' },
    { category: 'index', ticker: '^VIX', from: '2026-12-08', to: '2026-12-08' },
  ]);
  assert.equal(msgs.filter((m) => m.includes('snapshot self-heal')).length, 1);
});

test('_withHealTickers: the pre-cycle "needed" list gains in-scope heal tickers, order kept, no duplicates', () => {
  assert.deepEqual(
    collector._withHealTickers(['B'], ['A', 'B', 'C', 'D'], ['D', 'A', 'B', 'OUT']),
    ['B', 'D', 'A']);
  assert.deepEqual(collector._withHealTickers([], ['A'], []), []);
});

test('_marketHealTickers: crypto is always in the market work-list while its heal window is on (33 rows of 12-07/12-08)', () => {
  const market = ['SPY', 'BTC-USD', 'ETH-USD', '^VIX'];
  assert.deepEqual(collector._marketHealTickers(market, new Map([['^VIX', {}]]), {}), ['^VIX', 'BTC-USD', 'ETH-USD']);
  assert.deepEqual(collector._marketHealTickers(market, new Map(), { OPENCLAW_CRYPTO_BARS_HEAL_DAYS: '0' }), []);
});

// ── fix wave: split exclusion + exceptions file ─────────────────────────────

test('_snapshotHealRanges: a key before a split ex-date (<= today) is never re-requested; the span starts after it', async () => {
  collector._testHooks.snapshotKeys = async () => ({
    '2026-12-03': ['SPL', 'AAA'], '2026-12-04': ['SPL'], '2026-12-07': ['SPL', 'AAA'], '2026-12-08': ['SPL', 'FUT'] });
  collector._testHooks.snapshotSplits = async () => ({
    SPL: [{ ex_date: '2026-12-07', ratio: '2-for-1' }],          // 12-03, 12-04 pre-split; 12-07, 12-08 already post-split
    FUT: [{ ex_date: '2026-12-15', ratio: '2-for-1' }] });       // not effective yet: nothing to hold
  const h = await collector._snapshotHealRanges();
  assert.deepEqual([...h.ranges].sort(), [
    ['AAA', { from: '2026-12-03', to: '2026-12-07' }],
    ['FUT', { from: '2026-12-08', to: '2026-12-08' }],
    ['SPL', { from: '2026-12-07', to: '2026-12-08' }],
  ]);
  void ([
    ['FUT', { from: '2026-12-08', to: '2026-12-08' }],
  ]);
  assert.equal(h.rows, 5);
  assert.deepEqual(h.skipped, { split: 2, no_bar: 0, held: 0, behind_hold: 0 });
});

test('_snapshotHealRanges: a ticker whose only snapshot rows are pre-split is not healed at all', async () => {
  collector._testHooks.snapshotKeys = async () => ({ '2026-12-07': ['SPL'], '2026-12-08': ['SPL', 'AAA'] });
  collector._testHooks.snapshotSplits = async () => ({ 'SPL': [{ ex_date: '2026-12-09', ratio: '1-for-10 (REVERSE)' }] });
  const h = await collector._snapshotHealRanges();
  assert.deepEqual([...h.ranges], [['AAA', { from: '2026-12-08', to: '2026-12-08' }]]);
  assert.equal(h.skipped.split, 2);
});

test('_snapshotHealRanges: exceptions file — no_bar keys are skipped; a basis/split-held date is kept out of the span', async () => {
  collector._testHooks.snapshotKeys = async () => ({
    '2026-12-03': ['NOB', 'BAS'], '2026-12-04': ['BAS'], '2026-12-07': ['NOB', 'BAS'], '2026-12-08': ['NOB'] });
  collector._testHooks.snapshotExceptions = () => ({
    'NOB|2026-12-07': { reason: 'no_bar' }, 'NOB|2026-12-08': { reason: 'no_bar' },
    'BAS|2026-12-04': { reason: 'basis_held', rule: 'range_miss' } });
  const h = await collector._snapshotHealRanges();
  assert.deepEqual([...h.ranges], [
    ['NOB', { from: '2026-12-03', to: '2026-12-03' }],
    ['BAS', { from: '2026-12-07', to: '2026-12-07' }],            // 12-03 waits: a 12-03..12-07 span would refetch the held 12-04
  ]);
  assert.deepEqual(h.skipped, { split: 0, no_bar: 2, held: 1, behind_hold: 1 });
});

test('equity collect: a covered ticker whose snapshot row is pre-split is NOT re-requested', async () => {
  collector._testHooks.snapshotKeys = async () => ({ '2026-12-08': ['AAA', 'SPL'] });
  collector._testHooks.snapshotSplits = async () => ({ SPL: [{ ex_date: '2026-12-09', ratio: '8-for-1' }] });
  await collector.runHistoricalPrices(7, ['AAA', 'SPL']);
  const mb = calls().filter((a) => a[1] === 'multi-bars');
  assert.equal(mb.length, 1);
  assert.equal(flag(mb[0], '--symbols'), 'AAA', 'the pre-split key is not sent to the provider');
  assert.match(msgs.filter((m) => m.includes('snapshot self-heal'))[0], /1 ticker\(s\) \/ 1 partial bar\(s\)/);
});
