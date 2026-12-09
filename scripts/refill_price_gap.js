#!/usr/bin/env node
'use strict';

/**
 * refill_price_gap.js — targeted append-only refill for a hole in
 * data/master/prices.parquet.
 *
 * WHY THIS EXISTS (2026-09-26): a 2026-09-15 johnbot restart SIGKILLed the
 * EOD collect mid-write, and a 2026-09-16 global OOM did it again. Result:
 * 1,490 / 1,491 rows on those two sessions vs ~6,500 on neighbouring days —
 * every lookback crossing 09-15/09-16 is reading a partial panel (SPY, AAPL,
 * MSFT, NVDA, GOOGL among the missing). This script closes exactly that kind
 * of hole for an arbitrary --from/--to window.
 *
 * DESIGN (mirrors scripts/backfill_price_history.js's proven path):
 *   fillPricesAlpacaBatch -> store.upsertPrices (buffer) -> store.flushPrices()
 *   -> parquet_store.append_dedup (idempotent UPSERT on (ticker,date)).
 *
 * CORE INVARIANT — APPEND-ONLY: this script only ADDS rows. It never deletes,
 * truncates, or rewrites a row the ticker already has correctly. That means
 * it does NOT do a blanket fillPricesAlpaca(ticker, from, to) for every
 * candidate ticker — append_dedup's mode='replace' means an incoming batch
 * row WINS on a (ticker,date) key conflict, so re-fetching a date the ticker
 * already holds would silently overwrite a perfectly good existing row with
 * a (possibly-stale-quote) re-fetch. Instead, selectMissing() computes each
 * ticker's exact CONTIGUOUS run of missing sessions and only that range is
 * requested.
 *
 * TICKER SET: equity tickers (lib/price_panel.is_equity_ticker semantics —
 * ported inline below, see isEquityTicker) that have a row on the trading
 * session immediately before --from OR immediately after --to (i.e. were
 * actively trading around the hole) but are missing a row on at least one
 * session inside [--from, --to]. Session dates and the before/after anchor
 * dates are read from data/master/trading_calendar.parquet (active=true)
 * rather than assumed from calendar-day arithmetic, so this is correct
 * across weekends/holidays and even if [--from,--to] itself contains a
 * session where EVERY ticker's row is missing (a total-blackout day, exactly
 * this incident's shape) — trading_calendar still says it was a session.
 *
 * BOUNDED READ: the ticker x date panel needed to compute the above is read
 * via a python3 subprocess using pyarrow.dataset with column projection
 * (['ticker','date'] only) and a date-`isin` filter, which pyarrow/parquet
 * prunes by row-group min/max stats — never `pd.read_parquet` of the whole
 * 640MB/19.4M-row file. Measured on the live master for the 09-15/09-16 hole:
 * ~136MB peak RSS, <1s wall, ~16k rows fetched (see task-1-report.md).
 *
 * SAFETY
 *  - HARD DEADLINE, does not roll to tomorrow. scripts/backfill_price_history.js's
 *    deadlineTs() rolls the deadline to the next day once `now` is past it —
 *    fine for an operator-launched one-off, wrong here: a run started after
 *    19:30 UTC must refuse to start, not run straight through the 20:15Z
 *    collect / 21:30Z fleet start tonight.
 *  - The writer and the daily collector both go through
 *    parquet_store.append_dedup, which takes an exclusive fcntl flock on a
 *    {path}.lock sidecar BEFORE its read-scan-then-atomic-replace (tmp +
 *    os.replace) of prices.parquet. Concurrent writers do NOT silently lose
 *    rows — flock serializes them, and whichever one loses the race blocks
 *    up to 30s and then THROWS (TimeoutError) if the other is still holding
 *    the lock (src/data/parquet_store.py `_file_lock`). That failure mode is
 *    exactly as bad for us in practice: a daily collect that hits this
 *    script's lock and times out is a failed production cycle, not a merge.
 *    The deadline exists to keep this script's write finished — clean slot,
 *    lock released — well before the collector's own write starts, so
 *    neither process ever has to wait on the other's lock at all.
 *    (Note: this is a DIFFERENT timeout from the 30s lock timeout above —
 *    that one bounds waiting for the lock; this one bounds the writer
 *    subprocess itself once it holds it.)
 *  - Before starting any fetch, and before every flush, this refuses to
 *    proceed once `now + write-margin >= deadline` (write-margin is
 *    `--write-margin <minutes>`, default 5 — matching parquet_store.js's own
 *    write_prices op timeout, the 5-min SIGKILL on the Python writer
 *    subprocess — clamped to a floor of 1 minute) — so a flush is never
 *    *started* close enough to the deadline that it could still be running
 *    when the collector's own write begins.
 *  - Flush invariant: after every flushPrices(), this requires
 *    total_after === (running total before) + flushed, and aborts loudly
 *    otherwise. Because selectMissing() only ever requests dates a ticker
 *    is verified NOT to have, every flushed row is a brand-new key, so this
 *    should hold exactly; a mismatch means either a concurrent writer touched
 *    the master mid-run, or OPENCLAW_DRY_RUN=1 leaked into the environment
 *    (store.js's OWN dry-run gate, distinct from this script's --dry-run,
 *    which would make flushPrices() a silent no-op that still resolves).
 *  - Idempotent / resumable by construction: there is no checkpoint file.
 *    A re-run recomputes the missing set straight from the master, so a
 *    partial run (deadline hit, crash, ^C) can simply be re-run.
 *  - Preflight refuses to run against a prices.parquet that does not exist
 *    or is implausibly small (e.g. this script's own dev worktree has no
 *    data/ at all — data/* is gitignored — so accidentally running it there
 *    fails closed instead of silently writing a fresh, nearly-empty parquet
 *    under the worktree).
 *  - Never touches data_coverage directly — flushPrices()'s own
 *    _commitPriceCoverage derives it from the rows that were actually
 *    written, same as the daily collector.
 *
 * Usage:
 *   node scripts/refill_price_gap.js --from 2026-09-15 --to 2026-09-16                # dry run (default)
 *   node scripts/refill_price_gap.js --from 2026-09-15 --to 2026-09-16 --apply
 *   node scripts/refill_price_gap.js --from 2026-09-15 --to 2026-09-16 --apply --limit 50   # smoke test
 *   node scripts/refill_price_gap.js --from 2026-09-15 --to 2026-09-16 --apply --write-margin 10  # wider safety margin
 *
 * SECOND MODE — `--source alpaca-snapshot` (2026-12-09): REPLACE the partial
 * intraday bars the snapshot stage left in the master with final daily bars.
 * See the block comment above runSnapshotRepair(). Default is still a dry run.
 *   node scripts/refill_price_gap.js --source alpaca-snapshot                       # dry run: key counts per date
 *   node scripts/refill_price_gap.js --source alpaca-snapshot --from 2026-12-07 --to 2026-12-08 --apply
 *   node scripts/refill_price_gap.js --source alpaca-snapshot --apply [--deadline 12:00] [--batch-dates 10] [--skip-fmp] [--report FILE] [--exceptions FILE] [--allow-rth]
 *     (--deadline here = NEXT occurrence of HH:MM UTC, default 12:00, capped at the next
 *      Mon–Fri 09:00 ET; --apply refuses to start Mon–Fri 09:00–17:45 ET without --allow-rth)
 *   node scripts/refill_price_gap.js --source alpaca-snapshot --master-dir /root/openclaw/data/master   # dry run from a worktree
 */

const path = require('path');
const fs = require('fs');

const ROOT = path.resolve(__dirname, '..');
const PRICES_PATH = path.join(ROOT, 'data', 'master', 'prices.parquet');
const CALENDAR_PATH = path.join(ROOT, 'data', 'master', 'trading_calendar.parquet');
const PYTHON_BIN = process.env.PYTHON_BIN || 'python3';

// write_prices' own SIGKILL timeout (src/data/parquet_store.js) — a full
// append_dedup rewrite of the master is bounded by this; used as this
// script's default "don't start work we can't safely finish" margin.
const DEFAULT_WRITE_MARGIN_MS = 5 * 60_000;

// Stored source label of intraday partial bars (store.js SNAPSHOT_SOURCE).
const SNAPSHOT_SOURCE = 'alpaca-snapshot';

// ── Equity-ticker gate (lib/price_panel.is_equity_ticker, JS twin) ───────────
// True for cash-equity / ETF tickers; False for indices (^…), crypto
// (…-USD), futures (…=F) and forex (…=X). Kept identical to the Python
// definition in src/lib/price_panel.py — do not let these drift.
function isEquityTicker(ticker) {
  const t = String(ticker);
  return !t.startsWith('^') && !t.includes('-USD') && !t.includes('=F') && !t.includes('=X');
}

