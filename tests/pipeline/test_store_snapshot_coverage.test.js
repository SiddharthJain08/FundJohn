'use strict';

/**
 * Intraday-snapshot rows ('alpaca-snapshot' = today's PARTIAL daily bar) are
 * written to the prices master but must never advance data_coverage: the EOD
 * collect decides what to fetch from coverage, so a coverage row that already
 * says "today" makes it skip the ticker and the partial bar is never replaced
 * by the final one (231,921 such rows, 2026-06-09 -> 12-08).
 *
 * Postgres and the parquet writer are stubbed at module load — no DB, no master.
 * Run: nice -n 19 node --test tests/pipeline/test_store_snapshot_coverage.test.js
 */

const { test, beforeEach } = require('node:test');
const assert = require('node:assert/strict');
const path   = require('node:path');
const Module = require('module');

const ROOT = path.resolve(__dirname, '..', '..');

let coverageCalls = [];
let written = [];
let coverageDateTo = {}; // ticker -> date_to served to getGaps

const origLoad = Module._load;
Module._load = function (request, parent, ...rest) {
  if (request.includes('database/postgres')) {
    return {
      query: async (text, values) => {
        if (/INSERT INTO data_coverage/.test(text)) {
          coverageCalls.push({ ticker: values[0], dataType: values[1], from: values[2], to: values[3], rows: values[4] });
          const cur = coverageDateTo[values[0]];
          if (!cur || values[3] > cur) coverageDateTo[values[0]] = values[3];
          return { rows: [] };
        }
        if (/FROM data_coverage WHERE ticker=\$1/.test(text)) {
          const to = coverageDateTo[values[0]];
          return { rows: to ? [{ date_from: new Date('2020-01-02T00:00:00Z'), date_to: new Date(`${to}T00:00:00Z`) }] : [] };
        }
        return { rows: [] };
      },
    };
  }
  if (request.includes('data/parquet_store')) {
    return { writePrices: async (rows) => { written = written.concat(rows); return written.length; } };
  }
  return origLoad.call(this, request, parent, ...rest);
};

const store = require(path.join(ROOT, 'src/pipeline/store.js'));

const bar  = (d, c) => ({ t: `${d}T05:00:00Z`, o: c, h: c, l: c, c, v: 1000 });
const snap = (d, c) => ({ date: d, open: c, high: c, low: c, close: c, volume: 10 });

beforeEach(() => {
  coverageCalls = []; written = []; coverageDateTo = {};
  delete process.env.OPENCLAW_DRY_RUN;
});

test('snapshot rows are written to the master but commit NO coverage', async () => {
  await store.upsertPrices('AAPL', [snap('2026-12-08', 200)], 'alpaca-snapshot');
  await store.upsertPrices('MSFT', [snap('2026-12-08', 400)], 'alpaca-snapshot');
  const res = await store.flushPrices();
  assert.equal(res.flushed, 2);
  assert.equal(written.length, 2, 'the redeploy needs the partial bar intraday — it is still written');
  assert.ok(written.every((r) => r.source === 'alpaca-snapshot'));
  assert.deepEqual(coverageCalls, [], 'a partial bar must not advance data_coverage');
});

test('the EOD collect still sees day D as a gap after a snapshot of day D', async () => {
  coverageDateTo.AAPL = '2026-12-07';
  await store.upsertPrices('AAPL', [snap('2026-12-08', 200)], 'alpaca-snapshot');
  await store.flushPrices();
  assert.deepEqual(await store.getGaps('AAPL', 'prices', '2026-12-01', '2026-12-08'),
    [{ from: '2026-12-08', to: '2026-12-08' }]);
});

test('mixed buffer: coverage is committed from the real rows only', async () => {
  await store.upsertPrices('AAPL', [bar('2026-12-04', 198), bar('2026-12-07', 199)], 'alpaca');
  await store.upsertPrices('AAPL', [snap('2026-12-08', 200)], 'alpaca-snapshot');
  await store.upsertPrices('MSFT', [snap('2026-12-08', 400)], 'alpaca-snapshot');
  await store.upsertPrices('BTC-USD', [bar('2026-12-08', 60000)], 'alpaca-crypto');
  const res = await store.flushPrices();
  assert.equal(res.flushed, 5);
  assert.equal(written.length, 5);
  assert.deepEqual(coverageCalls, [
    { ticker: 'AAPL', dataType: 'prices', from: '2026-12-04', to: '2026-12-07', rows: 2 },
    { ticker: 'BTC-USD', dataType: 'prices', from: '2026-12-08', to: '2026-12-08', rows: 1 },
  ]);
});

test('non-snapshot rows commit coverage exactly as before (every other source)', async () => {
  await store.upsertPrices('AAPL', [bar('2026-12-07', 199), bar('2026-12-08', 200)], 'alpaca');
  await store.upsertPrices('^VIX', [{ date: '2026-12-08', open: 15, high: 16, low: 14, close: 15 }], 'fmp');
  await store.upsertPrices('ETH-USD', [bar('2026-12-08', 3000)], 'alpaca-crypto');
  await store.upsertPrices('OLD', [bar('2026-12-08', 1)]); // default source
  const res = await store.flushPrices();
  assert.equal(res.flushed, 5);
  assert.deepEqual(coverageCalls, [
    { ticker: 'AAPL', dataType: 'prices', from: '2026-12-07', to: '2026-12-08', rows: 2 },
    { ticker: '^VIX', dataType: 'prices', from: '2026-12-08', to: '2026-12-08', rows: 1 },
    { ticker: 'ETH-USD', dataType: 'prices', from: '2026-12-08', to: '2026-12-08', rows: 1 },
    { ticker: 'OLD', dataType: 'prices', from: '2026-12-08', to: '2026-12-08', rows: 1 },
  ]);
});

test('SNAPSHOT_SOURCE is exported for the collector', () => {
  assert.equal(store.SNAPSHOT_SOURCE, 'alpaca-snapshot');
});
