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
const { parseArgs, classifySnapshotTicker, planSnapshotRepair, runSnapshotRepair, main,
  applySplitHold, basisHoldReason, inPriceWriteWindow, repairStopAt, loadExceptions } = mod;
const fs = require('node:fs');
const os = require('node:os');
const TMP = fs.mkdtempSync(path.join(os.tmpdir(), 'snap-repair-'));
let excSeq = 0;

const NOON = Date.UTC(2026, 11, 10, 2, 0, 0); // 02:00Z, far from the 19:30Z deadline

// A fake master: key "TICKER|DATE" -> source. readKeys lists the snapshot ones.
function fakeWorld(initial, { noBar = [], hiveLag = [], splits = {}, offBasis = {}, failTickers = [] } = {}) {
  const master = new Map(Object.entries(initial));
  const hive = new Map(Object.entries(initial));
  const log = { batchCalls: [], cryptoCalls: [], fmpCalls: [], flushes: [], upserts: [], readKeys: [], reports: [] };
  let buffer = [];
  const has = (t, d) => !noBar.includes(`${t}|${d}`);
  // Stored snapshot rows are h=10.5 l=9.5 c=10; a same-basis final bar is 10.6/9.4/10.2.
  const bar = (d, k = 1) => ({ t: `${d}T05:00:00Z`, o: 10 * k, h: 10.6 * k, l: 9.4 * k, c: 10.2 * k, v: 1 });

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
        if (failTickers.includes(it.ticker)) { await onTicker(it.ticker, 0, new Error('boom')); continue; }
        const bars = [];
        if (has(it.ticker, it.from)) bars.push(bar(it.from, offBasis[`${it.ticker}|${it.from}`] || 1));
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
      return store.upsertPrices(ticker, [...new Set([from, to, '2026-01-05'])].map((date) => ({ date, close: 10.1 })), 'fmp');
    },
  };
  const readKeys = ({ from, to, layout, withOhlc, withSplits }) => {
    log.readKeys.push({ from, to, layout, withOhlc: !!withOhlc });
    const src = layout === 'hive' ? hive : master;
    const byDate = {};
    for (const [k, s] of src) {
      if (s !== 'alpaca-snapshot') continue;
      const [t, d] = k.split('|');
      if ((from && d < from) || (to && d > to)) continue;
      (byDate[d] = byDate[d] || []).push(t);
    }
    for (const d of Object.keys(byDate)) byDate[d].sort();
    const out = { by_date: byDate, rows: Object.values(byDate).reduce((a, v) => a + v.length, 0), layout: layout === 'hive' ? 'hive' : 'file', total_rows: 1000, peak_rss_kb: 1 };
    if (withSplits) out.splits = splits;
    if (withOhlc) { out.ohlc = {}; for (const [d, ts] of Object.entries(byDate)) { out.ohlc[d] = {}; for (const t of ts) out.ohlc[d][t] = [10.5, 9.5, 10]; } }
    return out;
  };
  const exceptionsFile = path.join(TMP, `exceptions_${excSeq++}.json`);
  const deps = { now: () => NOON, readKeys, store, collector, skipPreflight: true, hasHive: true, hiveWriteEnabled: true, exceptionsPath: exceptionsFile,
    writeReport: (file, obj) => { log.reports.push({ file, obj }); } };
  return { master, hive, log, deps, exceptionsFile };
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
  assert.equal(o.deadline, '12:00', 'overnight default');
  assert.equal(o.allowRth, false);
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
  assert.ok(lines.some((l) => /2026-12-07\s+equity=2\s+crypto=1\s+index_fx=1\s+selected=4\s+split_held=0/.test(l)), lines.join('\n'));
  assert.ok(lines.some((l) => /2026-12-08\s+equity=2\s+crypto=1\s+index_fx=2\s+selected=5\s+split_held=0/.test(l)));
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
  assert.deepEqual(res.byDate['2026-12-08'], { selected: 5, replaced: 5, left: 0, split_held: 0 });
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
  assert.deepEqual(res.byDate['2026-12-08'], { selected: 5, replaced: 4, left: 1, split_held: 0 });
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