// ── argv parsing ──────────────────────────────────────────────────────────
function parseArgs(argv) {
  const arg = (name, def) => {
    const i = argv.indexOf(`--${name}`);
    return i >= 0 && i + 1 < argv.length ? argv[i + 1] : def;
  };
  const has = (name) => argv.includes(`--${name}`);

  const apply = has('apply');
  const dryRunFlag = has('dry-run');
  if (apply && dryRunFlag) {
    throw new Error('--apply and --dry-run are mutually exclusive (default is dry-run; pass --apply to write)');
  }

  const from = arg('from', null);
  const to = arg('to', null);
  const dateRe = /^\d{4}-\d{2}-\d{2}$/;

  // --source alpaca-snapshot: REPLACE mode (see runSnapshotRepair). The window
  // is optional there — the selection is "every key whose stored source is the
  // snapshot label", bounded by --from/--to when given.
  const source = arg('source', null);
  if (source !== null) {
    if (source !== SNAPSHOT_SOURCE) {
      throw new Error(`--source: only '${SNAPSHOT_SOURCE}' is supported, got ${JSON.stringify(source)}`);
    }
    if ((from && !dateRe.test(from)) || (to && !dateRe.test(to))) throw new Error('--from/--to must be YYYY-MM-DD');
    if (from && to && to < from) throw new Error('--to must be >= --from');
    if (has('limit')) throw new Error('--limit is not supported with --source (bound the run with --from/--to)');
    const batchDates = parseInt(arg('batch-dates', '10'), 10);
    if (!Number.isFinite(batchDates) || batchDates <= 0) throw new Error('--batch-dates must be a positive integer');
    const masterDir = arg('master-dir', null);
    if (masterDir && apply) {
      throw new Error('--master-dir is read-only (dry run): --apply always writes the master of this checkout');
    }
    const wm = parseInt(arg('write-margin', '5'), 10);
    if (!Number.isFinite(wm)) throw new Error('--write-margin must be a number of minutes');
    return {
      source, from, to, apply, dryRun: !apply,
      // Next occurrence of HH:MM UTC (rolls to tomorrow — see repairStopAt):
      // start after the EOD collect, stop well before the next session.
      deadline: String(arg('deadline', '12:00')),
      writeMarginMs: Math.max(1, wm) * 60_000,
      batchDates, masterDir, report: arg('report', null), skipFmp: has('skip-fmp'),
      allowRth: has('allow-rth'), exceptions: arg('exceptions', null),
    };
  }

  if (!from || !to) throw new Error('--from and --to are required (YYYY-MM-DD, inclusive)');
  if (!dateRe.test(from) || !dateRe.test(to)) throw new Error('--from/--to must be YYYY-MM-DD');
  if (to < from) throw new Error('--to must be >= --from');

  const limit = parseInt(arg('limit', '0'), 10);
  const flushEvery = parseInt(arg('flush-every', '400'), 10);
  if (!Number.isFinite(limit) || limit < 0) throw new Error('--limit must be a non-negative integer');
  if (!Number.isFinite(flushEvery) || flushEvery <= 0) throw new Error('--flush-every must be a positive integer');

  // --write-margin <minutes>: how close to --deadline a flush may START
  // (see the SAFETY note above). Default 5 min matches parquet_store.js's
  // own write_prices op timeout — the 5-min SIGKILL on the Python writer
  // subprocess, NOT the 30s _file_lock contention timeout — clamped to a
  // floor of 1 minute rather than rejected, since 0/negative would defeat
  // the whole guard.
  const writeMarginRaw = arg('write-margin', '5');
  const writeMarginMinutes = parseInt(writeMarginRaw, 10);
  if (!Number.isFinite(writeMarginMinutes)) throw new Error('--write-margin must be a number of minutes');
  const writeMarginMs = Math.max(1, writeMarginMinutes) * 60_000;

  return {
    from,
    to,
    apply,
    dryRun: !apply, // default ON
    limit,
    deadline: String(arg('deadline', '19:30')),
    flushEvery,
    writeMarginMs,
  };
}

// TODAY at deadline HH:MM UTC. Unlike backfill_price_history.js's
// deadlineTs(), this never rolls to tomorrow when `now` is already past it —
// see the SAFETY note above.
function deadlineTs(deadlineStr, now = Date.now()) {
  const m = /^(\d{1,2}):(\d{2})$/.exec(deadlineStr);
  if (!m) throw new Error(`--deadline must be HH:MM (UTC), got ${JSON.stringify(deadlineStr)}`);
  const h = Number(m[1]);
  const mi = Number(m[2]);
  const d = new Date(now);
  d.setUTCHours(h, mi, 0, 0);
  return d.getTime();
}

// ── Pure ticker-set selection ────────────────────────────────────────────
//
// byDate: Map<dateStr, Set<ticker>> — every session date AND both anchor
//   dates should have an entry (an empty Set is valid — it means nobody
//   traded that day, or the collect wrote nothing at all).
// sessions: ordered array of active-session date strings, ascending,
//   covering [from, to] inclusive (from trading_calendar.parquet).
// anchorBefore / anchorAfter: the active session immediately outside
//   [from, to] on each side (either may be null at the edge of history).
//
// Returns:
//   items            — [{ ticker, from, to }], one per ticker per CONTIGUOUS
//                       run of missing sessions (never a blanket [from,to]
//                       fetch — see the APPEND-ONLY note at the top of file).
//   missingTickers    — sorted list of tickers with >=1 missing session.
//   beforeCounts      — { date: count } of tickers present on each session,
//                       as found (i.e. "before" this run's writes).
//   anchorTickerCount — |tickers present on anchorBefore OR anchorAfter|
//                       (this script's selection rule).
//   anchorTickerCountAnd / missingCountAnd — the stricter "present on BOTH
//                       anchors" diagnostic some manual verification passes
//                       use; reported alongside so an operator comparing the
//                       two numbers sees why they differ (tickers with data
//                       on only one side of the hole — new listings, recent
//                       delistings) instead of being left to guess.
function selectMissing({ byDate, sessions, anchorBefore, anchorAfter }) {
  const setFor = (d) => (d && byDate.has(d) ? byDate.get(d) : new Set());
  const beforeSet = setFor(anchorBefore);
  const afterSet = setFor(anchorAfter);

  const anchorTickers = new Set();
  for (const t of beforeSet) anchorTickers.add(t);
  for (const t of afterSet) anchorTickers.add(t);

  const isPresent = (d, ticker) => byDate.has(d) && byDate.get(d).has(ticker);

  const items = [];
  const missingTickers = [];
  for (const ticker of anchorTickers) {
    if (!isEquityTicker(ticker)) continue;
    const runs = [];
    let runStart = null;
    for (let i = 0; i < sessions.length; i++) {
      const d = sessions[i];
      if (!isPresent(d, ticker)) {
        if (runStart === null) runStart = d;
      } else if (runStart !== null) {
        runs.push([runStart, sessions[i - 1]]);
        runStart = null;
      }
    }
    if (runStart !== null) runs.push([runStart, sessions[sessions.length - 1]]);
    if (runs.length) {
      missingTickers.push(ticker);
      for (const [f, t] of runs) items.push({ ticker, from: f, to: t });
    }
  }
  missingTickers.sort();

  const beforeCounts = {};
  for (const d of sessions) beforeCounts[d] = setFor(d).size;

  // Diagnostic-only: the AND-anchor / any-missing-session count some manual
  // verification passes report. Not used for selection.
  let anchorTickerCountAnd = 0;
  let missingCountAnd = 0;
  for (const t of beforeSet) {
    if (!afterSet.has(t) || !isEquityTicker(t)) continue;
    anchorTickerCountAnd++;
    if (sessions.some((d) => !isPresent(d, t))) missingCountAnd++;
  }

  return {
    items,
    missingTickers,
    beforeCounts,
    anchorTickerCount: [...anchorTickers].filter(isEquityTicker).length,
    anchorTickerCountAnd,
    missingCountAnd,
  };
}

