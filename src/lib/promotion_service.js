'use strict';
// Shared promotion gate + transition core. Single source both the dashboard
// /transition route AND the Discord /approve-strategy call, so the engine's
// trade-gate (strategy_registry.status='approved') can only be reached through
// the same class-aware quality gate (W4-F2 / W4-Tier3). Mirrors lifecycle.py
// PROMOTION_THRESHOLDS — keep in sync.
// Operator policy 2026-07-13 (v2, supersedes same-day per-regime v1): the
// gate is FULLY per-regime — a strategy is promotable when ANY regime sleeve
// of its latest primary backtest qualifies on ALL THREE per-sleeve gates:
//   sharpe  STRICTLY EXCEEDS min_sharpe (> 0 — "positive Sharpe"),
//   max_dd_pct of the SLEEVE ≤ max_drawdown_pct (same class values as before,
//     now judged per regime, not total-window),
//   trade_count of the SLEEVE ≥ min_trades (100).
// It then goes live in exactly its qualifying regimes.
// Amendment 2 (operator ruling 2026-10-04, spec 2026-09-25-activation-bench-
// relative §9): a fourth, BENCH leg — the sleeve must also clear the
// activation ENTRY threshold, sharpe[r] >= bench[r] + excess (bench =
// pipeline_config.strategy_activation_bench_sharpe, excess =
// strategy_activation_excess_sharpe; no hysteresis band, that is
// deactivate-only). The v2 gate was deliberately permissive and left the
// bench comparator to activation alone; the two disagreeing produced a weekly
// promote -> activate-nowhere -> auto-demote loop (S_sparse_cca_mean_revert:
// 08-22 / 09-28 / 10-03), so promotion now implies >= 1 activatable regime.
// Fail-safe: a missing/malformed bench entry or a config read error falls
// back to 0.5 per regime (never 0) with one WARN. Benchmark sleeves are exempt;
// `force` bypasses everything; kill switch OPENCLAW_PROMOTION_BENCH_GATE=0
// restores v2 exactly (read at call time). Post-promotion, live execution is
// still gated by bench-relative activation (activation_assigner).
// 2026-07-27 Calmar escape hatch on the DD leg (mirrors lifecycle.py): max DD
// is a running-max extreme that deepens mechanically with backtest duration /
// breadth, so the flat ceiling systematically killed long-history sleeves
// (momentum_12_1 LOW_VOL: Sharpe 2.62 on 4,759 trades, DD 26%). A sleeve
// whose Calmar >= min_calmar passes the DD leg up to dd_hard_cap_pct (the
// catastrophic ceiling that keeps martingale-shaped curves out regardless).
const PROMOTION_THRESHOLDS = {
  equity: { min_sharpe: 0, max_drawdown_pct: 20, min_trades: 100, min_calmar: 0.5, dd_hard_cap_pct: 50 },
  etp:    { min_sharpe: 0, max_drawdown_pct: 20, min_trades: 100, min_calmar: 0.5, dd_hard_cap_pct: 50 },
  // option/crypto keep their looser DD ceilings (synthetic options engine /
  // BTC 60-80% DD asset — see lifecycle.py history). Sharpe floor is now the
  // shared ">0"; the option engine's uncertainty is carried by bench-relative
  // activation, not this gate.
  option: { min_sharpe: 0, max_drawdown_pct: 30, min_trades: 100, min_calmar: 0.5, dd_hard_cap_pct: 60 },
  crypto: { min_sharpe: 0, max_drawdown_pct: 70, min_trades: 100, min_calmar: 0.5, dd_hard_cap_pct: 85 },
};
// ── Amendment 2: bench leg ──────────────────────────────────────────────────
const BENCH_KEY = 'strategy_activation_bench_sharpe';
// Crypto-class strategies are judged against the BTC sleeve vector, never the equity key.
const BENCH_KEY_CRYPTO = 'strategy_activation_bench_sharpe_crypto';
const EXCESS_KEY = 'strategy_activation_excess_sharpe';
// 2026-12-01: crypto-class strategies have their own excess slider; an unset
// crypto row inherits the equity one (mirrors activation_assigner.get_activation_excess).
const EXCESS_KEY_CRYPTO = 'strategy_activation_excess_sharpe_crypto';
const BENCH_FALLBACK = 0.5;   // activation_assigner DEFAULT_MIN_SHARPE (tier 3)
function benchGateEnabled() { return process.env.OPENCLAW_PROMOTION_BENCH_GATE !== '0'; }
// Benchmark-sleeve exemption: registry parameters.benchmark_sleeve = 'true'
// (same source as channels/api/server.js, reachable through dbQuery; the
// manifest is not). A failed lookup does NOT exempt — fail closed.
async function _isBenchmarkSleeve(dbQuery, sid) {
  try {
    const r = await dbQuery(
      `SELECT 1 FROM strategy_registry WHERE id = $1 AND (parameters ->> 'benchmark_sleeve') = 'true'`, [sid]);
    return !!(r && r.rows && r.rows.length > 0);
  } catch (_) { return false; }
}
// ── Monte Carlo Stage 1 gate ────────────────────────────────────────────────
// Promotion requires the CURRENT strategy-level MC verdict != 'fail'. The
// strategy-level rule mirrors montecarlo/verdict.py judge_strategy: any 'pass'
// row => pass, else any 'fail' row => fail (insufficient / unverifiable /
// unsupported / no rows promote as before). OPENCLAW_MC_GATE=0 = report-only
// (check skipped). A query error fails OPEN (logged) so an un-migrated box
// never stops promotions. Benchmark sleeves are exempt (looked up only when
// the verdict is fail).
// Strategy-level verdict over per-regime row verdicts; exact mirror of
// montecarlo/verdict.py judge_strategy (pass > fail > unsupported >
// unverifiable > insufficient; no rows => insufficient).
function mcJudgeStrategy(vals) {
  if (vals.includes('pass')) return 'pass';
  if (vals.includes('fail')) return 'fail';
  for (const v of ['unsupported', 'unverifiable', 'insufficient']) if (vals.includes(v)) return v;
  return 'insufficient';
}
function mcGateEnabled() { return process.env.OPENCLAW_MC_GATE !== '0'; }
// One read of the current ENFORCED rows (config.enforced=true: written by a
// run that really applied the gate; other rows are display-only)
// -> { strategyFail, failCells:Set }. Gate off,
// query error (fail OPEN) or a benchmark sleeve => nothing blocks. failCells =
// current `fail` regime CELLS (never 'ALL'); they are excluded from the
// qualifying set on promotion (activation would force them OFF anyway).
async function _mcVerdictState(dbQuery, sid) {
  const none = { strategyFail: false, failCells: new Set() };
  if (!mcGateEnabled()) return none;
  let rows;
  try {
    const r = await dbQuery(
      `SELECT regime, verdict FROM strategy_mc_verdicts_current
        WHERE strategy_id = $1 AND (config ->> 'enforced') = 'true'`, [sid]);
    rows = (r && r.rows) || [];
  } catch (e) {
    console.warn(`[promotion] MC verdict lookup failed for ${sid} (${e.message}); promotion proceeds`);
    return none;
  }
  const vals = rows.map(x => x.verdict);
  const failCells = new Set(rows.filter(x => x.verdict === 'fail' && x.regime !== 'ALL').map(x => x.regime));
  const strategyFail = !vals.includes('pass') && vals.includes('fail');
  if (!strategyFail && failCells.size === 0) return none;
  if (await _isBenchmarkSleeve(dbQuery, sid)) return none;
  return { strategyFail, failCells };
}
async function _mcVerdictFails(dbQuery, sid) {
  return (await _mcVerdictState(dbQuery, sid)).strategyFail;
}
// One config query for both keys. Returns { bench: {regime: number}, excess }
// with EVERY canonical regime present. One console.warn per call lists every
// regime that fell back to BENCH_FALLBACK.
function _excessOf(row) {
  // Mirrors activation_assigner.get_activation_excess: float(value); not
  // numeric / non-finite / NULL => null (caller picks the fallback).
  if (!row || row.value == null) return null;
  const sv = typeof row.value === 'string' ? row.value.trim() : row.value;
  const e = (sv === '' || typeof sv === 'boolean') ? NaN : Number(sv);
  return Number.isFinite(e) ? e : null;
}
async function _loadBenchVector(dbQuery, instrumentClass) {
  const isCrypto = instrumentClass === 'crypto';
  const benchKey = isCrypto ? BENCH_KEY_CRYPTO : BENCH_KEY;
  const bench = {};
  let excess = 0;
  let raw = null, why = null;
  try {
    const r = await dbQuery(`SELECT key, value FROM pipeline_config WHERE key = ANY($1)`,
                            [[benchKey, EXCESS_KEY, EXCESS_KEY_CRYPTO]]);
    const rows = (r && r.rows) || [];
    const bRow = rows.find(x => x.key === benchKey);
    const eRow = rows.find(x => x.key === EXCESS_KEY);
    const cRow = rows.find(x => x.key === EXCESS_KEY_CRYPTO);
    // Per class (2026-12-01): crypto row > equity row > 0. No snapping, no bounds.
    const eq = _excessOf(eRow);
    const cr = isCrypto ? _excessOf(cRow) : null;
    excess = cr != null ? cr : (eq != null ? eq : 0);
    if (!bRow || bRow.value == null) why = `${benchKey} not set`;
    else {
      try { raw = typeof bRow.value === 'string' ? JSON.parse(bRow.value) : bRow.value; }
      catch (_) { why = `${benchKey} is not valid JSON`; }
      if (!why && (raw == null || typeof raw !== 'object' || Array.isArray(raw))) { why = `${benchKey} is not an object`; raw = null; }
    }
  } catch (e) { why = `config read failed (${e && e.message})`; }
  const fell = [];
  for (const regime of CANONICAL_REGIMES) {
    const v = raw ? raw[regime] : undefined;
    const n = (typeof v === 'number' || (typeof v === 'string' && v.trim() !== '')) ? Number(v) : NaN;
    if (Number.isFinite(n)) bench[regime] = n;
    else { bench[regime] = BENCH_FALLBACK; fell.push(regime); }
  }
  if (fell.length > 0) {
    console.warn(`[promotion_service] WARN: bench vector degraded (${why || 'regime missing/non-finite'}); `
      + `using ${BENCH_FALLBACK} for ${fell.join(',')}`);
  }
  return { bench, excess };
}
// Activation ENTRY threshold for one regime — same rounding as the assigner's _judge.
function _benchThreshold(vec, regime) {
  const b = vec.bench[regime] != null ? vec.bench[regime] : BENCH_FALLBACK;
  return vec.excess === 0 ? b : Math.round((b + vec.excess) * 1e10) / 1e10;
}
// Resolve the bench vector for one gate evaluation, or null when the leg does
// not apply (kill switch, or benchmark sleeve).
async function _benchContext(dbQuery, sid, instrumentClass) {
  if (!benchGateEnabled()) return null;
  if (await _isBenchmarkSleeve(dbQuery, sid)) return null;
  return _loadBenchVector(dbQuery, instrumentClass);
}
const CANONICAL_REGIMES = ['LOW_VOL', 'TRANSITIONING', 'HIGH_VOL', 'CRISIS'];
function getPromotionThreshold(instrumentClass) {
  return PROMOTION_THRESHOLDS[instrumentClass] || PROMOTION_THRESHOLDS.equity;
}
// Exit-hook spec §4: a backtest that flattened on BaseStrategy.should_exit
// must not go live until the live mirror (Phase 2) is enabled.
function exitHookLiveEnabled() { return process.env.OPENCLAW_EXIT_HOOK_LIVE === '1'; }
// Intraday session simulator spec §6: a run with intraday_trades > 0 was
// measured on a path the live chain cannot execute (no entry-bar scheduler, no
// flatten-at-close). Twin of the exit-hook guard; do not set before live support lands.
function intradayExitLiveEnabled() { return process.env.OPENCLAW_INTRADAY_EXIT_LIVE === '1'; }
// Judge ONE regime sleeve row against the class thresholds. Returns the list
// of failed gate kinds ('no_backtest' | 'sharpe' | 'max_dd' | 'trades' | 'bench'); an
// empty list means the sleeve qualifies. Missing row / NULL metric fails
// closed as no_backtest — never a silent pass.
//
// `ctx` ({instrumentClass, sid, regime}) is call-site metadata, plus the
// optional `ctx.benchThreshold` (Amendment 2): when a finite number, the
// sleeve must also satisfy sharpe >= benchThreshold or 'bench' is appended.
// Undefined (kill switch, benchmark sleeve, other callers) = the v2 behaviour.
// (2026-08-29 D1 removed the old R1 leg; Amendment 2 restores a bench leg for
// the promotion gate only, on the activation entry threshold.)
function judgeRegimeSleeve(row, thresholds, ctx = {}) {
  const s  = row && row.sharpe      != null ? parseFloat(row.sharpe)          : NaN;
  const dd = row && row.max_dd_pct  != null ? parseFloat(row.max_dd_pct)      : NaN;
  const n  = row && row.trade_count != null ? parseInt(row.trade_count, 10)   : NaN;
  if (isNaN(s) || isNaN(dd) || isNaN(n)) return ['no_backtest'];
  // Calmar escape hatch (2026-07-27): NULL/missing calmar forfeits only the
  // hatch — the flat ceiling still applies (never a silent pass).
  const cal = row && row.calmar != null ? parseFloat(row.calmar) : NaN;
  const ddOk = dd <= thresholds.max_drawdown_pct
    || (!isNaN(cal)
        && thresholds.min_calmar != null
        && cal >= thresholds.min_calmar
        && dd <= thresholds.dd_hard_cap_pct);
  const fails = [];
  if (!(s > thresholds.min_sharpe)) fails.push('sharpe');          // strict: must EXCEED
  if (!ddOk) fails.push('max_dd');
  if (n < thresholds.min_trades) fails.push('trades');
  if (ctx && typeof ctx.benchThreshold === 'number' && Number.isFinite(ctx.benchThreshold)
      && !(s >= ctx.benchThreshold)) fails.push('bench');
  return fails;
}
async function _latestPrimaryRun(dbQuery, sid) {
  let sharpe = NaN, maxDd = NaN, trades = NaN, runId = null, hasRun = false, exitHook = false, maxHoldDays = null, leanedOnIntraday = false;
  try {
    const ubt = await dbQuery(
      `SELECT run_id, total_sharpe, total_max_dd_pct, total_trades, config_json FROM strategy_backtest_runs
        WHERE strategy_id = $1 AND primary_window = TRUE
        ORDER BY run_at DESC LIMIT 1`, [sid]);
    if (ubt.rows[0]) {
      hasRun = true;
      runId  = ubt.rows[0].run_id != null ? ubt.rows[0].run_id : null;
      sharpe = parseFloat(ubt.rows[0].total_sharpe);
      maxDd  = parseFloat(ubt.rows[0].total_max_dd_pct);
      trades = ubt.rows[0].total_trades != null ? parseInt(ubt.rows[0].total_trades, 10) : NaN;
      let cfg = ubt.rows[0].config_json;
      // A config_json we cannot parse tells us NOTHING about whether the run
      // leaned on the exit hook. Every other unknown in this gate fails closed
      // (no_backtest, missing sleeves); this one must too, or a corrupt row is
      // the single path that promotes a hook run onto a book that cannot honor
      // it. force:true still bypasses, like every other gate.
      let cfgBroken = false;
      if (typeof cfg === 'string') {
        try { cfg = JSON.parse(cfg); } catch (_) { cfg = null; cfgBroken = true; }
      }
      exitHook = cfgBroken || !!(cfg && cfg.exit_hook === true);
      // Same fail-closed rule for the intraday simulator: an unparseable
      // config_json cannot prove the run did not lean on it.
      const intradayTrades = cfgBroken ? NaN
        : (cfg && cfg.intraday_trades != null ? parseInt(cfg.intraday_trades, 10) : 0);
      leanedOnIntraday = cfgBroken || intradayTrades > 0;
      // I5: the hold cap the RUN was measured at. NULL when unrecorded (or
      // when config_json would not parse) — the guard below then has nothing
      // to compare and stays out of the way.
      const mh = cfg && cfg.max_hold_days != null ? parseInt(cfg.max_hold_days, 10) : NaN;
      maxHoldDays = Number.isFinite(mh) ? mh : null;
    }
  } catch (_) {}
  return { hasRun, runId, sharpe, maxDd, trades, exitHook, maxHoldDays, leanedOnIntraday };
}
// The hold cap the LIVE exit-hook time stop will actually apply — JS twin of
// execution/regime_param_resolver.configured_max_hold_days: MAX of the
// non-null per-regime strategy_regime_params.max_hold_days, but only when the
// coupling gate OPENCLAW_BACKTEST_COUPLED_RECS=1; otherwise (and on any
// lookup failure, and when nothing is set) the resolver's default of 21.
const LIVE_HOLD_CAP_DEFAULT = 21;
async function _liveHoldCap(dbQuery, sid) {
  if (process.env.OPENCLAW_BACKTEST_COUPLED_RECS !== '1') return LIVE_HOLD_CAP_DEFAULT;
  try {
    const r = await dbQuery(
      `SELECT MAX(max_hold_days) AS m FROM strategy_regime_params WHERE strategy_id = $1`, [sid]);
    const m = r && r.rows && r.rows[0] && r.rows[0].m != null ? parseInt(r.rows[0].m, 10) : NaN;
    return Number.isFinite(m) ? m : LIVE_HOLD_CAP_DEFAULT;
  } catch (_) { return LIVE_HOLD_CAP_DEFAULT; }
}
// I5 (final review 2026-08-28): an exit_hook run measured at a different hold
// cap than the live time stop will apply is not the strategy that was judged.
// X1's qualifying run was pinned `--max-hold-days 30` while the live resolver
// returns 21 (no strategy_regime_params row) — 23 of the replay's live-only
// closes came from exactly that gap. Refuse rather than promote a mismatch;
// the operator aligns one side and re-runs. Only checked for exit_hook runs
// that RECORDED a cap: nothing to compare is not a failure.
async function _holdCapMismatch(dbQuery, sid, run) {
  if (!run.exitHook || run.maxHoldDays == null) return false;
  const live = await _liveHoldCap(dbQuery, sid);
  if (run.maxHoldDays === live) return false;
  console.log(`[exit_hook_gate] ${sid} run max_hold_days=${run.maxHoldDays} != live hold cap ${live}`);
  return true;
}
async function _regimeSleeves(dbQuery, runId) {
  if (runId == null) return null;
  // Amendment 2: judge the CHOSEN universe-shrink tier's sleeves when present,
  // exactly like activation_assigner._load_rows (the assigner would reject the
  // chosen tier even if the full-universe sleeve passes). Empty/failed lookup
  // falls back to strategy_backtest_regimes. Kill switch: original query only.
  if (benchGateEnabled()) {
    try {
      const sh = await dbQuery(
        // 2026-11-24: the _effective view substitutes the run-of-record row
        // for equal-trade-count cells (same source as activation_assigner).
        `SELECT regime_state, sharpe, trade_count, max_dd_pct, calmar
           FROM universe_shrink_metrics_effective
          WHERE run_id = $1 AND chosen AND regime_state <> 'TOTAL'`, [runId]);
      if (sh && sh.rows && sh.rows.length > 0) return new Map(sh.rows.map(r => [r.regime_state, r]));
    } catch (_) { /* fall through to the full-run sleeves */ }
  }
  try {
    const rg = await dbQuery(
      `SELECT regime_state, sharpe, trade_count, max_dd_pct, calmar
         FROM strategy_backtest_regimes WHERE run_id = $1`, [runId]);
    return new Map(rg.rows.map(r => [r.regime_state, r]));
  } catch (_) { return null; }
}
// The set of regimes in which the strategy QUALIFIES for live activation,
// derived from the latest primary backtest's per-regime sleeves. This is the
// single source the fully-automatic research pipeline uses to decide both
// WHETHER to promote (non-empty set) and WHICH regimes to activate.
async function computeQualifyingRegimes({ dbQuery, sid, instrumentClass }) {
  const thresholds = getPromotionThreshold(instrumentClass);
  const run = await _latestPrimaryRun(dbQuery, sid);
  const out = { hasRun: run.hasRun, runId: run.runId, thresholds, qualifying: [], diag: {} };
  if (!run.hasRun) return out;
  const mc = await _mcVerdictState(dbQuery, sid);
  if (mc.strategyFail) { out.mc_verdict_fail = true; return out; }
  if (run.exitHook && !exitHookLiveEnabled()) { out.exit_hook_live_disabled = true; return out; }
  if (run.leanedOnIntraday && !intradayExitLiveEnabled()) { out.intraday_exit_live_disabled = true; return out; }
  if (await _holdCapMismatch(dbQuery, sid, run)) { out.exit_hook_hold_cap_mismatch = true; return out; }
  const byRegime = await _regimeSleeves(dbQuery, run.runId);
  if (!byRegime) return out;                       // no sleeves recorded → nothing qualifies
  const bctx = byRegime.size > 0 ? await _benchContext(dbQuery, sid, instrumentClass) : null;
  for (const regime of CANONICAL_REGIMES) {
    const row = byRegime.get(regime);
    if (!row) continue;                            // strategy never fired in this regime
    const thr = bctx ? _benchThreshold(bctx, regime) : undefined;
    const fails = judgeRegimeSleeve(row, thresholds, { instrumentClass, sid, regime, benchThreshold: thr });
    out.diag[regime] = {
      sharpe: row.sharpe != null ? parseFloat(row.sharpe) : null,
      trade_count: row.trade_count != null ? parseInt(row.trade_count, 10) : null,
      max_dd_pct: row.max_dd_pct != null ? parseFloat(row.max_dd_pct) : null,
      failed: fails,
    };
    if (bctx) { out.diag[regime].bench = bctx.bench[regime]; out.diag[regime].threshold = thr; }
    if (mc.failCells.has(regime)) out.diag[regime].mc_fail = true;
    if (fails.length === 0) out.qualifying.push(regime);
  }
  const preMc = out.qualifying.length;
  out.qualifying = out.qualifying.filter(r => !mc.failCells.has(r));
  if (preMc > 0 && out.qualifying.length === 0) out.mc_verdict_fail_cells = true;
  return out;
}
async function evaluatePromotionGate({ dbQuery, sid, instrumentClass, force, eligibleRegimes }) {
  const thresholds = getPromotionThreshold(instrumentClass);
  if (force) return { pass: true, failedGates: [], sharpe: NaN, maxDd: NaN, thresholds, qualifyingRegimes: [] };
  const run = await _latestPrimaryRun(dbQuery, sid);
  const { sharpe, maxDd } = run;
  // strategy_backtest_runs (canonical) is the SOLE source for this gate
  // (registry mirror retired 2026-07-05, Option B). Missing/NaN canonical
  // metrics MUST fail closed via 'no_backtest' — never a silent pass.
  // force=true still bypasses everything.
  if (!run.hasRun) {
    return { pass: false, failedGates: ['no_backtest'], sharpe, maxDd, thresholds, qualifyingRegimes: [] };
  }
  const mc = await _mcVerdictState(dbQuery, sid);
  if (mc.strategyFail) {
    return { pass: false, failedGates: ['mc_verdict_fail'], sharpe, maxDd, thresholds, qualifyingRegimes: [] };
  }
  if (run.exitHook && !exitHookLiveEnabled()) {
    return { pass: false, failedGates: ['exit_hook_live_disabled'], sharpe, maxDd, thresholds, qualifyingRegimes: [] };
  }
  if (run.leanedOnIntraday && !intradayExitLiveEnabled()) {
    return { pass: false, failedGates: ['intraday_exit_live_disabled'], sharpe, maxDd, thresholds, qualifyingRegimes: [] };
  }
  if (await _holdCapMismatch(dbQuery, sid, run)) {
    return { pass: false, failedGates: ['exit_hook_hold_cap_mismatch'], sharpe, maxDd, thresholds, qualifyingRegimes: [] };
  }
  const byRegime = await _regimeSleeves(dbQuery, run.runId);
  const named = Array.isArray(eligibleRegimes) && eligibleRegimes.length > 0;
  const failedGates = [];
  // Amendment 2 bench leg: resolved once per evaluation, only when sleeves are
  // judged (the legacy total-window fallback below has no per-regime sleeve).
  const bctx = (byRegime && byRegime.size > 0) ? await _benchContext(dbQuery, sid, instrumentClass) : null;
  const ctxFor = (regime) => ({ instrumentClass, sid, regime,
    benchThreshold: bctx ? _benchThreshold(bctx, regime) : undefined });
  if (named) {
    // Caller names the activation set → EVERY named regime must qualify on
    // its own sleeve (all three class gates, plus the bench leg unless the kill
    // switch is set). Fail tags are regime-qualified: 'sharpe:CRISIS',
    // 'max_dd:LOW_VOL', 'trades:HIGH_VOL', 'bench:CRISIS', 'no_backtest:R'.
    const qualifying = [];
    for (const regime of eligibleRegimes) {
      const fails = mc.failCells.has(regime) ? ['mc_verdict_fail_cells']
        : (byRegime ? judgeRegimeSleeve(byRegime.get(regime), thresholds, ctxFor(regime)) : ['no_backtest']);
      if (fails.length === 0) qualifying.push(regime);
      for (const f of fails) failedGates.push(`${f}:${regime}`);
    }
    return { pass: failedGates.length === 0, failedGates, sharpe, maxDd, thresholds, qualifyingRegimes: qualifying };
  }
  if (byRegime && byRegime.size > 0) {
    // Auto (regime-derived) mode: pass when ANY sleeve qualifies; the
    // qualifying set is returned so the caller can activate exactly those.
    const qualifying = [];
    const diagFails = [];
    for (const regime of CANONICAL_REGIMES) {
      const row = byRegime.get(regime);
      if (!row) continue;
      const fails = judgeRegimeSleeve(row, thresholds, ctxFor(regime));
      if (fails.length === 0) qualifying.push(regime);
      else for (const f of fails) diagFails.push(`${f}:${regime}`);
    }
    const kept = qualifying.filter(r => !mc.failCells.has(r));
    if (kept.length > 0) {
      return { pass: true, failedGates: [], sharpe, maxDd, thresholds, qualifyingRegimes: kept };
    }
    if (qualifying.length > 0) {
      return { pass: false, failedGates: ['mc_verdict_fail_cells'], sharpe, maxDd, thresholds, qualifyingRegimes: [] };
    }
    return { pass: false, failedGates: ['no_qualifying_regime', ...diagFails], sharpe, maxDd, thresholds, qualifyingRegimes: [] };
  }
  // Legacy total-window fallback — only reachable when the run has no run_id
  // to join sleeves on, or recorded no per-regime sleeves at all (pre-regime
  // backtest rows). Same three gates on total-window metrics.
  // Amendment 2: with the bench gate ON a run without sleeves can never be
  // activated by the assigner, so it must not promote (and the dry-run
  // computeQualifyingRegimes agrees). Kill switch keeps the legacy path.
  if (benchGateEnabled()) {
    return { pass: false, failedGates: [byRegime ? 'no_qualifying_regime' : 'no_backtest'],
             sharpe, maxDd, thresholds, qualifyingRegimes: [] };
  }
  if (isNaN(sharpe) || isNaN(maxDd) || isNaN(run.trades)) failedGates.push('no_backtest');
  else {
    if (!(sharpe > thresholds.min_sharpe)) failedGates.push('sharpe');
    if (maxDd > thresholds.max_drawdown_pct) failedGates.push('max_dd');
    if (run.trades < thresholds.min_trades) failedGates.push('trades');
  }
  return { pass: failedGates.length === 0, failedGates, sharpe, maxDd, thresholds, qualifyingRegimes: [] };
}
const REGISTRY_STATUS_FOR = { live:'approved', monitoring:'approved', paper:'pending_approval',
  candidate:'pending_approval', staging:'pending_approval', deprecated:'deprecated', archived:'deprecated' };

