'use strict';

/**
 * scripts/refill_price_gap.js --source alpaca-snapshot — replace partial
 * intraday bars with final daily bars. No Alpaca, no FMP, no parquet, no DB:
 * readKeys / store / collector / writeReport are stubbed through deps.
 *
 * Run: nice -n 19 node --test tests/scripts/test_refill_snapshot_source.test.js
 */

const { test } = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const mod = require(path.join(path.resolve(__dirname, '..', '..'), 'scripts', 'refill_price_gap.js'));
const { parseArgs, classifySnapshotTicker, planSnapshotRepair, runSnapshotRepair, main } = mod;

const NOON = Date.UTC(2026, 11, 10, 2, 0, 0); // 02:00Z, far from the 19:30Z deadline

// A fake master: key "TICKER|DATE" -> source. readKeys lists the snapshot ones.
function fakeWorld(initial, { noBar = [], hiveLag = [] } = {}) {
  const master = new Map(Object.entries(initial));
  const hive = new Map(Object.entries(initial));
  const log = { batchCalls: [], cryptoCalls: [], fmpCalls: [], flushes: [], upserts: [], readKeys: [], reports: [] };
  let buffer = [];
  const has = (t, d) => !noBar.includes(`${t}|${d}`);
  const bar = (d) => ({ t: `${d}T05:00:00Z`, o: 1, h: 1, l: 1, c: 1, v: 1 });

  const store = {
    upsertPrices: async (ticker, bars, source) => {
      for (const b of bars) { buffer.push({ ticker, date: b.date || b.t.slice(0, 10), source }); log.upserts.push(`${ticker}|${b.date || b.t.slice(0, 10)}|${source}`); }
      return bars.length;
    },
    flushPrices: async () => {
      if (!buffer.length) return 0;
      const rows = buffer; buffer = [];
      for (const r of rows) {
        const k = `${r.ticker}|${r.date}`;
        master.set(k, r.source);
        if (!hiveLag.includes(k)) hive.set(k, r.source);
      }
      log.flushes.push(rows.length);
      return { flushed: rows.length, total_after: 1000, rows };
    },
  };
  const collector = {
    fillPricesAlpacaBatch: async (items, { onTicker }) => {
      log.batchCalls.push(items.map((i) => `${i.ticker}|${i.from}|${i.to}`));
      for (const it of items) {
        const bars = [];
        if (has(it.ticker, it.from)) bars.push(bar(it.from));
        bars.push(bar('2026-01-02')); // a stray bar OUTSIDE the selected keys
        const w = await store.upsertPrices(it.ticker, bars, 'alpaca');
        await onTicker(it.ticker, w, null);
      }
      return { calls: 1 };
    },
    fillPricesAlpacaCrypto: async (ticker, from, to) => {
      log.cryptoCalls.push(`${ticker}|${from}|${to}`);
      const bars = [bar('2026-01-03')];
      for (let d = from; d <= to; d = new Date(Date.parse(d) + 86400000).toISOString().slice(0, 10)) bars.push(bar(d));
      return store.upsertPrices(ticker, bars, 'alpaca-crypto');
    },
    fillPricesFmpHistorical: async (ticker, from, to) => {
      log.fmpCalls.push(`${ticker}|${from}|${to}`);
      return store.upsertPrices(ticker, [...new Set([from, to, '2026-01-05'])].map((date) => ({ date, close: 1 })), 'fmp');
    },
  };
  const readKeys = ({ from, to, layout }) => {
    log.readKeys.push({ from, to, layout });
    const src = layout === 'hive' ? hive : master;
    const byDate = {};
    for (const [k, s] of src) {
      if (s !== 'alpaca-snapshot') continue;
      const [t, d] = k.split('|');
      if ((from && d < from) || (to && d > to)) continue;
      (byDate[d] = byDate[d] || []).push(t);
    }
    for (const d of Object.keys(byDate)) byDate[d].sort();
    return { by_date: byDate, rows: Object.values(byDate).reduce((a, v) => a + v.length, 0), layout: layout === 'hive' ? 'hive' : 'file', total_rows: 1000, peak_rss_kb: 1 };
  };
  const deps = { now: () => NOON, readKeys, store, collector, skipPreflight: true, hasHive: true, hiveWriteEnabled: true,
    writeReport: (file, obj) => { log.reports.push({ file, obj }); } };
  return { master, hive, log, deps };
}