// ── Bounded panel reader (real I/O — never exercised by tests) ──────────────
//
// Single python3 subprocess: reads the active-session window from
// trading_calendar.parquet (column+date-range projected) to get sessions +
// anchors, then reads prices.parquet with columns=['ticker','date'] and a
// date-isin filter (row-group pruned, never the whole file). Reports its own
// peak RSS (resource.getrusage) and the master's total row count (parquet
// footer metadata only — no data read) so the invariant check in run() has a
// baseline.
const PANEL_PY_SRC = `
import sys, json, resource
import pyarrow.dataset as ds
import pyarrow.parquet as pq
from datetime import date as _date, timedelta

from_s, to_s, prices_path, cal_path = sys.argv[1:5]
from_d = _date.fromisoformat(from_s)
to_d = _date.fromisoformat(to_s)
pad_lo = from_d - timedelta(days=14)
pad_hi = to_d + timedelta(days=14)

cal = ds.dataset(cal_path, format='parquet')
ctab = cal.to_table(
    columns=['date', 'active'],
    filter=(ds.field('date') >= pad_lo) & (ds.field('date') <= pad_hi) & (ds.field('active') == True),
)
cdf = ctab.to_pandas().sort_values('date')
cdf['date_s'] = cdf['date'].astype(str)

sessions = [d for d in cdf['date_s'] if from_s <= d <= to_s]
before = cdf.loc[cdf['date_s'] < from_s, 'date_s']
after = cdf.loc[cdf['date_s'] > to_s, 'date_s']
anchor_before = before.iloc[-1] if len(before) else None
anchor_after = after.iloc[0] if len(after) else None

if not sessions:
    print(json.dumps({'error': 'no_active_sessions', 'from': from_s, 'to': to_s}))
    sys.exit(1)

all_dates = list(sessions)
if anchor_before is not None:
    all_dates.append(anchor_before)
if anchor_after is not None:
    all_dates.append(anchor_after)

pdset = ds.dataset(prices_path, format='parquet')
ptab = pdset.to_table(columns=['ticker', 'date'], filter=ds.field('date').isin(all_dates))
pdf = ptab.to_pandas()
rows = pdf.values.tolist()

total_rows = pq.read_metadata(prices_path).num_rows
peak_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

print(json.dumps({
    'sessions': sessions,
    'anchor_before': anchor_before,
    'anchor_after': anchor_after,
    'rows': rows,
    'total_rows': total_rows,
    'peak_rss_kb': peak_kb,
}))
`.trim();

function readTradingPanel({ from, to, pricesPath = PRICES_PATH, calendarPath = CALENDAR_PATH, root = ROOT, pythonBin = PYTHON_BIN }) {
  const { spawnSync } = require('child_process');
  const r = spawnSync(pythonBin, ['-c', PANEL_PY_SRC, from, to, pricesPath, calendarPath], {
    cwd: root,
    env: { ...process.env, PYTHONPATH: root },
    maxBuffer: 256 * 1024 * 1024,
    encoding: 'utf8',
  });
  if (r.error) throw r.error;
  if (r.status !== 0) {
    throw new Error(`readTradingPanel: python3 exited ${r.status}: ${(r.stderr || '').slice(0, 2000)}`);
  }
  const parsed = JSON.parse(r.stdout);
  if (parsed && parsed.error) {
    throw new Error(`readTradingPanel: ${parsed.error} for [${parsed.from}, ${parsed.to}]`);
  }
  return parsed;
}

function panelToByDate(rows) {
  const byDate = new Map();
  for (const row of rows) {
    const ticker = row[0];
    const date = row[1];
    if (!byDate.has(date)) byDate.set(date, new Set());
    byDate.get(date).add(ticker);
  }
  return byDate;
}

function fmtCounts(counts) {
  return Object.entries(counts)
    .map(([d, n]) => `${d}=${n}`)
    .join(' | ');
}

// ── Append-only enforcement wrapper (F1, fix round 1) ───────────────────────
//
// store.upsertPrices only ever BUFFERS rows in memory; the actual
// (ticker,date) dedup/replace happens later, on flush, in
// append_dedup(mode='replace'). That means a bar Alpaca hands back OUTSIDE
// the [from,to] range this script computed for a ticker (an off-by-one on
// the exchange's --start/--end boundary, a neighbouring session slipping
// into the response, …) would silently overwrite a perfectly good existing
// row at flush time — exactly the class of bug the APPEND-ONLY invariant at
// the top of this file exists to prevent. The post-flush total_after
// invariant does NOT catch this: it only checks the row-COUNT delta, not
// which dates moved, so a same-count swap would sail through it clean.
//
// Rather than audit for this after the fact, this wraps the shared
// `store.upsertPrices` for the life of the apply run so any bar outside
// THAT ticker's own requested run(s) is dropped before it ever reaches the
// buffer — append-only BY CONSTRUCTION, not by later audit.
// collector.js requires the `store` module object and calls
// `store.upsertPrices(...)` off it at both call sites (fillPricesAlpaca and
// _fetchMultiBarsChunk), never a destructured reference — see collector.js
// requiring './store' near the top and both call sites using `store.` — so
// mutating the property here takes effect on every path
// collector.fillPricesAlpacaBatch can take (multi-bars and the per-ticker
// fallback alike).
//
// Date derivation mirrors store.js's `_priceRow` (`b.date || iso(b.t)`) —
// kept in sync deliberately, same spirit as isEquityTicker above. A bar with
// NO derivable date is passed through to the real upsertPrices, which has
// always rejected it itself (_priceRow returns null, not counted as
// written); it is not counted as "dropped_out_of_range" here since that
// label specifically means "had a date, and it was wrong to buffer."
function _deriveBarDate(bar) {
  if (bar && bar.date) return bar.date;
  if (bar && bar.t) {
    const d = new Date(bar.t);
    if (!Number.isNaN(d.getTime())) return d.toISOString().slice(0, 10);
  }
  return null;
}

// items: the exact [{ticker,from,to}] list this run is fetching (post
// --limit). Returns { restore(), droppedTotal(), droppedByTicker }.
function wrapAppendOnlyUpsert(store, items) {
  const original = store.upsertPrices;
  const rangesByTicker = new Map();
  for (const it of items) {
    if (!rangesByTicker.has(it.ticker)) rangesByTicker.set(it.ticker, []);
    rangesByTicker.get(it.ticker).push([it.from, it.to]);
  }
  const droppedByTicker = new Map();

  store.upsertPrices = async function guardedUpsertPrices(ticker, bars, source) {
    const ranges = rangesByTicker.get(ticker);
    if (!ranges || !ranges.length) {
      // Defensive only — every upsertPrices call on the apply path is fed by
      // this run's own `items`, so this should be unreachable. Fail closed
      // rather than trust an unrequested ticker's write.
      const n = Array.isArray(bars) ? bars.length : 0;
      if (n) droppedByTicker.set(ticker, (droppedByTicker.get(ticker) || 0) + n);
      console.warn(`[refill] append-only guard: ${ticker} called upsertPrices outside this run's item set — dropping ${n} bar(s).`);
      return 0;
    }
    const inRange = [];
    let droppedHere = 0;
    for (const b of bars || []) {
      const d = _deriveBarDate(b);
      const ok = d === null || ranges.some(([f, t]) => d >= f && d <= t);
      if (ok) inRange.push(b);
      else droppedHere++;
    }
    if (droppedHere) droppedByTicker.set(ticker, (droppedByTicker.get(ticker) || 0) + droppedHere);
    return original.call(store, ticker, inRange, source);
  };

  return {
    restore() {
      store.upsertPrices = original;
    },
    droppedTotal() {
      let n = 0;
      for (const v of droppedByTicker.values()) n += v;
      return n;
    },
    droppedByTicker,
  };
}