test('apply refuses: OPENCLAW_DRY_RUN=1, hive dual-write off with a hive tree, inside the price-write window', async () => {
  const w = fakeWorld(WORLD);
  const opts = parseArgs(['--source', 'alpaca-snapshot', '--apply']);
  process.env.OPENCLAW_DRY_RUN = '1';
  try { await assert.rejects(() => runSnapshotRepair(opts, w.deps), /OPENCLAW_DRY_RUN/); } finally { delete process.env.OPENCLAW_DRY_RUN; }
  await assert.rejects(() => runSnapshotRepair(opts, { ...w.deps, hiveWriteEnabled: false }), /OPENCLAW_PRICES_HIVE/);
  // Thu 2026-12-10 19:31Z = 14:31 ET: snapshots and the EOD collect write prices now
  await assert.rejects(() => runSnapshotRepair(opts, { ...w.deps, now: () => Date.UTC(2026, 11, 10, 19, 31) }), /price-write window/);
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

// ── fix wave: split hold, basis backstop, exceptions file, overnight window ──

test('applySplitHold: holds keys with key_date < ex_date <= today, nothing else', () => {
  const splits = { SNDK: [{ ex_date: '2026-11-20', ratio: '8-for-1', source: 'corporate_actions' }],
    FUT: [{ ex_date: '2026-12-15', ratio: '2-for-1', source: 'corporate_actions' }],
    'BRK-B': [{ ex_date: '2026-08-03', ratio: '1-for-10', source: 'pending_rebackfill' }, { ex_date: '2026-07-01', ratio: '2-for-1', source: 'x' }] };
  const r = applySplitHold({ '2026-06-09': ['SNDK', 'BRK-B', 'AAA', 'FUT'], '2026-11-19': ['SNDK'], '2026-11-20': ['SNDK', 'BRK-B'] }, splits, '2026-12-09');
  assert.deepEqual(r.byDate, { '2026-06-09': ['AAA', 'FUT'], '2026-11-19': [], '2026-11-20': ['SNDK', 'BRK-B'] },
    'ex-date day itself is already post-split; a split not yet effective holds nothing');
  assert.deepEqual(r.held, [
    { ticker: 'SNDK', date: '2026-06-09', ex_date: '2026-11-20', ratio: '8-for-1', source: 'corporate_actions' },
    { ticker: 'BRK-B', date: '2026-06-09', ex_date: '2026-08-03', ratio: '1-for-10', source: 'pending_rebackfill' },
    { ticker: 'SNDK', date: '2026-11-19', ex_date: '2026-11-20', ratio: '8-for-1', source: 'corporate_actions' },
  ]);
});

test('basisHoldReason: same-basis final bars pass, other-basis bars are held', () => {
  const stored = [1650, 1630, 1646.54];                         // SNDK 06-09 snapshot h/l/c
  assert.equal(basisHoldReason(stored, { h: 1662, l: 1628, c: 1655 }), null);
  assert.ok(basisHoldReason(stored, { h: 207.8, l: 203.5, c: 205.8 }), '8-for-1');
  assert.ok(basisHoldReason([10.5, 9.5, 10], { h: 100.6, l: 94, c: 102 }), '1-for-10 reverse');
  // GNLX 2026-12-08 (measured): −36.4 % after the snapshot, session range contains the snapshot -> legitimate
  assert.equal(basisHoldReason([2.57, 2.345, 2.42], { h: 2.57, l: 1.07, c: 1.54 }), null);
  // SUPN 2026-08-05 (measured): constant ≈ 0.84× basis change the split tables do not carry
  assert.equal(basisHoldReason([46.81, 42.91, 46.725], { h: 39.44, l: 36.28, c: 38.73 }), 'range_miss');
  // close far off and the snapshot range NOT contained -> held even though the snapshot close is inside
  assert.equal(basisHoldReason([10.5, 9, 10], { h: 14.5, l: 9.8, c: 14.2 }), 'close_dev');
  // legitimate: +28 % into the close after the snapshot (measured max), range contains the snapshot
  assert.equal(basisHoldReason([10.5, 9.5, 10], { h: 12.9, l: 9.4, c: 12.8 }), null);
  assert.equal(basisHoldReason([10.5, 9.5, 10], { h: 10.6, l: 7.1, c: 7.2 }), null, '−28 % sell-off');
  // 3-for-2 (−33 %) slips under the ±35 % close rule but its range cannot contain the snapshot
  assert.equal(basisHoldReason([10.5, 9.5, 10], { h: 7.07, l: 6.27, c: 6.8 }), 'range_miss');
  // 5-for-4 stock dividend (−20 %): also caught by containment
  assert.equal(basisHoldReason([10.5, 9.5, 10], { h: 8.5, l: 7.5, c: 8.1 }), 'range_miss');
  // small feed difference (snapshot close 2 % above the SIP high) passes
  assert.equal(basisHoldReason([10.5, 9.5, 10], { h: 9.8, l: 9.3, c: 9.7 }), null);
  // rules 2: close within 35 % but high far below / low far above the snapshot's
  assert.equal(basisHoldReason([20, 9.5, 10], { h: 12, l: 9.4, c: 10.2 }), 'high_below');
  assert.equal(basisHoldReason([10.5, 5, 10], { h: 10.6, l: 9.4, c: 10.2 }), 'low_above');
  // long-key rows (FMP) and missing fields: only the rules that can be evaluated
  assert.equal(basisHoldReason([null, null, 10], { close: 10.1 }), null);
  assert.equal(basisHoldReason([null, null, 10], { close: 100 }), 'close_dev');
  // zero-volume carry-forward bar for a no-trade day equals the stale snapshot
  assert.equal(basisHoldReason([0.25, 0.25, 0.25], { h: 0.25, l: 0.25, c: 0.25 }), null);
});

test('dry run shows the split_held count and says the backstop is active', async () => {
  const w = fakeWorld(WORLD, { splits: { AAA: [{ ex_date: '2026-12-08', ratio: '2-for-1', source: 'corporate_actions' }] } });
  const lines = [];
  const orig = console.log; console.log = (...a) => lines.push(a.join(' '));
  let res;
  try { res = await runSnapshotRepair(parseArgs(['--source', 'alpaca-snapshot']), w.deps); } finally { console.log = orig; }
  assert.equal(res.found, 9); assert.equal(res.splitHeld, 1); assert.equal(res.selected, 8);
  assert.ok(lines.some((l) => /2026-12-07\s+equity=1 .*selected=3\s+split_held=1/.test(l)), lines.join('\n'));
  assert.ok(lines.some((l) => /found=9 \| split_held=1 \| selected=8/.test(l)));
  assert.ok(lines.some((l) => /split_held: 1 key\(s\) on 1 ticker\(s\).*AAA\(1; ex 2026-12-08 2-for-1\)/.test(l)));
  assert.ok(lines.some((l) => /basis backstop: active in --apply/.test(l)));
  assert.equal(fs.existsSync(w.exceptionsFile), false, 'dry run writes no exceptions file');
  assert.equal(w.log.readKeys[0].withOhlc, false);
});

test('apply, mixed batch: only the split-affected key is held; it is never fetched and lands in the exceptions file', async () => {
  // AAA split 2-for-1 with ex-date 12-08: AAA|12-07 is pre-split, AAA|12-08 is not.
  const w = fakeWorld(WORLD, { splits: { AAA: [{ ex_date: '2026-12-08', ratio: '2-for-1', source: 'corporate_actions' }] } });
  const res = await runSnapshotRepair(parseArgs(['--source', 'alpaca-snapshot', '--apply']), w.deps);
  assert.equal(res.selected, 8); assert.equal(res.replaced, 8); assert.equal(res.left, 0); assert.equal(res.splitHeld, 1);
  assert.equal(w.master.get('AAA|2026-12-07'), S, 'pre-split key keeps its snapshot row');
  assert.equal(w.master.get('AAA|2026-12-08'), 'alpaca');
  assert.equal(w.master.get('BBB|2026-12-07'), 'alpaca');
  assert.ok(!w.log.batchCalls.flat().includes('AAA|2026-12-07|2026-12-07'), 'held key is not even requested');
  const rep = w.log.reports[0].obj;
  assert.deepEqual(rep.split_held, [{ ticker: 'AAA', date: '2026-12-07', ex_date: '2026-12-08', ratio: '2-for-1', source: 'corporate_actions' }]);
  assert.equal(rep.by_date['2026-12-07'].split_held, 1);
  const exc = loadExceptions(w.exceptionsFile).keys;
  assert.deepEqual(Object.keys(exc), ['AAA|2026-12-07']);
  assert.equal(exc['AAA|2026-12-07'].reason, 'split_held');
  assert.equal(exc['AAA|2026-12-07'].ex_date, '2026-12-08');
});

test('apply, mixed batch: a fetched bar on another price basis is held by the backstop, the rest replaced', async () => {
  // No split on record for CCC, but the provider's bar is 1/8 of the stored snapshot.
  const w = fakeWorld(WORLD, { offBasis: { 'CCC|2026-12-08': 0.125 } });
  const res = await runSnapshotRepair(parseArgs(['--source', 'alpaca-snapshot', '--apply']), w.deps);
  assert.equal(res.selected, 9); assert.equal(res.replaced, 8); assert.equal(res.left, 1); assert.equal(res.basisHeld, 1); assert.equal(res.noBar, 0);
  assert.equal(w.master.get('CCC|2026-12-08'), S, 'held: snapshot row untouched');
  assert.ok(!w.log.upserts.some((u) => u.startsWith('CCC|2026-12-08')), 'the off-basis bar never reached the buffer');
  assert.equal(w.master.get('AAA|2026-12-08'), 'alpaca');
  const rep = w.log.reports[0].obj;
  assert.equal(rep.basis_held.length, 1);
  assert.equal(rep.basis_held[0].ticker, 'CCC'); assert.equal(rep.basis_held[0].rule, 'range_miss');
  assert.deepEqual(rep.basis_held[0].stored_hlc, [10.5, 9.5, 10]);
  assert.deepEqual(rep.basis_held_by_rule, { range_miss: 1 });
  assert.equal(loadExceptions(w.exceptionsFile).keys['CCC|2026-12-08'].reason, 'basis_held');
});

test('apply refuses to replace blind when a selected key has no stored snapshot values', async () => {
  const w = fakeWorld(WORLD);
  const real = w.deps.readKeys;
  w.deps.readKeys = (a) => { const o = real(a); delete o.ohlc; return o; };
  await assert.rejects(() => runSnapshotRepair(parseArgs(['--source', 'alpaca-snapshot', '--apply']), w.deps), /refusing to replace blind/);
  assert.deepEqual(w.log.flushes, []);
});

test('exceptions file: no_bar recorded, merged across runs, cleared once a key is replaced; fetch errors are not no_bar', async () => {
  const w = fakeWorld(WORLD, { noBar: ['CCC|2026-12-08'], failTickers: ['BBB'] });
  fs.writeFileSync(w.exceptionsFile, JSON.stringify({ version: 1, keys: {
    'OLD|2026-06-09': { reason: 'no_bar', recorded_at: 'x' },            // from an earlier run, outside this one
    'AAA|2026-12-08': { reason: 'no_bar', recorded_at: 'x' } } }));      // will be replaced now
  const res = await runSnapshotRepair(parseArgs(['--source', 'alpaca-snapshot', '--apply']), w.deps);
  assert.equal(res.noBar, 1); assert.equal(res.unresolved, 1); assert.equal(res.errors, 1);
  const exc = loadExceptions(w.exceptionsFile).keys;
  assert.deepEqual(Object.keys(exc).sort(), ['CCC|2026-12-08', 'OLD|2026-06-09']);
  assert.equal(exc['CCC|2026-12-08'].reason, 'no_bar');
  assert.equal(w.log.reports[0].obj.unresolved['2026-12-07'][0], 'BBB', 'an errored ticker stays eligible, never excused');
  assert.deepEqual(fs.readdirSync(TMP).filter((f) => f.endsWith('.tmp')), [], 'atomic write');
});

test('exceptions file: an unreadable file stops the run before any fetch', async () => {
  const w = fakeWorld(WORLD);
  fs.writeFileSync(w.exceptionsFile, '{broken');
  await assert.rejects(() => runSnapshotRepair(parseArgs(['--source', 'alpaca-snapshot', '--apply']), w.deps), /unreadable/);
  assert.deepEqual(w.log.batchCalls, []);
});

test('overnight window: the deadline rolls to its next occurrence, capped at the next 09:00 ET weekday', () => {
  const wed2300 = Date.UTC(2026, 11, 9, 23, 0);                       // Wed 18:00 ET
  assert.equal(inPriceWriteWindow(wed2300), false);
  assert.equal(repairStopAt('12:00', wed2300), Date.UTC(2026, 11, 10, 12, 0));
  assert.equal(repairStopAt('16:00', wed2300), Date.UTC(2026, 11, 10, 14, 0), 'capped at Thu 09:00 ET');
  assert.equal(repairStopAt('03:00', Date.UTC(2026, 11, 10, 2, 0)), Date.UTC(2026, 11, 10, 3, 0));
  assert.equal(inPriceWriteWindow(Date.UTC(2026, 11, 9, 21, 30)), true);   // Wed 16:30 ET: EOD collect
  assert.equal(inPriceWriteWindow(Date.UTC(2026, 11, 9, 22, 45)), false);  // Wed 17:45 ET
  assert.equal(inPriceWriteWindow(Date.UTC(2026, 11, 12, 16, 0)), false);  // Saturday
  assert.equal(repairStopAt('12:00', Date.UTC(2026, 11, 12, 16, 0)), Date.UTC(2026, 11, 13, 12, 0)); // Sat -> Sun noon
  assert.equal(repairStopAt('12:00', Date.UTC(2026, 6, 8, 23, 0)), Date.UTC(2026, 6, 9, 12, 0));     // EDT
  assert.equal(repairStopAt('20:00', Date.UTC(2026, 6, 8, 23, 0)), Date.UTC(2026, 6, 9, 13, 0), '09:00 EDT = 13:00Z');
});

test('--allow-rth lets an apply start inside the window', async () => {
  const w = fakeWorld(WORLD);
  const res = await runSnapshotRepair(parseArgs(['--source', 'alpaca-snapshot', '--apply', '--allow-rth', '--deadline', '21:00']),
    { ...w.deps, now: () => Date.UTC(2026, 11, 10, 19, 31) });
  assert.equal(res.replaced, 9);
});