const S = 'alpaca-snapshot';
const WORLD = {
  'AAA|2026-12-07': S, 'BBB|2026-12-07': S, 'AAA|2026-12-08': S, 'BBB|2026-12-08': 'alpaca',
  'CCC|2026-12-08': S, 'BTC-USD|2026-12-07': S, 'BTC-USD|2026-12-08': S,
  '^VIX|2026-12-07': S, '^VIX|2026-12-08': S, 'EURUSD=X|2026-12-08': S,
  'AAA|2026-12-04': 'alpaca',
};

test('parseArgs: --source alpaca-snapshot makes --from/--to optional; default stays dry-run', () => {
  const o = parseArgs(['--source', 'alpaca-snapshot']);
  assert.equal(o.source, 'alpaca-snapshot');
  assert.equal(o.from, null); assert.equal(o.to, null);
  assert.equal(o.dryRun, true); assert.equal(o.apply, false);
  assert.equal(o.batchDates, 10);
  const w = parseArgs(['--source', 'alpaca-snapshot', '--from', '2026-12-07', '--to', '2026-12-08', '--dry-run']);
  assert.equal(w.from, '2026-12-07'); assert.equal(w.dryRun, true);
  assert.equal(parseArgs(['--source', 'alpaca-snapshot', '--apply', '--batch-dates', '3']).batchDates, 3);
});

test('parseArgs: rejects another --source, --limit with --source, and --master-dir with --apply', () => {
  assert.throws(() => parseArgs(['--source', 'fmp']), /only 'alpaca-snapshot'/);
  assert.throws(() => parseArgs(['--source', 'alpaca-snapshot', '--limit', '5']), /--limit/);
  assert.throws(() => parseArgs(['--source', 'alpaca-snapshot', '--apply', '--master-dir', '/x']), /--master-dir/);
  assert.throws(() => parseArgs(['--from', '2026-12-07']), /--from and --to are required/); // gap mode unchanged
});

test('classifySnapshotTicker routes by the collector\'s own classes', () => {
  assert.equal(classifySnapshotTicker('AAPL'), 'equity');
  assert.equal(classifySnapshotTicker('BRK-B'), 'equity');
  assert.equal(classifySnapshotTicker('BTC-USD'), 'crypto');
  assert.equal(classifySnapshotTicker('^VIX'), 'fmp');
  assert.equal(classifySnapshotTicker('EURUSD=X'), 'fmp');
  assert.equal(classifySnapshotTicker('DX-Y.NYB'), 'fmp');
  assert.equal(classifySnapshotTicker('CL=F'), 'futures');
});

test('planSnapshotRepair: per-date class counts and totals', () => {
  const plan = planSnapshotRepair({ '2026-12-08': ['AAA', 'CCC', 'BTC-USD', '^VIX', 'EURUSD=X'], '2026-12-07': ['AAA', 'BBB', 'BTC-USD', '^VIX'] });
  assert.deepEqual(plan.dates, ['2026-12-07', '2026-12-08']);
  assert.deepEqual(plan.counts, { equity: 4, crypto: 2, fmp: 3, futures: 0, total: 9 });
  assert.deepEqual(plan.perDate['2026-12-08'].equity, ['AAA', 'CCC']);
  assert.deepEqual(plan.spans.crypto, { 'BTC-USD': { from: '2026-12-07', to: '2026-12-08' } });
  assert.deepEqual(plan.spans.fmp, { '^VIX': { from: '2026-12-07', to: '2026-12-08' }, 'EURUSD=X': { from: '2026-12-08', to: '2026-12-08' } });
});