// ── Orchestrator ─────────────────────────────────────────────────────────
//
// deps lets tests stub every side-effecting collaborator: now(), readPanel(),
// store, collector. store/collector are only ever required for real on the
// apply path (see below) so a dry run touches neither Postgres, parquet, nor
// Alpaca by construction.
async function run(opts, deps = {}) {
  const now = deps.now || (() => Date.now());
  const pricesPath = deps.pricesPath || PRICES_PATH;
  const calendarPath = deps.calendarPath || CALENDAR_PATH;
  const root = deps.root || ROOT;
  const pythonBin = deps.pythonBin || PYTHON_BIN;
  const readPanel = deps.readPanel || ((args) => readTradingPanel({ ...args, root, pythonBin }));
  const writeMarginMs = deps.writeMarginMs ?? opts.writeMarginMs ?? DEFAULT_WRITE_MARGIN_MS;

  const STOP_AT = deadlineTs(opts.deadline, now());
  if (now() >= STOP_AT) {
    throw new Error(
      `deadline ${opts.deadline} UTC has already passed for today — refusing to start ` +
        `(a rollover to tomorrow would risk running through the collect/fleet window)`
    );
  }

  if (!deps.skipPreflight) {
    if (!fs.existsSync(pricesPath)) {
      throw new Error(`prices master not found at ${pricesPath} — refusing to run (wrong ROOT / worktree?)`);
    }
    const sz = fs.statSync(pricesPath).size;
    if (sz < 100 * 1024 * 1024) {
      throw new Error(`prices master at ${pricesPath} is only ${sz} bytes — refusing to run (looks wrong)`);
    }
  }

  console.log(`[refill] master: ${pricesPath}`);
  console.log(`[refill] window: ${opts.from} .. ${opts.to} | deadline ${opts.deadline} UTC | mode ${opts.dryRun ? 'DRY-RUN' : 'APPLY'}`);

  const panel = readPanel({ from: opts.from, to: opts.to, pricesPath, calendarPath });
  const byDate = panelToByDate(panel.rows);
  const sel = selectMissing({
    byDate,
    sessions: panel.sessions,
    anchorBefore: panel.anchor_before,
    anchorAfter: panel.anchor_after,
  });

  console.log(`[refill] sessions: ${panel.sessions.join(', ')} | anchors: ${panel.anchor_before} / ${panel.anchor_after}`);
  console.log(`[refill] before counts: ${fmtCounts(sel.beforeCounts)}`);
  console.log(
    `[refill] anchor tickers (OR rule, this run's selection): ${sel.anchorTickerCount} | ` +
      `missing (any missing session): ${sel.missingTickers.length} | fetch items: ${sel.items.length}`
  );
  console.log(
    `[refill] AND-anchor diagnostic (present both sides): ${sel.anchorTickerCountAnd} | ` +
      `missing under AND: ${sel.missingCountAnd} ` +
      `(difference from the OR numbers above = tickers with data on only one side of the hole)`
  );
  console.log(`[refill] reader: bounded pyarrow.dataset (column+date-filtered) | peak RSS ${panel.peak_rss_kb} KB | master rows (before) ${panel.total_rows}`);

  let items = sel.items;
  if (opts.limit > 0) items = items.slice(0, opts.limit);
  if (opts.limit > 0 && items.length < sel.items.length) {
    console.log(`[refill] --limit ${opts.limit} applied: ${items.length}/${sel.items.length} items this run`);
  }

  if (opts.dryRun) {
    console.log(`[refill] DRY RUN — would fetch ${items.length} item(s) covering ${sel.missingTickers.length} ticker(s). No writes performed.`);
    return { dryRun: true, sel, items, panel };
  }

  // ---- apply path: only now touch store/collector (Postgres + Alpaca) ----
  if (process.env.OPENCLAW_DRY_RUN === '1') {
    // store.js has its OWN dry-run gate (distinct from this script's --dry-run):
    // with this env var set, flushPrices() no-ops and resolves {flushed:0,
    // total_after:0, dry_run:true} instead of throwing — which would otherwise
    // look like a silent, successful, zero-row apply. Refuse outright instead
    // of relying solely on the per-flush check below to catch it.
    throw new Error(
      `OPENCLAW_DRY_RUN=1 is set in the environment — store.flushPrices() would silently ` +
        `no-op instead of writing. Unset it before running --apply.`
    );
  }
  const store = deps.store || require(path.join(ROOT, 'src/pipeline/store'));
  const collector = deps.collector || require(path.join(ROOT, 'src/pipeline/collector'));

  const FETCH_CUTOFF = STOP_AT - writeMarginMs;

  let expectedTotal = panel.total_rows;
  let fetched = 0;
  let rowsWritten = 0;
  let errors = 0;
  let totalCalls = 0;
  let stoppedOnDeadline = false;

  // F1 — append-only BY CONSTRUCTION: only bars inside a ticker's own
  // requested run(s) (this run's `items`) can ever reach store's buffer.
  // Installed for the fetch/flush loop only, always restored after (even on
  // an early throw) so a monkey-patched store.upsertPrices never outlives
  // this run.
  const appendOnlyGuard = wrapAppendOnlyUpsert(store, items);
  try {
    for (let i = 0; i < items.length; i += opts.flushEvery) {
      if (now() >= FETCH_CUTOFF) {
        console.log(
          `[refill] within the ${writeMarginMs}ms write-margin of the ${opts.deadline} UTC deadline — ` +
            `stopping before the next slice (${i}/${items.length} items done).`
        );
        stoppedOnDeadline = true;
        break;
      }
      const slice = items.slice(i, i + opts.flushEvery);

      const { calls } = await collector.fillPricesAlpacaBatch(slice, {
        onTicker: async (ticker, written, err) => {
          fetched++;
          rowsWritten += written;
          if (err) {
            errors++;
            console.warn(`[refill] ${ticker}: ${String(err.message || err).slice(0, 150)}`);
          }
        },
      });
      totalCalls += calls;

      // Re-check AFTER the fetch, BEFORE the flush: fillPricesAlpacaBatch can
      // fall back to per-ticker calls (up to `flushEvery` of them, each up to
      // ~30s) for a whole slice, so the cutoff can be crossed mid-slice even
      // though it wasn't at the top of the loop. Do not flush past it — the
      // just-fetched rows sit only in store's in-memory buffer (nothing
      // durable), so dropping them here just means a re-run re-fetches that
      // slice from Alpaca; safe, if wasteful of API calls.
      if (now() >= FETCH_CUTOFF) {
        console.warn(
          `[refill] deadline margin reached mid-slice — DROPPING ${slice.length} tickers' buffered rows ` +
            `instead of flushing, to stay clear of the ${opts.deadline} UTC deadline. Re-run to pick them up ` +
            `(idempotent — nothing was written).`
        );
        stoppedOnDeadline = true;
        break;
      }

      const res = await store.flushPrices();
      if (res === 0 || res === null || res === undefined) {
        // Nothing was buffered (e.g. every item in this slice genuinely has no
        // bars — a holiday for that ticker, or already-covered by a prior slice
        // in the same run). Nothing to check or log.
      } else if (typeof res !== 'object') {
        throw new Error(`[refill] flushPrices() returned an unexpected value (${JSON.stringify(res)}) — aborting.`);
      } else if (res.dry_run) {
        // store.js's OWN dry-run gate (OPENCLAW_DRY_RUN=1), distinct from this
        // script's --dry-run: flushPrices() no-op'd instead of writing. The
        // upfront env check above should have caught this before we got here;
        // this is defense-in-depth in case the env var changed mid-run.
        throw new Error(
          `[refill] flushPrices() returned dry_run:true (OPENCLAW_DRY_RUN=1 in the environment) — ` +
            `it did NOT write. Aborting instead of silently reporting a successful apply.`
        );
      } else {
        const flushed = res.flushed || 0;
        const expectAfter = expectedTotal + flushed;
        if (res.total_after !== expectAfter) {
          throw new Error(
            `[refill] FLUSH INVARIANT VIOLATED: expected total_after=${expectAfter} ` +
              `(prev ${expectedTotal} + flushed ${flushed}), got ${res.total_after}. ` +
              `Aborting — check for a concurrent writer (the 20:15Z collect / redeploy).`
          );
        }
        expectedTotal = res.total_after;
        if (flushed) {
          console.log(
            `[refill] flushed ${flushed} rows | master total ${expectedTotal} | ` +
              `${Math.min(i + opts.flushEvery, items.length)}/${items.length} items | ${errors} err | ` +
              `rss=${Math.round(process.memoryUsage().rss / 1048576)}MB`
          );
        }
      }
    }
  } finally {
    appendOnlyGuard.restore();
  }

  const droppedOutOfRange = appendOnlyGuard.droppedTotal();
  console.log(
    `[refill] DONE — ${fetched}/${items.length} items fetched | ${rowsWritten} rows written | ${errors} errors | ` +
      `${totalCalls} Alpaca CLI calls | dropped_out_of_range=${droppedOutOfRange}`
  );
  if (stoppedOnDeadline) {
    console.log(`[refill] stopped early on the deadline guard — re-run to pick up the remaining items (idempotent, no checkpoint needed).`);
  }
  if (droppedOutOfRange) {
    console.warn(
      `[refill] append-only guard dropped ${droppedOutOfRange} out-of-range bar(s) before buffering — ` +
        `see per-ticker counts: ${[...appendOnlyGuard.droppedByTicker.entries()].map(([t, n]) => `${t}=${n}`).join(', ')}`
    );
  }

  const after = readPanel({ from: opts.from, to: opts.to, pricesPath, calendarPath });
  const afterByDate = panelToByDate(after.rows);
  const selAfter = selectMissing({
    byDate: afterByDate,
    sessions: after.sessions,
    anchorBefore: after.anchor_before,
    anchorAfter: after.anchor_after,
  });
  console.log(`[refill] after counts: ${fmtCounts(selAfter.beforeCounts)}`);
  console.log(`[refill] still missing after this run: ${selAfter.missingTickers.length} ticker(s) (some genuinely did not trade)`);

  return { dryRun: false, sel, selAfter, fetched, rowsWritten, errors, totalCalls, stoppedOnDeadline, droppedOutOfRange };
}

