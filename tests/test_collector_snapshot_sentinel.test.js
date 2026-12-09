'use strict';

/**
 * runIntradaySnapshotPrices: (1) writes a success sentinel that
 * scripts/refetch_prices.py reads as its freshness signal (the snapshot no
 * longer advances data_coverage), (2) never writes one for a failed / empty /
 * dry-run flush. Fake alpaca CLI, stubbed store, temp sentinel path.
 * Run: nice -n 19 node --test tests/test_collector_snapshot_sentinel.test.js
 */

const { test, beforeEach, afterEach } = require('node:test');
const assert = require('node:assert/strict');
const fs     = require('node:fs');
const os     = require('node:os');
const path   = require('node:path');

const root = path.resolve(__dirname, '..');
const dir  = fs.mkdtempSync(path.join(os.tmpdir(), 'snap-sentinel-'));
const bin  = path.join(dir, 'alpaca');
fs.writeFileSync(path.join(dir, 'payload.json'), JSON.stringify({
  AAA: { dailyBar: { o: 1, h: 2, l: 0.5, c: 1.5, v: 100 } },
  BBB: { dailyBar: { o: 3, h: 4, l: 2.5, c: 3.5, v: 200 } },
  CCC: { dailyBar: null },
}));
fs.writeFileSync(bin, `#!/bin/bash\ncat "${dir}/payload.json"\n`);
fs.chmodSync(bin, 0o755);
process.env.ALPACA_CLI_BIN = bin;

const collector = require(path.join(root, 'src/pipeline/collector.js'));
const store     = require(path.join(root, 'src/pipeline/store.js'));

const SENTINEL = path.join(dir, 'state', 'intraday_snapshot_last.json');
let saved, buffered, flushImpl;

beforeEach(() => {
  process.env.OPENCLAW_SNAPSHOT_SENTINEL = SENTINEL;
  fs.rmSync(path.dirname(SENTINEL), { recursive: true, force: true });
  buffered = [];
  flushImpl = async () => ({ flushed: buffered.length, total_after: 1000, rows: buffered });
  saved = { upsertPrices: store.upsertPrices, flushPrices: store.flushPrices };
  store.upsertPrices = async (ticker, bars, source) => { for (const b of bars) buffered.push({ ticker, ...b, source }); return bars.length; };
  store.flushPrices = async () => flushImpl();
});
afterEach(() => {
  Object.assign(store, saved);
  delete process.env.OPENCLAW_SNAPSHOT_SENTINEL;
});

test('rows are buffered as alpaca-snapshot and a success sentinel is written after the flush', async () => {
  const t0 = Date.now();
  const n = await collector.runIntradaySnapshotPrices(['AAA', 'BBB', 'CCC']);
  assert.equal(n, 2);
  assert.ok(buffered.every((r) => r.source === 'alpaca-snapshot'));
  const s = JSON.parse(fs.readFileSync(SENTINEL, 'utf8'));
  assert.equal(s.date, collector._etParts().date);
  assert.equal(s.rows, 2);
  assert.equal(s.source, 'alpaca-snapshot');
  assert.deepEqual(s.requested, { equity: 3, crypto: 0, index: 0, forex: 0 }, 'per-class requested counts');
  assert.deepEqual(s.built, { equity: 2, crypto: 0, index: 0, forex: 0 }, 'per-class built counts');
  assert.ok(Date.parse(s.finished_at) >= t0 - 1000);
  assert.deepEqual(fs.readdirSync(path.dirname(SENTINEL)), ['intraday_snapshot_last.json'], 'atomic write leaves no tmp file');
});

test('failed flush: throws and writes no sentinel', async () => {
  flushImpl = async () => { throw new Error('disk full'); };
  await assert.rejects(() => collector.runIntradaySnapshotPrices(['AAA', 'BBB']), /disk full/);
  assert.equal(fs.existsSync(SENTINEL), false);
});

test('nothing durable (dry-run flush / zero rows): no sentinel', async () => {
  flushImpl = async () => ({ flushed: 0, total_after: 0, dry_run: true, would_have_written: 2 });
  await collector.runIntradaySnapshotPrices(['AAA', 'BBB']);
  assert.equal(fs.existsSync(SENTINEL), false);
  flushImpl = async () => 0;
  await collector.runIntradaySnapshotPrices(['CCC']);
  assert.equal(fs.existsSync(SENTINEL), false);
});

test('a failed run leaves an earlier sentinel untouched (the reader binds on finished_at)', async () => {
  await collector.runIntradaySnapshotPrices(['AAA']);
  const before = fs.readFileSync(SENTINEL, 'utf8');
  flushImpl = async () => { throw new Error('boom'); };
  await assert.rejects(() => collector.runIntradaySnapshotPrices(['AAA']));
  assert.equal(fs.readFileSync(SENTINEL, 'utf8'), before);
});

// A ticker that has not traded today still returns a `dailyBar` — its LAST
// session's bar (probed 2026-12-09: ALUB.WS t=2026-12-03, AIIA.U t=2026-12-07).
// Stamping today's date on it fabricates a bar for a day with no trade, and no
// final bar will ever exist to replace it (>= 3,009 such rows in the master).
test('_snapshotToPriceRow drops a dailyBar that belongs to an earlier session', () => {
  const f = collector._snapshotToPriceRow;
  const bar = (t) => ({ o: 1, h: 2, l: 0.5, c: 1.5, v: 100, t });
  assert.equal(f('ALUB-WS', { dailyBar: bar('2026-12-03T05:00:00Z') }, '2026-12-09'), null);
  assert.deepEqual(f('SPY', { dailyBar: bar('2026-12-09T05:00:00Z') }, '2026-12-09'),
    { ticker: 'SPY', date: '2026-12-09', open: 1, high: 2, low: 0.5, close: 1.5, volume: 100 });
  // kill switch: the old behaviour (last session's bar filed under today)
  process.env.OPENCLAW_SNAPSHOT_KEEP_STALE_DAILYBAR = '1';
  try {
    assert.equal(f('ALUB-WS', { dailyBar: bar('2026-12-03T05:00:00Z') }, '2026-12-09').date, '2026-12-09');
  } finally { delete process.env.OPENCLAW_SNAPSHOT_KEEP_STALE_DAILYBAR; }
  // crypto bars are UTC days: the 12-10 UTC bar must not be filed under ET 12-09
  assert.equal(f('BTC-USD', { dailyBar: bar('2026-12-10T00:00:00Z') }, '2026-12-09'), null);
  // no timestamp on the bar (older payloads / fixtures) -> unchanged behaviour
  assert.deepEqual(f('X', { dailyBar: { o: 1, h: 1, l: 1, c: 1, v: 1 } }, '2026-12-09'),
    { ticker: 'X', date: '2026-12-09', open: 1, high: 1, low: 1, close: 1, volume: 1 });
});