test('dry run: prints counts per date, fetches nothing, writes nothing', async () => {
  const w = fakeWorld(WORLD);
  const lines = [];
  const orig = console.log; console.log = (...a) => lines.push(a.join(' '));
  let res;
  try { res = await runSnapshotRepair(parseArgs(['--source', 'alpaca-snapshot']), w.deps); } finally { console.log = orig; }
  assert.equal(res.dryRun, true);
  assert.equal(res.selected, 9);
  assert.deepEqual(w.log.batchCalls, []); assert.deepEqual(w.log.cryptoCalls, []); assert.deepEqual(w.log.fmpCalls, []);
  assert.deepEqual(w.log.flushes, []); assert.deepEqual(w.log.reports, []);
  assert.equal(w.log.readKeys.length, 1);
  assert.ok(lines.some((l) => /2026-12-07\s+equity=2\s+crypto=1\s+index_fx=1\s+total=4/.test(l)), lines.join('\n'));
  assert.ok(lines.some((l) => /2026-12-08\s+equity=2\s+crypto=1\s+index_fx=2\s+total=5/.test(l)));
  assert.ok(lines.some((l) => /selected=9/.test(l)));
});

test('apply: replaces exactly the selected keys, one flush per batch, strays never buffered', async () => {
  const w = fakeWorld(WORLD);
  const res = await runSnapshotRepair(parseArgs(['--source', 'alpaca-snapshot', '--apply']), w.deps);
  assert.equal(res.selected, 9); assert.equal(res.replaced, 9); assert.equal(res.left, 0);
  assert.deepEqual(w.log.flushes, [9], 'both dates fit one batch -> ONE flush');
  // equities: one item per (ticker, date) key, 1-day ranges, never a blanket range
  assert.deepEqual(w.log.batchCalls, [['AAA|2026-12-07|2026-12-07', 'BBB|2026-12-07|2026-12-07', 'AAA|2026-12-08|2026-12-08', 'CCC|2026-12-08|2026-12-08']]);
  assert.deepEqual(w.log.cryptoCalls, ['BTC-USD|2026-12-07|2026-12-09'], 'crypto through the crypto bars path');
  assert.deepEqual(w.log.fmpCalls.sort(), ['EURUSD=X|2026-12-08|2026-12-08', '^VIX|2026-12-07|2026-12-08'], 'index/forex through FMP, never Alpaca');
  assert.ok(!w.log.upserts.some((u) => u.includes('2026-01-0')), 'out-of-set bars dropped before the buffer');
  assert.equal(w.master.get('BBB|2026-12-08'), 'alpaca');
  assert.equal(w.master.get('AAA|2026-12-04'), 'alpaca');
  assert.equal(w.master.get('AAA|2026-12-08'), 'alpaca');
  assert.equal(w.master.get('BTC-USD|2026-12-08'), 'alpaca-crypto');
  assert.equal(w.master.get('^VIX|2026-12-07'), 'fmp');
  assert.equal(w.master.size, Object.keys(WORLD).length, 'no key added, none removed');
  assert.equal(res.droppedOutOfSet, 4 + 2 + 1 + 1, 'equity strays + crypto (stray, end+1 day) + one FMP stray per ticker');
  assert.deepEqual(res.byDate['2026-12-08'], { selected: 5, replaced: 5, left: 0 });
  assert.equal(w.log.reports.length, 1);
  assert.equal(w.log.reports[0].obj.selected, 9);
});

test('apply: one flush per BATCH of dates, not per date', async () => {
  const world = {};
  for (const d of ['2026-12-01', '2026-12-02', '2026-12-03', '2026-12-07', '2026-12-08']) { world[`AAA|${d}`] = S; world[`BBB|${d}`] = S; }
  const w = fakeWorld(world);
  const res = await runSnapshotRepair(parseArgs(['--source', 'alpaca-snapshot', '--apply', '--batch-dates', '2']), w.deps);
  assert.deepEqual(w.log.flushes, [4, 4, 2]);
  assert.equal(res.replaced, 10);
});

test('apply: a key with no provider bar keeps its snapshot row and is listed; nothing is deleted', async () => {
  const w = fakeWorld(WORLD, { noBar: ['CCC|2026-12-08'] });
  const res = await runSnapshotRepair(parseArgs(['--source', 'alpaca-snapshot', '--apply']), w.deps);
  assert.equal(res.replaced, 8); assert.equal(res.left, 1);
  assert.equal(w.master.get('CCC|2026-12-08'), S);
  assert.equal(w.master.size, Object.keys(WORLD).length);
  assert.deepEqual(w.log.reports[0].obj.left_keys, { '2026-12-08': ['CCC'] });
  assert.deepEqual(res.byDate['2026-12-08'], { selected: 5, replaced: 4, left: 1 });
});