// ── --source alpaca-snapshot: replace partial intraday bars with final bars ──
//
// WHY (2026-12-09): until the coverage fix, an intraday snapshot (today's
// PARTIAL daily bar, source 'alpaca-snapshot') advanced data_coverage, so the
// EOD collect skipped the ticker and the final bar never replaced it —
// 231,921 partial rows on 50 dates (2026-06-09 → 12-08). The gap mode above
// cannot fix them: selectMissing() only targets ABSENT rows.
//
// This mode is the one place this script deliberately REPLACES rows, and it is
// fenced accordingly:
//   * selection = exactly the (ticker, date) keys whose stored source is the
//     snapshot label right now (bounded read, src/data/snapshot_bars.py);
//   * SPLIT HOLD: a key whose ticker has a forward/reverse split or stock
//     dividend with key_date < ex_date <= today is NOT selected. Bars are
//     stored split-adjusted as of the day they were fetched
//     (docs/reference/sp7-adjustment-convention.md §4); a bar fetched today for
//     a pre-split date comes back on the post-split basis while its stored
//     neighbours are on the old one (SNDK 8-for-1 on 2026-11-20: stored 06-08
//     close 1642.00, a refetched 06-09 would be ≈ 205.8). Those keys wait for
//     the audited supersede re-backfill and are listed under `split_held`;
//   * BASIS BACKSTOP (heldByBasis): whatever the split tables miss, a fetched
//     bar is refused unless it is compatible with the stored snapshot it would
//     replace — a final daily bar's range must contain the intraday snapshot;
//   * only a returned bar whose key is in the selected set reaches the store
//     buffer (wrapKeySetUpsert) — a neighbouring date can never be overwritten;
//   * no deletes: a key the provider has no bar for keeps its snapshot row and
//     is listed in the report (`left_keys`);
//   * same client, feed and adjustment as the EOD collect: equities through
//     collector.fillPricesAlpacaBatch (multi-bars, 1Day, --adjustment split,
//     --feed sip → source 'alpaca'), crypto through fillPricesAlpacaCrypto
//     ('alpaca-crypto'), index/forex through fillPricesFmpHistorical ('fmp' —
//     their snapshot rows came from an FMP quote and are never sent to Alpaca);
//   * one flush per BATCH of dates (--batch-dates, default 10 ≈ 50k rows): each
//     flush rewrites the whole master (tmp + os.replace) and the hive year part;
//   * keys that legitimately keep their snapshot row (split_held, basis_held,
//     no_bar) are recorded in a durable exceptions file that the
//     `snapshot_bars_stale` system check subtracts and the collector's snapshot
//     self-heal skips (no_bar);
//   * idempotent / resumable with no checkpoint: a re-run selects whatever is
//     still snapshot-sourced.
function classifySnapshotTicker(ticker) {
  const t = String(ticker);
  if (/^\^/.test(t)) return 'fmp';
  if (/=F$/.test(t)) return 'futures';
  if (/-USD$/.test(t)) return 'crypto';
  if (/=X$|\.NYB$/.test(t)) return 'fmp';
  return 'equity';
}

function _plusDays(iso, n) {
  return new Date(Date.parse(`${iso}T00:00:00Z`) + n * 86400_000).toISOString().slice(0, 10);
}

function _etParts(ms) {
  const d = new Date(ms);
  const date = new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York' }).format(d);
  const parts = Object.fromEntries(new Intl.DateTimeFormat('en-US', {
    timeZone: 'America/New_York', hour12: false, weekday: 'short', hour: '2-digit', minute: '2-digit',
  }).formatToParts(d).map((p) => [p.type, p.value]));
  return { date, weekday: parts.weekday, hhmm: `${parts.hour === '24' ? '00' : parts.hour}:${parts.minute}` };
}

// The hours in which something else writes prices.parquet: intraday snapshots
// during RTH and the 16:15 ET EOD collect (≈ 70 min). A replace flush holds the
// master's file lock for the whole rewrite; a collector that waits on it longer
// than 30 s fails its cycle. Mon–Fri 09:00–17:45 ET.
const PRICE_WRITE_WINDOW_ET = ['09:00', '17:45'];
function inPriceWriteWindow(ms) {
  const { weekday, hhmm } = _etParts(ms);
  if (weekday === 'Sat' || weekday === 'Sun') return false;
  return hhmm >= PRICE_WRITE_WINDOW_ET[0] && hhmm < PRICE_WRITE_WINDOW_ET[1];
}

// Next instant (strictly after `ms`) at which the price-write window opens.
function nextPriceWriteWindowStart(ms) {
  for (let k = 0; k <= 8; k++) {
    const day = new Date(ms + k * 86400_000);
    for (const utcHour of [13, 14]) { // 09:00 ET is 13:00Z (EDT) or 14:00Z (EST)
      const cand = Date.UTC(day.getUTCFullYear(), day.getUTCMonth(), day.getUTCDate(), utcHour, 0, 0);
      const p = _etParts(cand);
      if (cand > ms && p.hhmm === PRICE_WRITE_WINDOW_ET[0] && p.weekday !== 'Sat' && p.weekday !== 'Sun') return cand;
    }
  }
  return ms + 86400_000;
}

// Repair-mode stop time: the NEXT occurrence of --deadline HH:MM UTC (this mode
// is meant to start in the evening and run overnight, so unlike the gap mode
// the deadline rolls to tomorrow), capped at the next price-write window.
function repairStopAt(deadlineStr, ms) {
  let stop = deadlineTs(deadlineStr, ms);
  if (stop <= ms) stop += 86400_000;
  return Math.min(stop, nextPriceWriteWindowStart(ms));
}

// byDate: { date: [tickers] } → dates (sorted), per-date tickers by class,
// per-ticker date spans for the per-ticker providers, and class counts.
function planSnapshotRepair(byDate) {
  const dates = Object.keys(byDate).filter((d) => byDate[d].length).sort();
  const perDate = {};
  const counts = { equity: 0, crypto: 0, fmp: 0, futures: 0, total: 0 };
  const spans = { crypto: {}, fmp: {} };
  for (const d of dates) {
    const row = { equity: [], crypto: [], fmp: [], futures: [] };
    for (const t of byDate[d]) {
      const cls = classifySnapshotTicker(t);
      row[cls].push(t);
      counts[cls]++;
      counts.total++;
      if (cls === 'crypto' || cls === 'fmp') {
        const sp = spans[cls][t];
        if (!sp) spans[cls][t] = { from: d, to: d };
        else { if (d < sp.from) sp.from = d; if (d > sp.to) sp.to = d; }
      }
    }
    perDate[d] = row;
  }
  return { dates, perDate, counts, spans };
}

// SPLIT HOLD (pure). splits: { ticker: [{ex_date, ratio, source}] } in universe
// form. → { byDate (selection without the held keys), held: [{ticker, date,
// ex_date, ratio, source}] }. A key is held when key_date < ex_date <= today;
// with several such events the LATEST is reported.
function applySplitHold(byDate, splits, today) {
  const out = {};
  const held = [];
  for (const [d, tickers] of Object.entries(byDate || {})) {
    out[d] = [];
    for (const t of tickers) {
      const evs = (splits && (splits[t] || splits[String(t).replace('.', '-')])) || [];
      let hit = null;
      for (const e of evs) {
        if (d < e.ex_date && e.ex_date <= today && (!hit || e.ex_date > hit.ex_date)) hit = e;
      }
      if (hit) held.push({ ticker: t, date: d, ex_date: hit.ex_date, ratio: hit.ratio, source: hit.source });
      else out[d].push(t);
    }
  }
  return { byDate: out, held };
}

// BASIS BACKSTOP (pure). stored = [high, low, close] of the snapshot row a
// fetched bar would replace; bar = the fetched daily bar. Returns null (ok) or
// the name of the rule that holds it. The snapshot is a prefix of the session,
// so on the same price basis the final bar's range CONTAINS the snapshot's.
//   range_miss — [low, high] misses the stored snapshot close by more than 5 %
//                (tolerance for feed differences: the snapshot is the CLI's
//                default feed, the bar is SIP);
//   high_below — high < 0.65 × snapshot high;   low_above — low > 1.5 × snapshot low;
//   close_dev  — close more than ±35 % from the snapshot close, UNLESS the bar's
//                range contains the snapshot's whole [low, high] (within 5 %):
//                then the move happened after the snapshot on the same basis.
// Measured on real final bars vs the stored snapshots (2026-06-11, 08-05, 12-08;
// 11,362 keys after the split hold): close deviation p99 3–9 %, max 36.4 % (GNLX
// 12-08, 2.42 → 1.54 with the session range 1.07–2.57 containing the snapshot —
// legitimate, hence the exemption); 4 holds, all range_miss — SUPN on both
// dates at a constant ≈ 0.84× (a basis change the split tables do not carry),
// DGZ and MSC 08-05 (final range 9 % below the stored close).
// A 2-for-1 fails close_dev/high_below; a 3-for-2, 5-for-4 or small reverse
// split that stays inside ±35 % fails range_miss.
const BASIS_RULES = { closeDev: 0.35, highMin: 0.65, lowMax: 1.5, contain: 0.05 };
function basisHoldReason(stored, bar) {
  if (!stored) return null;
  const [sh, sl, sc] = stored;
  const num = (v) => (typeof v === 'number' && Number.isFinite(v) && v > 0 ? v : null);
  const h = num(bar.h ?? bar.high);
  const l = num(bar.l ?? bar.low);
  const c = num(bar.c ?? bar.close);
  const SH = num(sh); const SL = num(sl); const SC = num(sc);
  const lo = l ? l * (1 - BASIS_RULES.contain) : null;
  const hi = h ? h * (1 + BASIS_RULES.contain) : null;
  if (SC && lo && hi && (SC > hi || SC < lo)) return 'range_miss';
  if (SH && h && h < SH * BASIS_RULES.highMin) return 'high_below';
  if (SL && l && l > SL * BASIS_RULES.lowMax) return 'low_above';
  if (SC && c && Math.abs(c / SC - 1) > BASIS_RULES.closeDev) {
    const containsSnapshotRange = SH && SL && lo && hi && SL >= lo && SH <= hi;
    if (!containsSnapshotRange) return 'close_dev';
  }
  return null;
}

