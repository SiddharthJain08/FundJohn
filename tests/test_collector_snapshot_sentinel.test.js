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