async function transitionStrategy({ dbQuery, manifestPath, sid, toState, fromState, force, actor, reason, instrumentClass, gateApplies, manifestMutator, eligibleRegimes }) {
  const { syncRegistryStatus } = require('../channels/api/registry_sync');
  const { withManifestLock } = require('./manifest_lock');
  // When the gate passes in auto mode (caller named no activation set), this
  // holds the gate-computed qualifying-regime set: it is written into the
  // manifest metadata below and returned so the route can sync
  // strategy_regime_params to exactly the regimes that earned activation.
  let autoQualifying = null;
  if (gateApplies && !force) {
    // Per-regime promotion gate (policy 2026-07-13 v2 + Amendment 2 bench leg). A caller-named set
    // (dashboard picker) is judged as-is: every named regime must qualify.
    // No named set → auto mode: the gate derives the qualifying set from the
    // latest primary backtest's sleeves itself (the old manifest-metadata
    // derive is retired — the assigner's stale hint is strictly worse than
    // re-judging the same DB rows under the current policy).
    const g = await evaluatePromotionGate({ dbQuery, sid, instrumentClass, force: false, eligibleRegimes });
    if (!g.pass) return { ok: false, fromState, toState, weights_rebuild_triggered: false, failedGates: g.failedGates };
    if ((!Array.isArray(eligibleRegimes) || eligibleRegimes.length === 0) &&
        Array.isArray(g.qualifyingRegimes) && g.qualifyingRegimes.length > 0) {
      autoQualifying = g.qualifyingRegimes;
    }
  }
  const now = new Date().toISOString();
  const event = { from_state: fromState, to_state: toState, timestamp: now, actor,
                  reason: reason || `${fromState}->${toState}`, metadata: force ? { override: true } : {} };
  const targetStatus = REGISTRY_STATUS_FOR[toState];
  // C7-hole guard (W4-T3-C3 controller addendum): refuse an unknown toState
  // rather than silently writing the manifest with NO registry sync. All 7
  // lifecycle states are in REGISTRY_STATUS_FOR today; this only guards a
  // future-added state from slipping past the registry-first invariant.
  if (!(toState in REGISTRY_STATUS_FOR)) {
    return { ok: false, fromState, toState, weights_rebuild_triggered: false, error: `unknown toState '${toState}'` };
  }
  if (targetStatus) {
    try { await syncRegistryStatus({ dbQuery, sid, targetStatus, actor }); }
    catch (e) { return { ok: false, fromState, toState, weights_rebuild_triggered: false, error: `registry sync refused (nothing written): ${e.message}` }; }
  }
  try {
    await withManifestLock(manifestPath, (m) => {
      const r = (m.strategies || {})[sid];
      if (!r) throw new Error(`strategy ${sid} not in manifest`);
      r.state = toState; r.state_since = now; r.history = r.history || []; r.history.push(event);
      // Auto-mode activation set: persist the gate-computed qualifying
      // regimes as the manifest's eligibility hint (mirrors what the
      // dashboard picker's manifestMutator does for a named set), fold the
      // before/after into the audit event, and drop the legacy top-level
      // eligible_regimes copy (doctor's manifest_eligibility_drift check).
      if (autoQualifying) {
        r.metadata = r.metadata || {};
        const prior = Array.isArray(r.metadata.eligible_regimes) ? r.metadata.eligible_regimes.slice() : null;
        r.metadata.eligible_regimes = autoQualifying.slice();
        delete r.eligible_regimes;
        event.metadata = Object.assign({}, event.metadata || {}, {
          eligible_regimes_before: prior,
          eligible_regimes_after:  autoQualifying.slice(),
          eligible_regimes_source: 'gate_auto_qualifying',
        });
      }
      // Optional caller-supplied mutation inside the same lock (e.g. the
      // dashboard route's eligible_regimes cleanup + event.metadata fold).
      // Runs AFTER history.push so it can mutate the just-pushed event's
      // metadata, which the lifecycle_events insert below then persists.
      if (typeof manifestMutator === 'function') manifestMutator(r, event);
      m.updated_at = now; return m;
    }, { actor: `${actor || 'unknown'}` });
  } catch (e) { return { ok: false, fromState, toState, weights_rebuild_triggered: false, error: `manifest write failed (registry already ${targetStatus}; drift badge): ${e.message}` }; }
  try { await dbQuery(`INSERT INTO lifecycle_events (strategy_id, from_state, to_state, actor, reason, metadata) VALUES ($1,$2,$3,$4,$5,$6)`,
    [sid, fromState, toState, actor, event.reason, JSON.stringify(event.metadata)]); }
  catch (e) { console.warn('lifecycle_events insert failed (non-fatal):', e.message); }
  const ACTIVE = new Set(['live','monitoring']);
  const weights_rebuild_triggered = ACTIVE.has(fromState) !== ACTIVE.has(toState);
  return { ok: true, fromState, toState, weights_rebuild_triggered, event,
           qualifyingRegimes: autoQualifying || (Array.isArray(eligibleRegimes) && eligibleRegimes.length ? eligibleRegimes.slice() : null) };
}
module.exports = { getPromotionThreshold, evaluatePromotionGate, computeQualifyingRegimes, judgeRegimeSleeve,
                   transitionStrategy, PROMOTION_THRESHOLDS, REGISTRY_STATUS_FOR, CANONICAL_REGIMES,
                   mcJudgeStrategy,
                   _loadBenchVector /* test-only (2026-12-01 per-class excess) */ };