// Bounded reader (real I/O — tests stub it): streamed columns, source + date
// filter. layout: 'auto' (hive when at least as new as the file), 'file', 'hive'.
function readSnapshotKeys({ from, to, masterDir, layout = 'auto', withOhlc = false, withSplits = false, root = ROOT, pythonBin = PYTHON_BIN }) {
  const { spawnSync } = require('child_process');
  const args = [path.join(root, 'src', 'data', 'snapshot_bars.py'), '--source', SNAPSHOT_SOURCE, '--layout', layout];
  if (from) args.push('--from', from);
  if (to) args.push('--to', to);
  if (masterDir) args.push('--master-dir', masterDir);
  if (withOhlc) args.push('--with-ohlc');
  if (withSplits) args.push('--with-splits');
  const r = spawnSync(pythonBin, args, {
    cwd: root,
    env: { ...process.env, PYTHONPATH: root },
    maxBuffer: 512 * 1024 * 1024,
    encoding: 'utf8',
  });
  if (r.error) throw r.error;
  if (r.status !== 0) throw new Error(`readSnapshotKeys: python3 exited ${r.status}: ${(r.stderr || '').slice(0, 2000)}`);
  return JSON.parse(r.stdout);
}

// Only bars whose (ticker, date) is in `keySet` reach the store buffer, and —
// when `stored` (Map key → [high, low, close]) is given — only bars that pass
// the basis backstop. Refused bars are kept in `held` for the report.
function wrapKeySetUpsert(store, keySet, stored = null) {
  const original = store.upsertPrices;
  let dropped = 0;
  const accepted = new Set();
  const held = new Map(); // key → { rule, stored, fetched }
  store.upsertPrices = async function keySetUpsertPrices(ticker, bars, source) {
    const keep = [];
    for (const b of bars || []) {
      const d = _deriveBarDate(b);
      const k = d === null ? null : `${ticker}|${String(d).slice(0, 10)}`;
      if (k === null || !keySet.has(k)) { dropped++; continue; }
      const rule = stored ? basisHoldReason(stored.get(k), b) : null;
      if (rule) {
        held.set(k, { rule, stored: stored.get(k), fetched: [b.h ?? b.high ?? null, b.l ?? b.low ?? null, b.c ?? b.close ?? null] });
        continue;
      }
      keep.push(b);
      accepted.add(k);
    }
    if (!keep.length) return 0;
    return original.call(store, ticker, keep, source);
  };
  return { restore() { store.upsertPrices = original; }, dropped: () => dropped, accepted, held };
}

function _keySet(byDate) {
  const out = new Set();
  for (const [d, tickers] of Object.entries(byDate || {})) for (const t of tickers) out.add(`${t}|${d}`);
  return out;
}

// ── Exceptions file ─────────────────────────────────────────────────────────
// Keys that legitimately KEEP their snapshot row, with the reason:
//   split_held — waits for the supersede re-backfill;
//   basis_held — the provider's bar is on another price basis than the row;
//   no_bar     — the provider has no daily bar for that ticker/date.
// Read by the `snapshot_bars_stale` system check (subtracted, counted apart)
// and by the collector's snapshot self-heal (no_bar keys are not re-requested
// every day). Runtime state beside the snapshot sentinel under output/;
// OPENCLAW_SNAPSHOT_EXCEPTIONS overrides. Merged across runs, tmp + rename.
function exceptionsPath(env = process.env) {
  return env.OPENCLAW_SNAPSHOT_EXCEPTIONS || path.join(ROOT, 'output', 'snapshot_bar_exceptions.json');
}

function loadExceptions(file) {
  try {
    const j = JSON.parse(fs.readFileSync(file, 'utf8'));
    return { version: 1, keys: (j && typeof j.keys === 'object' && j.keys) || {} };
  } catch (e) {
    if (e.code === 'ENOENT') return { version: 1, keys: {} };
    throw new Error(`exceptions file ${file} is unreadable (${e.message}) — fix or move it; refusing to overwrite`);
  }
}