test('idempotent / resumable: a second run selects only what is still snapshot-sourced', async () => {
  const w = fakeWorld(WORLD, { noBar: ['CCC|2026-12-08'] });
  await runSnapshotRepair(parseArgs(['--source', 'alpaca-snapshot', '--apply']), w.deps);
  w.log.batchCalls.length = 0; w.log.cryptoCalls.length = 0; w.log.fmpCalls.length = 0;
  const res2 = await runSnapshotRepair(parseArgs(['--source', 'alpaca-snapshot', '--apply']), w.deps);
  assert.equal(res2.selected, 1);
  assert.deepEqual(w.log.batchCalls, [['CCC|2026-12-08|2026-12-08']]);
  assert.deepEqual(w.log.cryptoCalls, []); assert.deepEqual(w.log.fmpCalls, []);
});

test('--from/--to bound the selection', async () => {
  const w = fakeWorld(WORLD);
  const res = await runSnapshotRepair(parseArgs(['--source', 'alpaca-snapshot', '--from', '2026-12-08', '--to', '2026-12-08', '--apply']), w.deps);
  assert.equal(res.selected, 5);
  assert.equal(w.master.get('AAA|2026-12-07'), S, 'outside the window: untouched');
});

test('--skip-fmp: index/forex keys are listed, not fetched', async () => {
  const w = fakeWorld(WORLD);
  const res = await runSnapshotRepair(parseArgs(['--source', 'alpaca-snapshot', '--apply', '--skip-fmp']), w.deps);
  assert.deepEqual(w.log.fmpCalls, []);
  assert.equal(res.left, 3);
  assert.equal(w.log.reports[0].obj.index_forex.keys, 3);
  assert.equal(w.log.reports[0].obj.index_forex.right_source, 'fmp');
});

test('apply: hive store still holding a replaced key is reported and fails the run', async () => {
  const w = fakeWorld(WORLD, { hiveLag: ['AAA|2026-12-08'] });
  const res = await runSnapshotRepair(parseArgs(['--source', 'alpaca-snapshot', '--apply']), w.deps);
  assert.equal(res.left, 0);
  assert.equal(res.hiveOnlyLeft, 1);
  let code = null;
  await main(['--source', 'alpaca-snapshot', '--apply'], { skipDotenv: true, exit: (c) => { code = c; }, runSnapshot: async () => res });
  assert.equal(code, 2);
});

test('apply refuses: OPENCLAW_DRY_RUN=1, hive dual-write off with a hive tree, deadline passed', async () => {
  const w = fakeWorld(WORLD);
  const opts = parseArgs(['--source', 'alpaca-snapshot', '--apply']);
  process.env.OPENCLAW_DRY_RUN = '1';
  try { await assert.rejects(() => runSnapshotRepair(opts, w.deps), /OPENCLAW_DRY_RUN/); } finally { delete process.env.OPENCLAW_DRY_RUN; }
  await assert.rejects(() => runSnapshotRepair(opts, { ...w.deps, hiveWriteEnabled: false }), /OPENCLAW_PRICES_HIVE/);
  await assert.rejects(() => runSnapshotRepair(opts, { ...w.deps, now: () => Date.UTC(2026, 11, 10, 19, 31) }), /deadline/);
  assert.deepEqual(w.log.flushes, []);
});

test('apply: a flush that SHRINKS the master aborts', async () => {
  const w = fakeWorld(WORLD);
  const real = w.deps.store.flushPrices;
  w.deps.store.flushPrices = async () => { const r = await real(); return { ...r, total_after: 999 }; };
  await assert.rejects(() => runSnapshotRepair(parseArgs(['--source', 'alpaca-snapshot', '--apply']), w.deps), /row count fell/);
});

test('main dispatches --source to the snapshot repair and exits 0 on a clean dry run', async () => {
  let code = null; let called = null;
  await main(['--source', 'alpaca-snapshot'], { skipDotenv: true, exit: (c) => { code = c; },
    runSnapshot: async (o) => { called = o; return { dryRun: true, selected: 0 }; }, run: async () => { throw new Error('gap mode must not run'); } });
  assert.equal(code, 0); assert.equal(called.source, 'alpaca-snapshot');
});