function saveExceptions(file, data, nowMs) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = `${file}.${process.pid}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify({ version: 1, updated_at: new Date(nowMs).toISOString(), keys: data.keys }));
  fs.renameSync(tmp, file);
}

async function runSnapshotRepair(opts, deps = {}) {
  const now = deps.now || (() => Date.now());
  const masterDir = opts.masterDir || deps.masterDir || path.dirname(deps.pricesPath || PRICES_PATH);
  const pricesPath = path.join(masterDir, 'prices.parquet');
  const readKeys = deps.readKeys || ((a) => readSnapshotKeys({ ...a, masterDir }));
  const writeMarginMs = deps.writeMarginMs ?? opts.writeMarginMs ?? DEFAULT_WRITE_MARGIN_MS;
  const today = _etParts(now()).date;

  if (!opts.dryRun && !opts.allowRth && inPriceWriteWindow(now())) {
    throw new Error(
      `inside the price-write window (Mon–Fri ${PRICE_WRITE_WINDOW_ET[0]}–${PRICE_WRITE_WINDOW_ET[1]} ET: intraday snapshots + EOD collect) — ` +
        `a replace flush would hold the master lock against them. Run it after the collect, or pass --allow-rth.`
    );
  }
  const STOP_AT = repairStopAt(opts.deadline, now());
  if (!deps.skipPreflight) {
    if (!fs.existsSync(pricesPath)) throw new Error(`prices master not found at ${pricesPath} — refusing to run (wrong ROOT / worktree? pass --master-dir for a dry run)`);
    const sz = fs.statSync(pricesPath).size;
    if (sz < 100 * 1024 * 1024) throw new Error(`prices master at ${pricesPath} is only ${sz} bytes — refusing to run (looks wrong)`);
  }

  console.log(`[repair] master: ${pricesPath}`);
  console.log(`[repair] select: source='${SNAPSHOT_SOURCE}' window ${opts.from || '(open)'} .. ${opts.to || '(open)'} | mode ${opts.dryRun ? 'DRY-RUN' : 'APPLY'}` +
    `${opts.dryRun ? '' : ` | stop at ${new Date(STOP_AT).toISOString()}`}`);

  const sel = readKeys({ from: opts.from, to: opts.to, layout: 'auto', withSplits: true, withOhlc: !opts.dryRun });
  const found = _keySet(sel.by_date).size;
  const hold = applySplitHold(sel.by_date || {}, sel.splits || {}, today);
  const plan = planSnapshotRepair(hold.byDate);
  const selectedKeys = _keySet(hold.byDate);
  const selected = selectedKeys.size;
  const splitHeldByDate = {};
  for (const h of hold.held) splitHeldByDate[h.date] = (splitHeldByDate[h.date] || 0) + 1;
  const allDates = Object.keys(sel.by_date || {}).sort();

  console.log(`[repair] reader: layout=${sel.layout} | peak RSS ${sel.peak_rss_kb} KB | master rows ${sel.total_rows}`);
  for (const d of allDates) {
    const r = plan.perDate[d] || { equity: [], crypto: [], fmp: [], futures: [] };
    console.log(`[repair]   ${d}  equity=${r.equity.length}  crypto=${r.crypto.length}  index_fx=${r.fmp.length}` +
      `${r.futures.length ? `  futures=${r.futures.length}` : ''}  selected=${hold.byDate[d].length}  split_held=${splitHeldByDate[d] || 0}`);
  }
  const estCalls = plan.dates.reduce((a, d) => a + Math.ceil(plan.perDate[d].equity.length / 200), 0)
    + Object.keys(plan.spans.crypto).length + (opts.skipFmp ? 0 : Object.keys(plan.spans.fmp).length);
  console.log(
    `[repair] snapshot keys found=${found} | split_held=${hold.held.length} | selected=${selected} on ${plan.dates.length} date(s): ` +
      `equity=${plan.counts.equity} crypto=${plan.counts.crypto} index_fx=${plan.counts.fmp} futures=${plan.counts.futures} | ` +
      `est. provider calls ${estCalls} | flushes ${Math.ceil(plan.dates.length / opts.batchDates)}`
  );
  if (hold.held.length) {
    const byT = new Map();
    for (const h of hold.held) { const e = byT.get(h.ticker) || { n: 0, ex: h.ex_date, ratio: h.ratio }; e.n++; byT.set(h.ticker, e); }
    console.log(`[repair] split_held: ${hold.held.length} key(s) on ${byT.size} ticker(s) have a split ex-date after the key date (as of ${today}) — NOT selected, left for the supersede re-backfill: ` +
      [...byT.entries()].sort().map(([t, e]) => `${t}(${e.n}; ex ${e.ex} ${e.ratio})`).join(', '));
  }
  console.log(`[repair] basis backstop: active in --apply (needs fetched bars) — holds a bar when [low, high] misses the stored snapshot close by > ${BASIS_RULES.contain * 100}%, ` +
    `high < ${BASIS_RULES.highMin}× snapshot high, low > ${BASIS_RULES.lowMax}× snapshot low, or close deviates > ${BASIS_RULES.closeDev * 100}% ` +
    `without the bar's range containing the snapshot's range`);
  if (plan.counts.fmp) {
    console.log(`[repair] index/forex: ${plan.counts.fmp} key(s) on ${Object.keys(plan.spans.fmp).length} ticker(s) ` +
      `(${Object.keys(plan.spans.fmp).join(', ')}) — written from an FMP quote, right source = FMP historical-price-eod ('fmp'); ` +
      `${opts.skipFmp ? 'SKIPPED (--skip-fmp)' : 'refetched through collector.fillPricesFmpHistorical'}; never sent to Alpaca`);
  }
  if (plan.counts.futures) console.log(`[repair] futures: ${plan.counts.futures} key(s) — no provider, left as-is`);

  if (opts.dryRun) {
    console.log('[repair] DRY RUN — nothing fetched, nothing written (no report, no exceptions file).');
    return { dryRun: true, found, selected, splitHeld: hold.held.length, splitHeldKeys: hold.held, plan };
  }

  // ---- apply path ----
  if (process.env.OPENCLAW_DRY_RUN === '1') {
    throw new Error('OPENCLAW_DRY_RUN=1 is set in the environment — store.flushPrices() would silently no-op. Unset it before running --apply.');
  }
  const hasHive = deps.hasHive ?? fs.existsSync(path.join(masterDir, 'prices'));
  const hiveWriteEnabled = deps.hiveWriteEnabled ?? (process.env.OPENCLAW_PRICES_HIVE === '1');
  if (hasHive && !hiveWriteEnabled) {
    throw new Error(
      'a hive tree exists under data/master/prices but OPENCLAW_PRICES_HIVE is not 1 in this environment — the ' +
        'replace would land in prices.parquet only and hive readers would keep the partial bars. Refusing.'
    );
  }
  const excFile = deps.exceptionsPath || opts.exceptions || exceptionsPath();
  const exceptions = loadExceptions(excFile); // before any fetch: an unreadable file must stop the run early

  const stored = new Map();
  for (const [d, m] of Object.entries(sel.ohlc || {})) for (const [t, v] of Object.entries(m)) stored.set(`${t}|${d}`, v);
  const unchecked = [...selectedKeys].filter((k) => !stored.has(k)).length;
  if (unchecked) {
    throw new Error(`[repair] ${unchecked} selected key(s) have no stored snapshot values to check a fetched bar against — refusing to replace blind.`);
  }

  const store = deps.store || require(path.join(ROOT, 'src/pipeline/store'));
  const collector = deps.collector || require(path.join(ROOT, 'src/pipeline/collector'));
  const FETCH_CUTOFF = STOP_AT - writeMarginMs;

  let expectedTotal = sel.total_rows;
  let errors = 0;
  let totalCalls = 0;
  let stoppedOnDeadline = false;
  let flushes = 0;
  const erroredTickers = new Set();
  const attemptedDates = new Set();
  let perTickerAttempted = false;
  const guard = wrapKeySetUpsert(store, selectedKeys, stored);
  const t0 = now();
  try {
    for (let i = 0; i < plan.dates.length; i += opts.batchDates) {
      if (now() >= FETCH_CUTOFF) { stoppedOnDeadline = true; break; }
      const batch = plan.dates.slice(i, i + opts.batchDates);

      // Per-ticker providers ride in the first batch (47 calls on the live
      // master): crypto bars (end + 1 day — the bar of UTC day D starts at
      // D 00:00Z; the key-set guard drops the extra day) and FMP EOD history.
      if (i === 0) {
        for (const [ticker, sp] of Object.entries(plan.spans.crypto)) {
          try { await collector.fillPricesAlpacaCrypto(ticker, sp.from, _plusDays(sp.to, 1)); totalCalls++; } catch (e) {
            errors++; erroredTickers.add(ticker); console.warn(`[repair] ${ticker} (crypto): ${String(e.message || e).slice(0, 150)}`);
          }
        }
        if (!opts.skipFmp) {
          for (const [ticker, sp] of Object.entries(plan.spans.fmp)) {
            try { await collector.fillPricesFmpHistorical(ticker, sp.from, sp.to); totalCalls++; } catch (e) {
              errors++; erroredTickers.add(ticker); console.warn(`[repair] ${ticker} (index/forex): ${String(e.message || e).slice(0, 150)}`);
            }
          }
        }
      }

      // Equities: one 1-day item per key → fillPricesAlpacaBatch groups them by
      // date and sends ≤ 200 symbols per multi-bars request.
      const items = [];
      for (const d of batch) for (const t of plan.perDate[d].equity) items.push({ ticker: t, from: d, to: d });
      if (items.length) {
        const { calls } = await collector.fillPricesAlpacaBatch(items, {
          onTicker: async (ticker, _written, err) => {
            if (err) { errors++; erroredTickers.add(ticker); console.warn(`[repair] ${ticker}: ${String(err.message || err).slice(0, 150)}`); }
          },
        });
        totalCalls += calls;
      }

      if (now() >= FETCH_CUTOFF) {
        console.warn(`[repair] deadline margin reached mid-batch — dropping this batch's buffered rows unflushed; re-run to pick them up.`);
        stoppedOnDeadline = true;
        break;
      }

      const res = await store.flushPrices();
      if (res && typeof res === 'object') {
        if (res.dry_run) throw new Error('[repair] flushPrices() returned dry_run:true — it did NOT write. Aborting.');
        flushes++;
        // A replace never changes the row count. Fewer rows = something was
        // lost: stop. More rows = a concurrent writer appended (collect /
        // intraday snapshot) — harmless to this run, but say so.
        if (Number.isFinite(expectedTotal) && Number.isFinite(res.total_after)) {
          if (res.total_after < expectedTotal) {
            throw new Error(`[repair] master row count fell: ${expectedTotal} -> ${res.total_after} after a replace-only flush. Aborting.`);
          }
          if (res.total_after > expectedTotal) {
            console.warn(`[repair] master grew ${expectedTotal} -> ${res.total_after} during the run (concurrent writer) — continuing.`);
          }
          expectedTotal = res.total_after;
        }
        console.log(
          `[repair] flushed ${res.flushed} rows (dates ${batch[0]}..${batch[batch.length - 1]}) | master total ${res.total_after} | ` +
            `${Math.min(i + opts.batchDates, plan.dates.length)}/${plan.dates.length} dates | ${errors} err | ${totalCalls} calls | ` +
            `basis_held ${guard.held.size} | rss=${Math.round(process.memoryUsage().rss / 1048576)}MB | ${Math.round((now() - t0) / 1000)}s`
        );
      }
      for (const d of batch) attemptedDates.add(d);
      if (i === 0) perTickerAttempted = true;
    }
  } finally {
    guard.restore();
  }

  // ---- verify against the stores themselves (file = authoritative; the hive
  // dual-write is best-effort and never raises, so it is checked separately) ----
  const stillFile = _keySet(readKeys({ from: opts.from, to: opts.to, layout: 'file' }).by_date);
  const leftKeys = {};
  const byDate = {};
  const reasons = { basis_held: {}, no_bar: {}, unresolved: {} };
  let left = 0;
  const reasonOf = (t, d) => {
    const k = `${t}|${d}`;
    if (guard.held.has(k)) return 'basis_held';
    const cls = classifySnapshotTicker(t);
    const attempted = cls === 'equity' ? attemptedDates.has(d)
      : cls === 'crypto' ? perTickerAttempted
        : cls === 'fmp' ? (perTickerAttempted && !opts.skipFmp) : false;
    // no_bar only when the provider was really asked and answered without one.
    return attempted && !erroredTickers.has(t) ? 'no_bar' : 'unresolved';
  };
  for (const d of plan.dates) {
    const l = hold.byDate[d].filter((t) => stillFile.has(`${t}|${d}`));
    byDate[d] = { selected: hold.byDate[d].length, replaced: hold.byDate[d].length - l.length, left: l.length, split_held: splitHeldByDate[d] || 0 };
    if (l.length) { leftKeys[d] = l; left += l.length; }
    for (const t of l) { const r = reasonOf(t, d); (reasons[r][d] = reasons[r][d] || []).push(t); }
  }
  for (const d of allDates) if (!byDate[d]) byDate[d] = { selected: 0, replaced: 0, left: 0, split_held: splitHeldByDate[d] || 0 };
  const replaced = selected - left;
  const count = (m) => Object.values(m).reduce((a, v) => a + v.length, 0);
  let hiveOnlyLeft = 0;
  const hiveOnly = {};
  if (hasHive) {
    const stillHive = _keySet(readKeys({ from: opts.from, to: opts.to, layout: 'hive' }).by_date);
    for (const k of selectedKeys) {
      if (stillHive.has(k) && !stillFile.has(k)) {
        hiveOnlyLeft++;
        const [t, d] = k.split('|');
        (hiveOnly[d] = hiveOnly[d] || []).push(t);
      }
    }
  }

  // ---- exceptions file: merge this run's verdicts ----
  const stamp = new Date(now()).toISOString();
  for (const k of selectedKeys) if (!stillFile.has(k)) delete exceptions.keys[k]; // replaced → no longer an exception
  for (const h of hold.held) exceptions.keys[`${h.ticker}|${h.date}`] = { reason: 'split_held', ex_date: h.ex_date, ratio: h.ratio, recorded_at: stamp };
  for (const [d, ts] of Object.entries(reasons.basis_held)) for (const t of ts) {
    const g = guard.held.get(`${t}|${d}`);
    exceptions.keys[`${t}|${d}`] = { reason: 'basis_held', rule: g.rule, stored_hlc: g.stored, fetched_hlc: g.fetched, recorded_at: stamp };
  }
  for (const [d, ts] of Object.entries(reasons.no_bar)) for (const t of ts) exceptions.keys[`${t}|${d}`] = { reason: 'no_bar', recorded_at: stamp };
  (deps.saveExceptions || saveExceptions)(excFile, exceptions, now());

  const basisHeld = [...guard.held.entries()].filter(([k]) => stillFile.has(k)).map(([k, g]) => {
    const [t, d] = k.split('|');
    return { ticker: t, date: d, rule: g.rule, stored_hlc: g.stored, fetched_hlc: g.fetched };
  });
  const basisByRule = {};
  for (const b of basisHeld) basisByRule[b.rule] = (basisByRule[b.rule] || 0) + 1;
  const fmpLeft = Object.entries(leftKeys).reduce((a, [, ts]) => a + ts.filter((t) => classifySnapshotTicker(t) === 'fmp').length, 0);
  const report = {
    finished_at: stamp,
    window: { from: opts.from, to: opts.to },
    found, selected, replaced, left,
    split_held: hold.held,
    basis_held: basisHeld,
    basis_held_by_rule: basisByRule,
    no_bar: reasons.no_bar,
    unresolved: reasons.unresolved,
    by_date: byDate,
    left_keys: leftKeys,
    index_forex: {
      keys: plan.counts.fmp, tickers: Object.keys(plan.spans.fmp), right_source: 'fmp',
      refetched: !opts.skipFmp, left: fmpLeft,
    },
    crypto: { keys: plan.counts.crypto, tickers: Object.keys(plan.spans.crypto) },
    hive_only_left: hiveOnly,
    exceptions_file: excFile,
    errors, provider_calls: totalCalls, flushes, dropped_out_of_set: guard.dropped(), stopped_on_deadline: stoppedOnDeadline,
  };
  const fileStamp = stamp.replace(/[-:]/g, '').replace(/\..*/, 'Z');
  const reportPath = opts.report || path.join(ROOT, 'logs', `snapshot_repair_${fileStamp}.json`);
  (deps.writeReport || ((file, obj) => {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, JSON.stringify(obj, null, 1));
  }))(reportPath, report);

  for (const d of allDates) console.log(`[repair]   ${d}  selected=${byDate[d].selected}  replaced=${byDate[d].replaced}  left=${byDate[d].left}  split_held=${byDate[d].split_held}`);
  console.log(
    `[repair] DONE — selected=${selected} replaced=${replaced} left=${left} (no_bar=${count(reasons.no_bar)} basis_held=${basisHeld.length} ` +
      `${JSON.stringify(basisByRule)} unresolved=${count(reasons.unresolved)}) | split_held=${hold.held.length} | ${errors} errors | ` +
      `${totalCalls} provider calls | ${flushes} flushes | dropped_out_of_set=${guard.dropped()} | report ${reportPath} | exceptions ${excFile}`
  );
  if (hiveOnlyLeft) console.error(`[repair] HIVE MISMATCH: ${hiveOnlyLeft} key(s) replaced in prices.parquet are still snapshot-sourced in the hive tree (see hive_only_left in the report).`);
  if (stoppedOnDeadline) console.log('[repair] stopped early on the deadline guard — re-run to continue (idempotent).');

  return {
    dryRun: false, found, selected, replaced, left, errors, byDate, hiveOnlyLeft, totalCalls, flushes, stoppedOnDeadline,
    droppedOutOfSet: guard.dropped(), reportPath, splitHeld: hold.held.length, basisHeld: basisHeld.length,
    noBar: count(reasons.no_bar), unresolved: count(reasons.unresolved),
  };
}

// ── CLI entry ─────────────────────────────────────────────────────────────
//
// argv/deps are optional and only ever supplied by tests (mirrors run()'s
// own deps pattern) — the real entry point at the bottom of this file calls
// main() with no arguments, which is exactly today's behaviour: real argv,
// real run(), real process.exit, real dotenv load.
//
// Exit codes: 0 = clean (dry-run finished, or apply covered every selected
// item with zero per-ticker errors); 1 = bad argv or a fatal error (run()
// threw); 2 = apply completed but errors > 0 — some tickers hit the
// per-ticker fallback and still failed (F2: this used to fall through to
// exit 0, indistinguishable from a fully clean run; the "still missing"
// line in run()'s own log output is unchanged, only the exit code moved);
// 3 = apply stopped early on the deadline guard (safe/idempotent re-run).
async function main(argv = process.argv.slice(2), deps = {}) {
  const runFn = deps.run || run;
  const exit = deps.exit || ((code) => process.exit(code));
  if (!deps.skipDotenv) {
    require('dotenv').config({ path: path.join(ROOT, '.env') });
  }
  let opts;
  try {
    opts = parseArgs(argv);
  } catch (e) {
    console.error(`[refill] argv error: ${e.message}`);
    exit(1);
    return;
  }
  try {
    const result = opts.source
      ? await (deps.runSnapshot || runSnapshotRepair)(opts, deps.runDeps)
      : await runFn(opts, deps.runDeps);
    if (result && result.hiveOnlyLeft > 0) {
      console.error(`[refill] hive tree disagrees with prices.parquet on ${result.hiveOnlyLeft} replaced key(s) — see the report.`);
      exit(2);
      return;
    }
    if (result && result.stoppedOnDeadline) {
      // Partial success: some items were fetched but the run stopped before
      // covering everything. Exit non-zero so a scripted runbook can't treat
      // this the same as a clean, complete pass.
      console.error(`[refill] stopped early on the deadline guard — re-run to finish (idempotent).`);
      exit(3);
      return;
    }
    if (result && !result.dryRun && result.errors > 0) {
      console.error(
        `[refill] completed with ${result.errors} per-ticker fallback error(s) — some tickers are ` +
          `still missing (see the summary above). Re-run to retry them.`
      );
      exit(2);
      return;
    }
    exit(0);
  } catch (e) {
    console.error(`[refill] FATAL: ${e.message}`);
    exit(1);
  }
}

module.exports = {
  isEquityTicker,
  parseArgs,
  deadlineTs,
  selectMissing,
  classifySnapshotTicker,
  planSnapshotRepair,
  applySplitHold,
  basisHoldReason,
  BASIS_RULES,
  inPriceWriteWindow,
  repairStopAt,
  exceptionsPath,
  loadExceptions,
  saveExceptions,
  readSnapshotKeys,
  wrapKeySetUpsert,
  runSnapshotRepair,
  SNAPSHOT_SOURCE,
  panelToByDate,
  readTradingPanel,
  run,
  main,
  PRICES_PATH,
  CALENDAR_PATH,
  DEFAULT_WRITE_MARGIN_MS,
};

if (require.main === module) {
  main();
}
