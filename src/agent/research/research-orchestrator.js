'use strict';

/**
 * research-orchestrator.js — Queue-driven research loop for FundJohn.
 *
 * State lives in Postgres research_candidates table (not Redis session).
 * Redis is used only for the PAUSE_KEY signal.
 *
 * Public API (from bot.js):
 *   orch.submit({ url, submittedBy, priority })  — add paper to queue
 *   orch.start({ notify, channelNotify })         — process queue continuously
 *   orch.pause()                                  — set pause signal
 *   orch.getStatus()                              — queue stats string
 *   orch.getStatusText()                          — {status, text} for Discord presence
 *   orch.runReaperPass(notify)                    — weekly orphaned-column detector
 */

const fs   = require('fs');
const path = require('path');
const { spawn, execSync, spawnSync } = require('child_process');
const { wrapCapped } = require('../../lib/capped_spawn');
const { spawnWithTimeout } = require('../../lib/spawn_timeout');
const { emitGateDecision, paperIdForCandidate } = require('./gate-decisions');
const { redteamStrategy } = require('../curators/strategy_redteam');
const { getPromotionThreshold } = require('../../lib/promotion_service');

const OPENCLAW_DIR      = process.env.OPENCLAW_DIR || path.join(__dirname, '../../..');
const NODE_CLI          = path.join(OPENCLAW_DIR, 'src/agent/run-subagent-cli.js');
const DEFAULT_WORKSPACE = path.join(OPENCLAW_DIR, 'workspaces/default');

const PAUSE_KEY = 'research:pause_requested';
const BATCH_SIZE = 5;  // candidates per processQueue call

const STOP_AFTER_KEY = 'research:stop_after_promoted';   // Redis key for one-shot mode

const IMPLEMENTATIONS_DIR = path.join(OPENCLAW_DIR, 'src/strategies/implementations');
const MANIFEST_PATH       = path.join(OPENCLAW_DIR, 'src/strategies/manifest.json');

// Task S2 (five-repo-adoptions, 2026-08-24): N-variant strategycoder tournament.
// Safety cap beyond what the brief specifies — this box is 2-core / strictly
// serial, so an operator fat-fingering pipeline_config.tournament_variants
// shouldn't be able to wedge the coding loop for hours. Only ever consulted
// from _resolveTournamentN, which itself only fires for Tier-A rows when the
// flag is >1 — never touches the N==1/absent path.
const MAX_TOURNAMENT_VARIANTS = 8;
// Approval/coding-chain backtest budget (operator 2026-12-02 "align the cap").
// Was a hard 900 s while the staging lane itself budgets 90 min with 100 min
// per job — the one inner number that disagreed with the lane. Measured need:
// S_quadratic_risk_tangency_mvo 1 044 s of simulation on a pre-filtered panel
// (per-bar optimiser cost, not load). 30 min covers that with margin and keeps
// six Tier-A codings inside the Saturday finisher's 4 h TimeoutStartSec; the
// lane's per-job cap stays the outer bound. Intraday candidates — the class
// that used to eat this budget — are now rejected at the lint gate instead.
// Override: OPENCLAW_APPROVAL_BACKTEST_TIMEOUT_MINS (positive integer minutes).
function approvalBacktestTimeoutMs() {
  const raw = parseInt(process.env.OPENCLAW_APPROVAL_BACKTEST_TIMEOUT_MINS || '', 10);
  const mins = Number.isInteger(raw) && raw > 0 ? raw : 30;
  return mins * 60_000;
}

// Maps a per-variant gate-chain failure reasonCode to the exact
// implementation_queue.status string the SINGLE-SHOT path (below) writes for
// that same failure. Used only when a tournament's zero-survivor case is
// "every variant died at a gate before backtest ever ran" — see
// _runTournament — so the queue row is left in a real, single-shot-shaped
// terminal state rather than an invented one.
const QUEUE_STATUS_FOR_REASON = {
  coding_failed:       'failed',
  contract_violation:  'validation_failed',
  import_violation:    'validation_failed',
  redteam_blocked:     'redteam_blocked',
  // Operator 2026-12-02: intraday (session-simulator / sub-daily bars)
  // candidates are rejected at the lint gate, before validate/backtest.
  intraday_not_supported: 'validation_failed',
  prescreen_failed:    'prescreen_failed',
  ic_screen_flat:      'ic_screen_flat',
  backtest_error:      'backtest_failed',
  // needs_signal_check (D3, 2026-09-12): NOT a gate-chain failure — the
  // zero-signal branch in _runGateChain always returns ok:true and never
  // writes implementation_queue.status (spec §4 D3 "never BLOCK"; see the
  // comment at the zero-signal branch). This entry is unreachable today —
  // attempts[].reasonCode is only ever populated on ok:false (see the
  // zero-survivors branch below) — but is listed here so a future change
  // that DOES let this reasonCode reach a failed attempt degrades to a
  // real status instead of silently falling through to 'failed'.
  needs_signal_check:  'needs_signal_check',
};

// Task S2: insert `_tv<k>` before the file extension, e.g.
// S_x.py -> S_x_tv2.py. Pure + exported for scripts/tournament_dryrun.js.
function _variantPath(canonicalPath, k) {
  const ext  = path.extname(canonicalPath);
  const base = canonicalPath.slice(0, canonicalPath.length - ext.length);
  return `${base}_tv${k}${ext}`;
}

/**
 * Resolve a strategy's implementation .py path. Honours `metadata.canonical_file`
 * from the manifest when present so the orchestrator picks up hand-coded files
 * (e.g. `str02_hurst_regime_flip.py`) that don't follow the `${stratId}.py`
 * default naming.
 */
function _resolveImplPath(stratId) {
  let canonical = `${stratId}.py`;
  try {
    const m = JSON.parse(fs.readFileSync(MANIFEST_PATH, 'utf8'));
    const cf = m.strategies?.[stratId]?.metadata?.canonical_file;
    if (cf) canonical = cf;
  } catch (_) { /* manifest read error → fall back to default */ }
  const primary = path.join(IMPLEMENTATIONS_DIR, canonical);
  // Case-toggle fallback for strategycoder casing drift — the prompt template's
  // mixed example ("S_..." key + "s_..." canonical_file) historically produced
  // manifest entries that pointed at the wrong-case filename even though the
  // .py file existed (just with the strategy_id's actual case). Without this
  // fallback the validator emitted `Contract validation failed — File not
  // found` and quarantined the strategy as `validation_failed` despite working
  // code. 9 strategies were stuck this way before 2026-05-29.
  if (!fs.existsSync(primary) && canonical.length > 0) {
    const toggled = canonical[0].toUpperCase() === canonical[0]
      ? canonical[0].toLowerCase() + canonical.slice(1)
      : canonical[0].toUpperCase() + canonical.slice(1);
    const alt = path.join(IMPLEMENTATIONS_DIR, toggled);
    if (fs.existsSync(alt)) return alt;
  }
  return primary;
}

const PYTHON = process.env.PYTHON_BIN || 'python3';

/**
 * Validate an inferred_universe_filter name against the real CANDIDATE_PREDICATES
 * whitelist. Returns the name if valid (and gate is ON), null otherwise.
 * Gate: OPENCLAW_PHASE_D_PREDICATE_AT_MINT=1
 */
function _validateInferredFilter(name) {
  if (name == null) return null;
  if (process.env.OPENCLAW_PHASE_D_PREDICATE_AT_MINT !== '1') return null;  // gate
  const r = spawnSync(PYTHON, ['-c',
    'from src.strategies.universe_default import CANDIDATE_PREDICATES; '
    + 'import sys; sys.exit(0 if sys.argv[1] in CANDIDATE_PREDICATES else 1)',
    name], { encoding: 'utf8', cwd: OPENCLAW_DIR });
  if (r.status !== 0) {
    console.warn(`[research-orch] PaperHunter emitted invalid predicate '${name}', falling back to default`);
    return null;
  }
  return name;
}


/**
 * SP-4: Validate an inferred_instrument_class against VALID_INSTRUMENT_CLASSES.
 * Returns the class if valid AND the gate is ON; otherwise 'equity' (the
 * byte-identical default — gate OFF, null, or unknown all resolve to equity).
 * Gate: OPENCLAW_SP4_INSTRUMENT_CLASS_AT_MINT=1
 */
function _validateInferredClass(name) {
  if (name == null) return 'equity';
  if (process.env.OPENCLAW_SP4_INSTRUMENT_CLASS_AT_MINT !== '1') return 'equity';  // gate
  const r = spawnSync(PYTHON, ['-c',
    'from src.strategies.lifecycle import VALID_INSTRUMENT_CLASSES; '
    + 'import sys; sys.exit(0 if sys.argv[1] in VALID_INSTRUMENT_CLASSES else 1)',
    name], { encoding: 'utf8', cwd: OPENCLAW_DIR });
  if (r.status !== 0) {
    console.warn(`[research-orch] PaperHunter emitted invalid instrument_class '${name}', falling back to equity`);
    return 'equity';
  }
  return name;
}

/**
 * SP-4: True iff `underlying` is in the Phase-0 synthetic-greeks envelope
 * (backtest.vol_index.VALID_OPTION_UNDERLYINGS — index/ETF ATM only). Used to
 * hard-reject out-of-envelope option strategies (single-name / OTM-wing) before
 * coding, since the synthetic engine can't price them with promotion-grade
 * fidelity. Not gated: the orchestrator only calls it when class=='option',
 * which itself requires the gate ON.
 */
function _optionUnderlyingSupported(underlying) {
  if (!underlying) return false;
  const r = spawnSync(PYTHON, ['-c',
    'from src.backtest.vol_index import is_supported_option_underlying; '
    + 'import sys; sys.exit(0 if is_supported_option_underlying(sys.argv[1]) else 1)',
    String(underlying)], { encoding: 'utf8', cwd: OPENCLAW_DIR });
  return r.status === 0;
}

/**
 * D3 fix round 1 (spec §0, 2026-09-12): gates the zero-signal red-team skip
 * branch in `_runGateChain`. Read at call time, not cached — same pattern as
 * `_validateInferredFilter` / `_validateInferredClass` above.
 *
 * UNSET (default): the red-team LLM runs exactly as it did before this task
 * ever landed, even when validate_strategy reports `zero_signals_synthetic`;
 * the validate-pass decision still records `metadata.warnings` +
 * `signal_count` either way (see the emit right before this gate is read).
 * SET ('1'): the landed skip-and-continue behaviour (skip the Opus call,
 * emit a `redteam`/`pass`/`needs_signal_check` row, keep going — never
 * BLOCK).
 *
 * Rationale for defaulting OFF: the red-team reviewer's look-ahead /
 * off-by-one / full-sample-fit / survivorship checks are exactly what a
 * strategy that emits zero signals on the synthetic panel but is actually
 * driven by real (non-synthetic) data needs reviewed — those defects don't
 * announce themselves as "zero signals on LOW_VOL". The skip is only safe
 * to flip on once the synthetic panel can exercise aux-data-driven
 * strategies too (follow-up; spec §4 D3 amendment, Task 10).
 * Gate: OPENCLAW_ZERO_SIGNAL_SKIP_REDTEAM=1
 */
function _zeroSignalSkipEnabled() {
  return process.env.OPENCLAW_ZERO_SIGNAL_SKIP_REDTEAM === '1';
}

/**
 * Task R2 review fix (Minor): shape-validate factor_prescreen.py's parsed
 * stdout before trusting it as a verdict. JSON.parse happily succeeds on
 * `5`, `"ok"`, `null`, `[]`, or `{}` — none of which carry the boolean
 * `pass` field the orchestrator branches on below. Without this check those
 * shapes fell through to the final `else` (clean-pass) branch instead of
 * being treated as the infra failure they actually are. Only an object with
 * a boolean `pass` field counts as a real prescreen verdict; everything
 * else (including `null`, arrays, and primitives) is not.
 */
function _isPrescreenShape(obj) {
  return obj !== null
    && typeof obj === 'object'
    && !Array.isArray(obj)
    && typeof obj.pass === 'boolean';
}

/**
 * Shape-validate research.factor_ic_screen's parsed stdout before trusting
 * it (Task 8, spec D1). Same hole `_isPrescreenShape` closes: JSON.parse
 * succeeds on `5`, `"flat"`, `null`, `[]` and `{}`, none of which carry the
 * `verdict` this gate branches on. Only an object whose `verdict` is one of
 * the four known strings counts; everything else — including the module's
 * own infra-failure line `{"verdict": null, "reason": "ic_screen_infra_fail",
 * "error": "…"}` (landed 10f20c73) — is routed to the infra-fail
 * warn-and-pass path. Does NOT require `coverage`/`one_sided` (Task 7 fix
 * round additions) so older/partial output stays parseable.
 */
const IC_SCREEN_VERDICTS = new Set(['pass', 'weak', 'flat', 'skipped']);

function _isIcScreenShape(obj) {
  return obj !== null
    && typeof obj === 'object'
    && !Array.isArray(obj)
    && typeof obj.verdict === 'string'
    && IC_SCREEN_VERDICTS.has(obj.verdict);
}

// Pure builder for the strategycoder subagent context. Extracted from
// _codeStrategy so the porting hook is unit-testable without spawning a
// subagent. Returns the EXACT ctx object _codeStrategy used to build inline,
// PLUS porting fields (REFERENCE_IMPLEMENTATION / PORTING_GUIDE / SOURCE_URL)
// ONLY when strategySpec.reference_impl is truthy (git_blueprint origin).
// Paper specs (no reference_impl) get the original 5-key ctx, byte-identical.
// The SP-4 option-underlying envelope guard lives here (it throws on an
// unsupported option underlying, exactly as the inline code did → the
// rejection propagates through _codeFromQueue's catch).
function buildCoderContext(strategySpec, variantDirective = null) {
  const validInferred = _validateInferredFilter(strategySpec?.inferred_universe_filter ?? null);
  const validClass    = _validateInferredClass(strategySpec?.inferred_instrument_class ?? null);
  // SP-4 envelope guard: an option strategy must be on a Phase-0-supported
  // index/ETF underlying, else the synthetic greeks engine can't price it
  // with promotion-grade fidelity. Hard-reject here (propagates to
  // _codeFromQueue's catch → status 'coding'→'failed') rather than emit a
  // bogus backtest. Only fires when the gate is ON (validClass=='option').
  if (validClass === 'option'
      && !_optionUnderlyingSupported(strategySpec?.inferred_option_underlying ?? null)) {
    throw new Error(
      `option_envelope_unsupported: underlying `
      + `'${strategySpec?.inferred_option_underlying ?? null}' not in `
      + `VALID_OPTION_UNDERLYINGS (Phase-0 index/ETF-ATM envelope)`);
  }
  const ctx = {
    role:          'implement_strategy',
    STRATEGY_SPEC: JSON.stringify(strategySpec),
    instructions:  'Implement this strategy. Apply fundjohn:strategy-coder and fundjohn:backtest-plumb skills.',
    INFERRED_UNIVERSE_FILTER:  validInferred,  // null or one of the 20 CANDIDATE_PREDICATES (12 legacy + 4 SP-7 tier ladder + 4 stocks_*; the ladder/stocks tiers are not on the PaperHunter mint menu)
    INFERRED_INSTRUMENT_CLASS: validClass,     // equity (default/gate-off) | option | etp | crypto | futures
  };
  // Porting mode (Blueprint Fast Lane): git-imported strategies arrive with
  // the original LEAN/QuantConnect source in `reference_impl`. Hand it to the
  // coder + point at the porting guide so it TRANSLATES the rule into our
  // contract (clean-room) rather than reinventing. Conditionally added (never
  // assigned undefined) so paper specs keep an identical key set.
  if (strategySpec?.reference_impl) {
    ctx.REFERENCE_IMPLEMENTATION = strategySpec.reference_impl;
    ctx.PORTING_GUIDE            = 'docs/strategy-coding/quantconnect-to-basestrategy.md';
    ctx.SOURCE_URL               = strategySpec.reference_url;
  }
  // Task S2 (N-variant tournament): append the interpretation-variant
  // directive verbatim to `instructions` when present. Absent/null (every
  // non-tournament call, and every N==1 call) leaves `instructions`
  // byte-identical to before — this is the ctx half of the pure-superset
  // guard (the other half is _resolveTournamentN gating N>1 to Tier-A rows).
  if (variantDirective) {
    ctx.instructions = `${ctx.instructions} ${variantDirective}`;
  }
  return ctx;
}

// Async python runner — returns {stdout, stderr, code}. Unlike execSync, the
// Node event loop keeps serving HTTP traffic while this runs, so the Cancel
// button / other dashboard actions remain responsive during long backtests.
// If opts.onChild is provided, it's invoked synchronously with the spawned
// ChildProcess so the caller can SIGTERM it later (used by Cancel).
function _spawnPython(args, opts = {}) {
  const { cwd, timeoutMs = 600_000, onChild, env, memoryMax } = opts;
  // 2026-08-30: MemoryMax-capped transient scope when running as root (johnbot
  // approval jobs) — see src/lib/capped_spawn.js. Passes through untouched in
  // the research finisher (claudebot, already inside its own 5G unit cgroup).
  const wrapped = wrapCapped('python3', args, { memoryMax });
  return new Promise((resolve) => {
    const child = spawn(wrapped.cmd, wrapped.args, { cwd, env: env || process.env });
    if (typeof onChild === 'function') { try { onChild(child); } catch (_) {} }
    let stdout = '', stderr = '';
    const killTimer = setTimeout(() => {
      try { child.kill('SIGTERM'); } catch (_) {}
      setTimeout(() => { try { child.kill('SIGKILL'); } catch (_) {} }, 5_000);
    }, timeoutMs);
    child.stdout.on('data', b => { stdout += b.toString(); });
    child.stderr.on('data', b => { stderr += b.toString(); });
    child.on('exit', (code, signal) => {
      clearTimeout(killTimer);
      resolve({ stdout, stderr, code, signal });
    });
    child.on('error', (err) => {
      clearTimeout(killTimer);
      resolve({ stdout, stderr: stderr + '\n' + err.message, code: -1, signal: null });
    });
  });
}

// Task final-fix-wave (2026-08-24, review findings I1+I2): best-effort,
// OUT-OF-BAND per-run tearsheet. Fired once per _codeFromQueue call (single-
// shot AND tournament, see the call site below) AFTER the backtest step has
// already returned a run_id, using its own SEPARATE 180s timeout budget —
// never the backtest spawn's 900s one.
//
// I2 was: unified_backtest.py used to fire scripts/generate_tearsheet.py
// in-process, before printing `wrote run_id=` and returning, which put the
// tearsheet render INSIDE the orchestrator's single 900s `_spawnPython` call
// for the whole `python3 -m backtest.unified_backtest ...` invocation. A
// SIGTERM landing during that in-process tearsheet (e.g. a slow render
// pushing total wall time past 900s) killed the WHOLE backtest child, so the
// orchestrator recorded backtest_failed (code !== 0) even though the run row
// had already been committed durably by unified_backtest.py before the
// tearsheet subprocess ever started. unified_backtest.py's in-process hook
// is now opt-in-only (env OPENCLAW_BT_TEARSHEET=='1', default unset ⇒ off —
// see src/backtest/unified_backtest.py), so this out-of-band call is now the
// ONLY thing that renders a tearsheet for orchestrator-driven runs, and it
// runs strictly AFTER run_backtest() has already returned successfully —
// there is no run to fail anymore by the time this executes.
//
// Never fatal: any spawn failure, non-zero exit, or timeout logs exactly one
// `[tearsheet] skipped: ...` line via `notify` and returns — it must never
// affect the implementation_queue row or any gate/tournament decision, both
// of which are already finalized by the time the call site below runs this.
//
// `spawnFn` defaults to the module's real `_spawnPython` but is an explicit
// parameter (not a closed-over reference) so tests can inject a stub without
// spawning a real python3 process — see tests/agent/test_tearsheet_hook.test.js.
async function _generateTearsheet(runId, notify, spawnFn = _spawnPython) {
  if (!runId) return;
  try {
    const { code, stderr } = await spawnFn(
      ['scripts/generate_tearsheet.py', '--run-id', runId],
      { cwd: OPENCLAW_DIR, timeoutMs: 180_000,
        env: { ...process.env, PYTHONPATH: 'src' } });
    if (code !== 0) {
      notify?.(`  [tearsheet] skipped: exit=${code} ${(stderr || '').slice(-300)}`);
    }
  } catch (e) {
    notify?.(`  [tearsheet] skipped: ${e.message}`);
  }
}

class ResearchOrchestrator {
  constructor() {
    this._redis       = null;
    this._pool        = null;
    this._sessionCost = 0;   // cumulative LLM cost for the current start() session

    // Test seams (Task S2): the gate chain's four expensive steps are each
    // indirected through an instance property that defaults to the real
    // implementation. scripts/tournament_dryrun.js overrides these so it can
    // exercise tournament winner-selection + file lifecycle without spawning
    // python, an LLM, or touching Postgres. Never overridden in production —
    // same methods, same call sites, same behavior as before this task.
    this._validateFn  = this._runValidateStrategy.bind(this);
    this._redteamFn   = redteamStrategy;
    this._prescreenFn = this._runFactorPrescreen.bind(this);
    this._icScreenFn  = this._runIcScreen.bind(this);
    this._backtestFn  = this._runUnifiedBacktest.bind(this);
    // _emitDecisionFn: every emitGateDecision() call reachable from
    // _runGateChain / _runTournament goes through this seam (defaults to the
    // real free function). Lets scripts/tournament_dryrun.js capture and
    // assert on decisions — in particular that every losing variant gets a
    // gateName:'tournament', reasonCode:'tournament_loser' decision — without
    // needing POSTGRES_URI set. emitGateDecision calls OUTSIDE the tournament
    // path (processQueue, runHunterFanout, Phase 3's 'promotion' decision)
    // are unchanged and still call the free function directly.
    this._emitDecisionFn = emitGateDecision;
    // Final-fix-wave (2026-08-24, I1+I2): out-of-band post-backtest
    // tearsheet, see _generateTearsheet's doc above. Same seam pattern as
    // the four above — real implementation by default, never overridden in
    // production. _codeFromQueue's call site is NOT exercised by
    // scripts/tournament_dryrun.js (that script calls _runTournament()
    // directly, never _codeFromQueue — see its own module docstring), so
    // this seam exists for tests/agent/test_tearsheet_hook.test.js rather
    // than for dry-run isolation.
    this._tearsheetFn = _generateTearsheet;
  }

  // ── Public API ──────────────────────────────────────────────────────────────

  /**
   * Submit a paper URL to the research queue.
   * Returns { candidate_id, message }.
   */
  async submit({ url, submittedBy = 'operator', priority = 5 } = {}) {
    if (!url) throw new Error('url is required');
    const { rows } = await this._query(
      `INSERT INTO research_candidates (source_url, submitted_by, priority)
       VALUES ($1, $2, $3) RETURNING candidate_id`,
      [url, submittedBy, priority]
    );
    const candidateId = rows[0].candidate_id;
    console.log(`[research-orch] Submitted ${url} as ${candidateId}`);
    return { candidate_id: candidateId, message: `Queued: ${candidateId}` };
  }

  /**
   * Start continuous queue processing. Runs until queue empty or paused.
   * Fire-and-forget: returns immediately, loop runs in background.
   * stopAfterPromoted: if > 0, auto-pauses after that many strategies reach PAPER.
   */
  async start({ notify, channelNotify, stopAfterPromoted = 0 } = {}) {
    this._sessionCost = 0;

    const redis = await this._getRedis();
    await redis.del(PAUSE_KEY);

    if (stopAfterPromoted > 0) {
      await redis.set(STOP_AFTER_KEY, String(stopAfterPromoted), 'EX', 86_400);
    } else {
      await redis.del(STOP_AFTER_KEY);
    }

    const pending = await this._getPendingCount();
    if (pending === 0) {
      return 'Queue is empty — submit papers with `/research submit <url>` first.';
    }

    notify?.(`🔬 **Research started** — ${pending} paper(s) in queue.${stopAfterPromoted ? ` Will auto-pause after ${stopAfterPromoted} strategy promoted.` : ''}`);
    channelNotify?.(`🔬 **Research queue processing started** — ${pending} paper(s) queued.`);

    // Fire-and-forget loop
    this._runQueueLoop(notify, channelNotify).catch((e) => {
      console.error('[research-orch] Queue loop error:', e.message);
      notify?.(`❌ Research loop error: ${e.message}`);
      channelNotify?.(`❌ Research loop error: ${e.message}`);
    });

    return `Research loop started — processing ${pending} queued paper(s).`;
  }

  /**
   * Discover papers from arXiv and insert into research_candidates queue.
   * Expands the search window (14 → 30 → 60 → 90 days) until 10 new candidates
   * are inserted or all windows are exhausted.
   * Returns total count of new papers added.
   */
  async discover({ days = 14, notify, channelNotify } = {}) {
    const TARGET      = 10;
    const DAY_WINDOWS = [days, 30, 60, 90].filter((d, i, arr) => arr.indexOf(d) === i);
    let totalInserted = 0;

    notify?.('🔭 Running arXiv discovery (target: 10 new candidates)...');

    for (const window of DAY_WINDOWS) {
      if (totalInserted >= TARGET) break;
      try {
        const raw = execSync(
          `python3 src/ingestion/arxiv_discovery.py --days ${window}`,
          { cwd: OPENCLAW_DIR, timeout: 90_000 }
        ).toString();
        const match = raw.match(/Inserted (\d+) of (\d+)/);
        const [inserted, found] = match ? [parseInt(match[1]), parseInt(match[2])] : [0, 0];
        totalInserted += inserted;
        notify?.(`🔭 Window ${window}d: found ${found} scored paper(s), inserted ${inserted} (total: ${totalInserted})`);
        if (totalInserted >= TARGET) break;
        // Only continue to next window if we haven't hit target yet
      } catch (e) {
        notify?.(`⚠️ arXiv discovery failed for ${window}d window: ${e.message.slice(0, 150)}`);
      }
    }

    const msg = totalInserted >= TARGET
      ? `🔭 Discovery complete — ${totalInserted} new candidates added to queue.`
      : `🔭 Discovery done — ${totalInserted} new candidates added (arXiv had fewer than ${TARGET} matching papers in recent history).`;
    notify?.(msg);
    channelNotify?.(msg);
    return totalInserted;
  }

  /**
   * Discover papers (if queue empty) then start, auto-pausing after 1 promotion.
   * This is the "run until one strategy found" one-shot mode.
   */
  async runOne({ notify, channelNotify } = {}) {
    // Populate queue if empty
    let pending = await this._getPendingCount();
    if (pending === 0) {
      notify?.('📭 Queue is empty — discovering papers from arXiv...');
      const added = await this.discover({ days: 14, notify, channelNotify });
      if (added === 0) {
        return '⚠️ No new arXiv papers found and queue is empty. Submit a paper manually with `/research submit <url>`.';
      }
      pending = await this._getPendingCount();
    }

    return this.start({ notify, channelNotify, stopAfterPromoted: 1 });
  }

  /**
   * Set pause signal. Current batch completes, then loop stops.
   */
  async pause() {
    const redis = await this._getRedis();
    await redis.set(PAUSE_KEY, '1', 'EX', 86_400);
    return '⏸ Pause requested — will stop after current batch completes.';
  }

  /**
   * Queue stats as formatted string.
   */
  async getStatus() {
    const { rows } = await this._query(
      `SELECT status, COUNT(*)::int AS n
       FROM research_candidates
       GROUP BY status
       ORDER BY status`
    );
    const counts = Object.fromEntries(rows.map(r => [r.status, r.n]));
    const total  = rows.reduce((s, r) => s + r.n, 0);
    const pending = await this._getPendingCount();
    const redis  = await this._getRedis();
    const paused = await redis.get(PAUSE_KEY);

    const implRows = await this._query(
      `SELECT status, COUNT(*)::int AS n FROM implementation_queue GROUP BY status`
    );
    const implCounts = Object.fromEntries(implRows.rows.map(r => [r.status, r.n]));

    return [
      `**Research Queue Status**${paused ? ' ⏸ (paused)' : ''}`,
      `Queue: ${pending} pending | ${counts.processing || 0} processing | ${counts.done || 0} done | ${Object.entries(counts).filter(([k]) => k.startsWith('blocked')).reduce((s, [, v]) => s + v, 0)} blocked`,
      `Implementation: ${implCounts.pending || 0} pending coding | ${implCounts.done || 0} coded`,
      `Total candidates: ${total}`,
    ].join('\n');
  }

  /**
   * Returns {status, text} for Discord presence indicator.
   */
  async getStatusText() {
    try {
      const redis  = await this._getRedis();
      const paused = await redis.get(PAUSE_KEY);
      const pending = await this._getPendingCount();
      const { rows: implRows } = await this._query(
        `SELECT status, COUNT(*)::int AS n FROM implementation_queue GROUP BY status`
      );
      const coding  = (implRows.find(r => r.status === 'coding')?.n) || 0;
      const doneCnt = (implRows.find(r => r.status === 'done')?.n)   || 0;

      if (coding > 0) {
        return { status: 'busy', text: `Coding ${coding} strategy/ies...` };
      }
      if (pending > 0 && !paused) {
        return { status: 'busy', text: `Processing ${pending} queued paper(s)` };
      }
      if (pending > 0 && paused) {
        return { status: 'idle', text: `Paused — ${pending} paper(s) queued` };
      }
      if (doneCnt > 0) {
        return { status: 'idle', text: `${doneCnt} strategies coded — queue empty` };
      }
      return { status: 'idle', text: 'Ready — /research submit <url>' };
    } catch {
      return { status: 'idle', text: 'Ready — /research submit <url>' };
    }
  }

  /**
   * List top N pending candidates.
   */
  async listQueue(limit = 10) {
    const { rows } = await this._query(
      `SELECT candidate_id, source_url, submitted_by, submitted_at, priority, status
       FROM research_candidates
       WHERE status = 'pending'
       ORDER BY priority DESC, submitted_at ASC
       LIMIT $1`,
      [limit]
    );
    if (rows.length === 0) return 'Queue is empty.';
    const lines = rows.map((r, i) =>
      `${i + 1}. [P${r.priority}] ${r.source_url.slice(0, 60)}... (${r.candidate_id.slice(0, 8)})`
    );
    return `**Pending Research Queue** (${rows.length}):\n${lines.join('\n')}`;
  }

  // ── Queue loop ──────────────────────────────────────────────────────────────

  async _runQueueLoop(notify, channelNotify) {
    while (true) {
      const pending = await this._getPendingCount();
      if (pending === 0) {
        const costSummary = `Session cost: **$${this._sessionCost.toFixed(4)}**`;
        notify?.(`✅ Queue empty — research complete. ${costSummary}`);
        channelNotify?.(`✅ **Research queue exhausted** — all papers processed. ${costSummary}`);
        break;
      }

      const redis  = await this._getRedis();
      const paused = await redis.get(PAUSE_KEY);
      if (paused === '1') {
        const costSummary = `Session cost so far: **$${this._sessionCost.toFixed(4)}**`;
        notify?.(`⏸ Research paused. ${costSummary}`);
        break;
      }

      await this.processQueue({ notify, channelNotify });
    }
  }

  /**
   * Process one batch of up to BATCH_SIZE pending candidates.
   */
  async processQueue({ notify, channelNotify } = {}) {
    const costAtBatchStart = this._sessionCost;
    // Claim a batch atomically
    const { rows: batch } = await this._query(
      `UPDATE research_candidates
       SET status = 'processing'
       WHERE candidate_id IN (
         SELECT candidate_id FROM research_candidates
         WHERE status = 'pending'
           -- Blueprint Fast Lane: git-imported candidates (kind='git') carry a
           -- pre-curated spec + reference_impl and must be coded ONLY by the
           -- gated saturday_brain_finisher path (OPENCLAW_GIT_INGEST). Excluding
           -- them here keeps this ungated daily drainer from (a) bypassing the
           -- soak gate and (b) re-running PaperHunter on them, which would drop
           -- reference_impl and waste a hunt call on a GitHub blob URL.
           AND kind <> 'git'
         ORDER BY priority DESC, submitted_at ASC
         LIMIT $1
         FOR UPDATE SKIP LOCKED
       )
       RETURNING candidate_id, source_url, kind, hunter_result_json`,
      [BATCH_SIZE]
    );

    if (batch.length === 0) return;

    const paperRows    = batch.filter(r => r.kind !== 'internal');
    const internalRows = batch.filter(r => r.kind === 'internal');

    if (internalRows.length > 0) {
      notify?.(`🧩 **${internalRows.length} internal draft(s)** — skipping PaperHunter (MasterMindJohn pre-filled spec).`);
    }
    if (paperRows.length > 0) {
      notify?.(`🔍 **Batch started** — extracting ${paperRows.length} paper(s)...`);
    }

    // Phase 1: Run PaperHunter per paper candidate; pass through internal drafts.
    const paperResults = await Promise.all(
      paperRows.map(row => this._runPaperHunter(row).catch(e => {
        console.error(`[research-orch] PaperHunter failed for ${row.candidate_id}:`, e.message);
        return { rejection_reason_if_any: 'fetch_failed', candidate_id: row.candidate_id, source_url: row.source_url };
      }))
    );
    const internalResults = internalRows.map(row => {
      const spec = row.hunter_result_json && typeof row.hunter_result_json === 'object' ? row.hunter_result_json : {};
      return {
        ...spec,
        candidate_id: row.candidate_id,
        source_url:   row.source_url,
        _bypass:      'kind_internal',
      };
    });
    const hunterResults = [...paperResults, ...internalResults];

    // Store hunter results on each candidate row + emit gate decisions.
    for (const result of hunterResults) {
      if (!result?.candidate_id) continue;
      const isBypass = result._bypass === 'kind_internal';
      if (!isBypass) {
        await this._query(
          `UPDATE research_candidates SET hunter_result_json = $1 WHERE candidate_id = $2`,
          [JSON.stringify(result), result.candidate_id]
        );
      }
      const paperId   = await paperIdForCandidate(result.candidate_id);
      const rejection = result.rejection_reason_if_any;
      await emitGateDecision({
        paperId,
        candidateId:  result.candidate_id,
        strategyId:   result.strategy_id || null,
        gateName:     'paperhunter',
        outcome:      rejection ? 'reject' : 'pass',
        reasonCode:   rejection || (isBypass ? 'kind_internal_bypass' : null),
        reasonDetail: rejection ? (result.rejection_detail || null) : null,
        metadata:     { has_spec: Boolean(result.strategy_id), bypass: isBypass || undefined },
      });
    }

    // Phase 2: Build ResearchJohn context
    const manifestIds    = this._loadManifestIds();
    const signatures     = this._loadStrategySignatures();
    const ledgerSnapshot = await this._loadLedgerSnapshot();

    const rjCtx = {
      role:                 'classify_papers',
      hunters:              hunterResults,
      manifest_strategies:  manifestIds,
      strategy_signatures:  signatures,
      data_ledger_snapshot: ledgerSnapshot,
    };

    notify?.(`🧠 **ResearchJohn classifying** ${hunterResults.length} result(s)...`);

    let classification = { ready: [], buildable: [], blocked: [] };
    try {
      const raw = await this._runSubagent('researchjohn', 'classify', rjCtx);
      classification = this._parseJSON(raw) || classification;
    } catch (e) {
      console.error('[research-orch] ResearchJohn failed:', e.message);
    }

    // Phase 3: Process 3 queues

    // READY → implementation_queue + code immediately
    for (const item of (classification.ready || [])) {
      const hr = hunterResults.find(h => h.candidate_id === item.candidate_id);
      const specWithPred = {
        ...item.strategy_spec,
        inferred_universe_filter:  hr?.inferred_universe_filter ?? null,
        inferred_instrument_class: hr?.inferred_instrument_class ?? null,
      };
      await this._query(
        `INSERT INTO implementation_queue (candidate_id, strategy_spec, status)
         VALUES ($1, $2, 'pending')`,
        [item.candidate_id, JSON.stringify(specWithPred)]
      );
      await this._query(
        `UPDATE research_candidates SET status = 'done' WHERE candidate_id = $1`,
        [item.candidate_id]
      );
      const paperId = await paperIdForCandidate(item.candidate_id);
      await emitGateDecision({
        paperId,
        candidateId: item.candidate_id,
        strategyId:  item.strategy_spec?.strategy_id || null,
        gateName:    'researchjohn',
        outcome:     'pass',
        reasonCode:  'ready',
      });
      await this._codeFromQueue({ ...item, strategy_spec: specWithPred }, notify, channelNotify);
    }

    // BUILDABLE → data_ingestion_queue (one row per missing column)
    for (const item of (classification.buildable || [])) {
      for (const col of (item.missing_columns || [])) {
        await this._query(
          `INSERT INTO data_ingestion_queue (requested_by_candidate_id, column_name)
           VALUES ($1, $2)
           ON CONFLICT DO NOTHING`,
          [item.candidate_id, col]
        );
      }
      await this._query(
        `UPDATE research_candidates SET status = 'blocked_buildable' WHERE candidate_id = $1`,
        [item.candidate_id]
      );
      const paperId = await paperIdForCandidate(item.candidate_id);
      await emitGateDecision({
        paperId,
        candidateId: item.candidate_id,
        strategyId:  item.strategy_spec?.strategy_id || null,
        gateName:    'researchjohn',
        outcome:     'buildable',
        reasonCode:  'missing_columns',
        metadata:    { missing_columns: item.missing_columns || [] },
      });
      const colList = (item.missing_columns || []).join(', ');
      channelNotify?.(`🔧 **BUILDABLE** strategy \`${item.strategy_spec?.strategy_id}\` — needs columns: \`${colList}\`. Awaiting BotJohn approval.`);
    }

    // BLOCKED → update status
    for (const item of (classification.blocked || [])) {
      await this._query(
        `UPDATE research_candidates SET status = 'blocked_rejected' WHERE candidate_id = $1`,
        [item.candidate_id]
      );
      const paperId = await paperIdForCandidate(item.candidate_id);
      await emitGateDecision({
        paperId,
        candidateId:  item.candidate_id,
        strategyId:   item.strategy_spec?.strategy_id || null,
        gateName:     'researchjohn',
        outcome:      'reject',
        reasonCode:   item.block_reason || 'blocked',
        reasonDetail: item.reasoning || null,
      });
    }

    // Mark any remaining 'processing' rows as done (hunters that weren't classified)
    const classifiedIds = new Set([
      ...(classification.ready    || []).map(i => i.candidate_id),
      ...(classification.buildable || []).map(i => i.candidate_id),
      ...(classification.blocked  || []).map(i => i.candidate_id),
    ]);
    for (const row of batch) {
      if (!classifiedIds.has(row.candidate_id)) {
        await this._query(
          `UPDATE research_candidates SET status = 'blocked_unclassified' WHERE candidate_id = $1`,
          [row.candidate_id]
        );
      }
    }

    const batchCost = this._sessionCost - costAtBatchStart;
    const summary = `Batch complete — READY: ${(classification.ready||[]).length}, BUILDABLE: ${(classification.buildable||[]).length}, BLOCKED: ${(classification.blocked||[]).length} | Batch cost: $${batchCost.toFixed(4)}`;
    notify?.(summary);
    channelNotify?.(`📊 **Research batch complete** — ${summary}`);
  }

  // ── Coding sub-phase ────────────────────────────────────────────────────────

  async _codeFromQueue(item, notify, channelNotify, opts = {}) {
    const { candidate_id, strategy_spec } = item;
    const stratId  = strategy_spec?.strategy_id || 'unknown';
    // Resolve the implementation path via manifest.canonical_file when set,
    // mirroring src/agent/approvals/staging_approver.js::readRequirements.
    // Falls back to "${stratId}.py" only when no canonical_file is recorded.
    // `let`, not `const` — re-resolved after strategycoder runs (below).
    let implPath = _resolveImplPath(stratId);
    const onPhase = typeof opts.onPhase === 'function' ? opts.onPhase : () => {};

    await this._query(
      `UPDATE implementation_queue SET status = 'coding' WHERE candidate_id = $1`,
      [candidate_id]
    );

    const costBeforeCoding = this._sessionCost;

    // Task S2: flag-gated N-variant tournament. This is the PURE-SUPERSET
    // GUARD — every one of these three conditions must hold for the
    // tournament to engage; anything else (key absent, key==1, a non-Tier-A
    // row per _resolveTournamentN, or a canonical file that already exists —
    // e.g. a hand-coded strategy or the Sunday stale-row sweep re-checking an
    // already-coded strategy) falls straight into the single-shot `else`
    // branch below, which is byte-identical to the pre-Task-S2 code path.
    const tournamentN    = await this._resolveTournamentN(candidate_id);
    const runTournament  = tournamentN > 1 && !fs.existsSync(implPath);

    let btResult, vPaperId;

    if (runTournament) {
      const outcome = await this._runTournament({
        candidate_id, strategy_spec, stratId, N: tournamentN, notify, channelNotify, opts,
      });
      if (!outcome.ok) return outcome.result;
      btResult = outcome.btResult;
      vPaperId = outcome.vPaperId;
    } else {
      // ── Single-shot path — UNCHANGED from before Task S2 ──────────────────
      // Skip strategycoder when a hand-coded implementation already exists at
      // the canonical path. The fused-approval rewrite was designed for
      // candidates where strategycoder writes the .py from scratch; running
      // it against an existing file risks overwriting working code with a
      // weaker LLM-rewritten version.
      const skipCoding = fs.existsSync(implPath);
      notify?.(`  ⚙️ Coding: ${stratId}${skipCoding ? ' (existing file — skipping strategycoder)' : '...'}`);
      onPhase('strategycoder', 20);
      if (skipCoding) {
        await this._query(
          `UPDATE implementation_queue SET status = 'done', coded_at = NOW() WHERE candidate_id = $1`,
          [candidate_id]
        );
      } else {
        try {
          await this._codeStrategy(strategy_spec);
          await this._query(
            `UPDATE implementation_queue SET status = 'done', coded_at = NOW() WHERE candidate_id = $1`,
            [candidate_id]
          );
          notify?.(`  ✅ ${stratId} implemented — running validation...`);
        } catch (e) {
          await this._query(
            `UPDATE implementation_queue SET status = 'failed' WHERE candidate_id = $1`,
            [candidate_id]
          );
          notify?.(`  ⚠️ ${stratId} coding failed: ${e.message}`);
          return { promoted: false, reasonCode: 'coding_failed', error: e.message };
        }
      }

      // Re-resolve the path after strategycoder ran: the coder writes
      // `${stratId}.py` (exact case) while a finisher-staged manifest may carry
      // a LOWERCASED canonical_file — the pre-coding resolution predates the
      // file's existence, so _resolveImplPath's case-toggle fallback couldn't
      // fire and validation checked a stale, nonexistent lowercase path
      // (2026-07-14: 4 staging builds quarantined as contract_violation this
      // way despite freshly-written working code).
      if (!skipCoding) implPath = _resolveImplPath(stratId);

      const gate = await this._runGateChain({
        candidate_id, stratId, implPath, strategy_spec, notify, channelNotify, opts,
      });
      if (!gate.ok) return gate.result;
      btResult = gate.btResult;
      vPaperId = gate.vPaperId;
    }

    // Out-of-band tearsheet (I1+I2, see _generateTearsheet's doc above).
    // Deliberately placed HERE — the one point after both the single-shot
    // (_runGateChain, above) and tournament (_runTournament) branches have
    // converged on a single non-error btResult: the tournament branch
    // already re-attributed the winner's run_id to the canonical stratId
    // before returning (strategy_backtest_runs/_trades UPDATE inside
    // _runTournament), so this fires exactly once per queue row either way
    // — never per tournament variant — and always against the canonical,
    // already-committed run. Awaited (not fire-and-forget): its own 180s
    // timeout is what fixes I2, not backgrounding it, and by this point the
    // queue row was never set to backtest_failed and the convergence/
    // tournament-winner decision was already emitted, so nothing downstream
    // can be affected by how long this takes or whether it fails.
    await this._tearsheetFn(btResult?.run_id, notify);

    // ── Phase 3: Auto-promote (state-aware) ─────────────────────────────────
    // Under the fused-approval lifecycle (2026-04-27), the canonical promotion
    // is STAGING → CANDIDATE: the fused worker invokes _codeFromQueue inline
    // once data is backfilled, and the backtest result lands the strategy in
    // CANDIDATE for the operator's live-click decision.
    //
    // BUT: _codeFromQueue is also called from saturday_brain Phase 6
    // (un-staged Tier-A candidates), saturday_brain_recovery, the daily
    // research-cycle's _runQueueLoop, and a stale-row sweep in cron-schedule.
    // For those paths the strategy may not be in the manifest at all, or may
    // already be in CANDIDATE. Reading the current state and only transitioning
    // when from→CANDIDATE is valid keeps every caller working.
    onPhase('promoting', 90);
    const reason = `Auto-backtest: Sharpe ${btResult.sharpe?.toFixed(2)}, DD ${(btResult.max_dd * 100)?.toFixed(1)}%, trades ${btResult.trade_count}`;
    const lifecyclePy = [
      `import sys; sys.path.insert(0, 'src')`,
      `from strategies.lifecycle import LifecycleStateMachine, StrategyState, VALID_TRANSITIONS`,
      `lsm = LifecycleStateMachine.from_manifest('src/strategies/manifest.json')`,
      `sid = ${JSON.stringify(stratId)}`,
      `if not lsm.is_registered(sid):`,
      `    # Strategy isn't in the manifest yet (saturday_brain Tier-A path). Register`,
      `    # in CANDIDATE so the dashboard surfaces it with the backtest metrics that`,
      `    # are about to land in strategy_registry.`,
      `    # backtest_universe_cap=tier_liquid (operator directive 2026-08-10):`,
      `    # new candidates are ALWAYS ladder-bounded — the first backtest ran with`,
      `    # --universe-cap tier_liquid, and this stamp makes every later re-backtest`,
      `    # (fleet nightly, re-gates) inherit the same bound.`,
      `    lsm.register(sid, initial_state=StrategyState.CANDIDATE, metadata={'canonical_file': sid + '.py', 'backtest_universe_cap': 'tier_liquid'})`,
      `else:`,
      `    cur = lsm.get_state(sid)`,
      `    if (cur, StrategyState.CANDIDATE) in VALID_TRANSITIONS:`,
      `        lsm.transition(sid, StrategyState.CANDIDATE, actor='auto_backtest', reason=${JSON.stringify(reason)})`,
      `    elif cur == StrategyState.CANDIDATE:`,
      `        # Already in candidate — no transition needed. Touch state_since so the dashboard`,
      `        # surfaces freshness.`,
      `        from datetime import datetime, timezone`,
      `        lsm.get_record(sid).state_since = datetime.now(timezone.utc).isoformat()`,
      `    else:`,
      `        # No legal path to CANDIDATE from current state — leave state alone, just record metrics.`,
      `        print(f'lifecycle skip: cannot transition {sid} from {cur.value} to candidate', flush=True)`,
      `lsm.save_manifest('src/strategies/manifest.json')`,
    ].join('\n');
    const lc = await _spawnPython(['-c', lifecyclePy], { cwd: OPENCLAW_DIR, timeoutMs: 30_000 });
    if (lc.code !== 0) {
      notify?.(`  ⚠️ ${stratId} lifecycle promotion failed (exit=${lc.code}): ${(lc.stderr || lc.stdout).slice(0, 200)}`);
    }

    // Update strategy_registry: status + measured backtest metrics.
    // btResult.max_dd is a fraction (e.g. 0.058 = 5.8%); registry stores it as a percent number.
    // btResult.total_return_pct is already a percent (added by auto_backtest.py), nullable for older builds.
    //
    // 2026-04-27: We persist trade_count unconditionally so the dashboard can
    // distinguish "0 trades — strategy emitted no signals" from "never
    // backtested" (which leaves trade_count NULL). For sharpe/dd/return we
    // still cap garbage values: |sharpe| > 100 is auto_backtest.py's
    // near-zero-std artifact, NaN/inf can leak through too. Anything in the
    // valid envelope — including the legitimate sharpe of a 0-trade run
    // (which is 0 or near-0) — is now persisted instead of dropped.
    const btTrades = Number.isFinite(btResult.trade_count) ? btResult.trade_count : 0;
    const inEnvelope = (x) => x != null && isFinite(x) && Math.abs(x) <= 100;
    const sharpeOK = inEnvelope(btResult.sharpe);
    const ddOK     = inEnvelope(btResult.max_dd);
    const retOK    = inEnvelope(btResult.total_return_pct);
    const btSharpe = sharpeOK ? btResult.sharpe : null;
    const btDdPct  = ddOK     ? Math.round(btResult.max_dd * 100 * 100) / 100 : null;
    const btRetPct = retOK    ? btResult.total_return_pct : null;
    // Per-regime breakdown from auto_backtest. Nullable — strategies whose
    // backtest errored out keep the prior value.
    const btBreakdown = (btResult.regime_breakdown && typeof btResult.regime_breakdown === 'object')
      ? JSON.stringify(btResult.regime_breakdown)
      : null;
    // DEPRECATED: registry backtest_* mirror (read-consumers retired 2026-07-05)
    // Still written here for backward-compat (Option B keeps the write path
    // intact — append-only, no column drop). Canonical strategy_backtest_runs
    // is the sole read source now: src/lib/promotion_service.js,
    // src/research/strategy_forensics.py, src/services/mastermind_chat/snapshot.py,
    // src/channels/api/routes_research.js, src/channels/discord/relay.js.
    // See docs/archive/superpowers/specs/2026-07-05-option-b-mirror-retirement-design.md.
    await this._query(
      `UPDATE strategy_registry
          SET status                    = 'pending_approval',
              backtest_sharpe           = COALESCE($2, backtest_sharpe),
              backtest_max_dd_pct       = COALESCE($3, backtest_max_dd_pct),
              backtest_return_pct       = COALESCE($4, backtest_return_pct),
              backtest_trade_count      = $5,
              backtest_regime_breakdown = COALESCE($6::jsonb, backtest_regime_breakdown)
        WHERE id = $1`,
      [stratId, btSharpe, btDdPct, btRetPct, btTrades, btBreakdown]
    ).catch((e) => console.error(`[research-orch] registry update failed: ${e.message}`));

    await this._query(
      `UPDATE implementation_queue SET status = 'promoted', backtest_result = $1 WHERE candidate_id = $2`,
      [JSON.stringify(btResult), candidate_id]
    );
    await emitGateDecision({
      paperId:     vPaperId,
      candidateId: candidate_id,
      strategyId:  stratId,
      gateName:    'promotion',
      outcome:     'pass',
      reasonCode:  'auto_backtest_promoted',
      metadata: {
        sharpe: btResult.sharpe ?? null,
        max_dd: btResult.max_dd ?? null,
        trade_count: btResult.trade_count ?? null,
      },
    });

    const coderCost = this._sessionCost - costBeforeCoding;
    const summary = `Sharpe ${btResult.sharpe?.toFixed(2)}, DD ${(btResult.max_dd * 100)?.toFixed(1)}%, ${btResult.trade_count} trades`;
    const costLine = `Creation cost: $${coderCost.toFixed(4)} | Session total: $${this._sessionCost.toFixed(4)}`;
    notify?.(`  🚀 ${stratId} → CANDIDATE (awaiting live click) (${summary}) | ${costLine}`);
    channelNotify?.(`🚀 **${stratId}** auto-promoted to candidate (awaiting candidate→live approval) — ${summary}\n💰 ${costLine}`);

    // One-shot mode: auto-pause after N promotions
    try {
      const r = await this._getRedis();
      const remaining = parseInt(await r.get(STOP_AFTER_KEY) || '0');
      if (remaining > 0) {
        const newVal = remaining - 1;
        if (newVal <= 0) {
          await r.del(STOP_AFTER_KEY);
          await r.set(PAUSE_KEY, '1', 'EX', 86_400);
          notify?.('⏸ One-shot complete — research auto-paused. Run `/research start` to continue.');
          channelNotify?.('⏸ **One-shot complete** — 1 strategy promoted. Research auto-paused.');
        } else {
          await r.set(STOP_AFTER_KEY, String(newVal), 'EX', 86_400);
        }
      }
    } catch (_) { /* Redis unavailable — loop will continue normally */ }

    return { promoted: true, backtest_result: btResult, reasonCode: 'auto_backtest_promoted' };
  }

  // ── Task S2: N-variant strategycoder tournament ─────────────────────────────

  /**
   * Resolve N for this candidate: pipeline_config.tournament_variants, but
   * ONLY for Tier-A rows (global constraint — N>1 applies ONLY to Tier-A
   * queue rows). data_tier is written exclusively by the Saturday-brain
   * family's Phase 5 (data_tier_filter.js, called from saturday_brain.js /
   * saturday_brain_finisher.js / saturday_brain_recovery.js) — the daily
   * processQueue() "READY" path and the cron-schedule.js Sunday sweep never
   * stamp it, so this read is a hard OFF switch for every other caller
   * regardless of the flag's value. Any error (missing table, bad value,
   * Postgres down) fails to 1/OFF — never to "tournament", matching the
   * pure-superset requirement.
   */
  async _resolveTournamentN(candidate_id) {
    try {
      const { rows: tierRows } = await this._query(
        `SELECT data_tier FROM research_candidates WHERE candidate_id = $1`,
        [candidate_id]
      );
      if ((tierRows[0] && tierRows[0].data_tier) !== 'A') return 1;

      const { rows } = await this._query(
        `SELECT value FROM pipeline_config WHERE key = 'tournament_variants'`
      );
      const raw = rows[0] ? rows[0].value : null;
      const n = raw != null ? parseInt(raw, 10) : NaN;
      if (!Number.isInteger(n) || n < 1) return 1;
      return Math.min(n, MAX_TOURNAMENT_VARIANTS);
    } catch (e) {
      console.error(`[research-orch] tournament_variants lookup failed (defaulting to 1/OFF): ${e.message}`);
      return 1;
    }
  }

  /** Default `_validateFn` — extracted verbatim from the original inline Phase 1. */
  async _runValidateStrategy(implPath, opts = {}) {
    const { stdout, code } = await _spawnPython(
      ['src/strategies/validate_strategy.py', implPath],
      { cwd: OPENCLAW_DIR, timeoutMs: 60_000, onChild: opts.onChild });
    try {
      return JSON.parse(stdout);
    } catch (_) {
      return { ok: false, errors: [`validate_strategy.py exit=${code}; stdout: ${stdout.slice(0, 300)}`] };
    }
  }

  /** Default `_prescreenFn` — extracted verbatim from the original inline Phase 1.75. */
  async _runFactorPrescreen(implPath, opts = {}) {
    let psResult = null, psInfraFail = false, psInfraReason = null;
    try {
      const { stdout, code } = await _spawnPython(
        ['-m', 'backtest.factor_prescreen', '--strategy-file', implPath],
        { cwd: OPENCLAW_DIR, timeoutMs: 120_000, onChild: opts.onChild,
          env: { ...process.env, PYTHONPATH: 'src' } });
      if (code !== 0) {
        psInfraFail = true;
        psInfraReason = `factor_prescreen.py exit=${code}; stdout: ${stdout.slice(-300)}`;
      } else {
        try {
          const lastLine = stdout.trim().split('\n').pop();
          const parsed = JSON.parse(lastLine);
          if (_isPrescreenShape(parsed)) {
            psResult = parsed;
          } else {
            psInfraFail = true;
            psInfraReason = `factor_prescreen.py stdout parsed but is not a valid prescreen result shape: ${lastLine.slice(0, 300)}`;
          }
        } catch (e) {
          psInfraFail = true;
          psInfraReason = `factor_prescreen.py unparseable stdout: ${stdout.slice(0, 300)}`;
        }
      }
    } catch (e) {
      psInfraFail = true;
      psInfraReason = `factor_prescreen.py threw: ${e.message}`;
    }
    return { psResult, psInfraFail, psInfraReason };
  }

  /**
   * Default `_icScreenFn` — spec D1, Task 8 (research.factor_ic_screen,
   * Task 7). Its own 300 s budget: the screen drives ~100 generate_signals
   * calls over a 504-bar panel, well past the prescreen's 120 s. Any
   * non-zero exit / unparseable line / bad shape — including the module's
   * own `{"verdict": null, "reason": "ic_screen_infra_fail", ...}` line on
   * exit 1 (landed 10f20c73) — is an infra failure that WARNS and passes
   * the candidate through, exactly as the prescreen does.
   *
   * `spawnFn` defaults to the module's real `_spawnPython` but is an
   * explicit parameter (mirrors `_generateTearsheet`'s `spawnFn` — see
   * tests/agent/test_tearsheet_hook.test.js) so
   * tests/agent/test_ic_screen_gate.test.js can exercise this parsing logic
   * directly, without going through `_runGateChain`'s lint pre-flight and
   * without spawning a real python3 process. Never overridden in
   * production — `this._icScreenFn` (bound above) is the only seam
   * `_runGateChain` calls through.
   */
  async _runIcScreen(implPath, opts = {}, spawnFn = _spawnPython) {
    let icResult = null, icInfraFail = false, icInfraReason = null;
    try {
      const { stdout, code } = await spawnFn(
        ['-m', 'research.factor_ic_screen', '--strategy-file', implPath],
        { cwd: OPENCLAW_DIR, timeoutMs: 300_000, onChild: opts.onChild,
          env: { ...process.env, PYTHONPATH: 'src' } });
      if (code !== 0) {
        icInfraFail = true;
        icInfraReason = `factor_ic_screen.py exit=${code}; stdout: ${(stdout || '').slice(-300)}`;
      } else {
        try {
          const lastLine = stdout.trim().split('\n').pop();
          const parsed = JSON.parse(lastLine);
          if (_isIcScreenShape(parsed)) {
            icResult = parsed;
          } else {
            icInfraFail = true;
            icInfraReason = `factor_ic_screen.py stdout parsed but is not a valid screen result shape: ${lastLine.slice(0, 300)}`;
          }
        } catch (e) {
          icInfraFail = true;
          icInfraReason = `factor_ic_screen.py unparseable stdout: ${stdout.slice(0, 300)}`;
        }
      }
    } catch (e) {
      icInfraFail = true;
      icInfraReason = `factor_ic_screen.py threw: ${e.message}`;
    }
    return { icResult, icInfraFail, icInfraReason };
  }

  /** Default `_backtestFn` — extracted verbatim from the original inline Phase 2. */
  async _runUnifiedBacktest(implPath, opts = {}) {
    const onPhase = typeof opts.onPhase === 'function' ? opts.onPhase : () => {};
    let hb = 60;
    const heartbeat = setInterval(() => {
      hb = Math.min(hb + 2, 85);
      try { onPhase('backtest', hb); } catch (_) {}
    }, 5_000);
    try {
      const { stdout, stderr, code } = await _spawnPython(
        ['-m', 'backtest.unified_backtest', '--strategy-file', implPath,
         '--universe-cap', 'tier_liquid'],
        { cwd: OPENCLAW_DIR, timeoutMs: approvalBacktestTimeoutMs(), onChild: opts.onChild,
          // OPENCLAW_BT_TEARSHEET forced '0' regardless of ambient env/`.env`
          // (final fix wave, I2): unified_backtest.py's in-process tearsheet
          // hook is opt-in via this var, and _generateTearsheet (this
          // file's own out-of-band call, fired after this spawn returns —
          // see the call site in _codeFromQueue) is now the ONLY tearsheet
          // path for orchestrator-driven runs. Without this override, an
          // operator exporting OPENCLAW_BT_TEARSHEET=1 for direct CLI use
          // (or a future `.env` entry — resurrect_failed_validation_queue.js
          // loads `.env` via dotenv before calling this same code path)
          // would silently reintroduce I2 (tearsheet render back inside this
          // approval backtest budget) AND double-render every run (in-process + this
          // file's out-of-band call).
          env: { ...process.env, PYTHONPATH: 'src', OPENCLAW_BT_TEARSHEET: '0' } });
      const runIdMatch = stdout.match(/run_id=([0-9a-f-]{36})/);
      if (code !== 0 || !runIdMatch) {
        return { error: `unified_backtest exit=${code}; stdout: ${stdout.slice(-400)}; stderr: ${stderr.slice(-400)}` };
      }
      try {
        const runRes = await this._query(
          `SELECT total_sharpe, total_max_dd_pct, total_return_pct, total_trades,
                  total_hit_rate, avg_holding_days, run_id
           FROM strategy_backtest_runs WHERE run_id = $1`,
          [runIdMatch[1]]
        );
        const regRes = await this._query(
          `SELECT regime_state, sharpe, max_dd_pct, return_pct, trade_count, hit_rate
           FROM strategy_backtest_regimes WHERE run_id = $1`,
          [runIdMatch[1]]
        );
        const r = runRes.rows[0] || {};
        const regime_breakdown = {};
        for (const row of regRes.rows) {
          regime_breakdown[row.regime_state] = {
            sharpe:           row.sharpe,
            max_dd:           row.max_dd_pct != null ? row.max_dd_pct / 100 : null,
            total_return_pct: row.return_pct,
            trade_count:      row.trade_count,
            hit_rate:         row.hit_rate,
          };
        }
        return {
          sharpe:            r.total_sharpe,
          max_dd:            r.total_max_dd_pct != null ? r.total_max_dd_pct / 100 : null,
          total_return_pct:  r.total_return_pct,
          trade_count:       r.total_trades,
          hit_rate:          r.total_hit_rate,
          avg_holding_days:  r.avg_holding_days,
          regime_breakdown,
          run_id:            r.run_id,
          method:            'unified_backtest_discovery',
        };
      } catch (e) {
        return { error: `unified_backtest succeeded but DB read failed: ${e.message}` };
      }
    } finally {
      clearInterval(heartbeat);
    }
  }

  /** Auto-set eligible_regimes — extracted verbatim (was inline, gated on !btResult.error && run_id). */
  async _assignEligibility(stratId, notify) {
    try {
      await _spawnPython(
        ['-m', 'backtest.eligibility_assigner', '--strategy-id', stratId],
        { cwd: OPENCLAW_DIR, timeoutMs: 30_000,
          env: { ...process.env, PYTHONPATH: 'src' } });
    } catch (e) {
      notify?.(`  ⚠️ ${stratId} eligibility_assigner failed (non-fatal): ${e.message?.slice(0, 200)}`);
    }
  }

  /**
   * Post-review correction (registry.py mutation removed — see
   * task-S2-report.md "Fix section"): every variant is coded under the SAME
   * canonical strategy_id (see buildCoderContext / _codeVariant — only the
   * FILE gets a _tv<k> suffix, post-hoc, after the coder writes it), so each
   * of the N strategycoder invocations rewrites the same
   * `_IMPL_MAP[stratId]` entry in registry.py per the strategy-coder
   * prompt's Artifact 2. Whichever variant was coded LAST leaves its
   * ClassName behind, which may not be the winner's if the winner wasn't the
   * last one coded.
   *
   * `registry.py` is imported live by the trading engine and backtest
   * workers in OTHER processes. An in-process read-modify-`writeFileSync` on
   * it (the original version of this method) is neither atomic nor
   * lock-guarded — `writeFileSync` truncates-then-writes, so a concurrent
   * `import strategies.registry` in another process can observe a
   * half-written file and fail EVERY strategy load, not just this one.
   * `manifest_lock.js` exists specifically to prevent this class of bug for
   * `manifest.json`; nothing equivalent covers `registry.py`, and it isn't
   * this task's place to invent one.
   *
   * Instead: verify, don't mutate. `load_strategy_class()` in registry.py
   * already fails soft on both a missing entry (`_discover_impl` fallback —
   * import the module, use its one BaseStrategy subclass) AND a present-
   * but-wrong entry (`getattr()` raises, caught, logged, returns None) — and
   * `get_approved_strategies()` just skips a None. So a stale entry is a
   * "logged and skipped" condition today, not a crash — the earlier framing
   * of this as urgent-to-fix-in-process overstated the risk. What's left to
   * do safely is make the outcome VISIBLE: spawn the real Python loader
   * read-only and report whether the winner resolves under its canonical id,
   * logging loudly (and recording in the winner's decision metadata) when it
   * doesn't, so an operator can run the batch reconciler
   * (`scripts/reconcile_strategy_registry.py`) rather than the tournament
   * silently shipping an unloadable "winner".
   */
  async _verifyWinnerLoadable(stratId, notify) {
    const py = [
      `import sys; sys.path.insert(0, 'src')`,
      `from strategies.registry import load_strategy_class`,
      `cls = load_strategy_class(${JSON.stringify(stratId)})`,
      `print('TOURNAMENT_LOAD_OK' if cls is not None else 'TOURNAMENT_LOAD_FAIL')`,
    ].join('\n');
    try {
      const r = await _spawnPython(['-c', py], { cwd: OPENCLAW_DIR, timeoutMs: 30_000 });
      const out = (r.stdout || '').trim();
      if (r.code === 0 && out.includes('TOURNAMENT_LOAD_OK')) {
        return { loadable: true };
      }
      if (r.code === 0 && out.includes('TOURNAMENT_LOAD_FAIL')) {
        const msg = `[tournament] winner ${stratId} NOT loadable under canonical id — ` +
                    `run scripts/reconcile_strategy_registry.py`;
        console.error(msg);
        notify?.(`  ⚠️ ${msg}`);
        return { loadable: false };
      }
      // Inconclusive (unexpected exit/output — e.g. an unrelated import
      // error in registry.py itself). This is NOT a "not loadable" verdict
      // for THIS strategy, so don't claim one; warn and move on.
      notify?.(`  ⚠️ [tournament] winner-loadable check for ${stratId} inconclusive ` +
               `(exit=${r.code}, stdout=${out.slice(0, 200)}, stderr=${(r.stderr || '').slice(0, 200)}) ` +
               `— treating as unverified, not blocking.`);
      return { loadable: null };
    } catch (e) {
      notify?.(`  ⚠️ [tournament] winner-loadable check for ${stratId} threw (non-fatal): ${e.message}`);
      return { loadable: null };
    }
  }

  /**
   * Zero-survivors-only cleanup: remove a manifest.json `state: 'candidate'`
   * entry a variant's coder call left behind for `stratId`, if one exists.
   * See the call site in _runTournament for why this is needed (the coder
   * always writes Artifact 3 — a manifest block — for the canonical
   * strategy_id regardless of whether that variant later fails a gate; with
   * zero survivors we've just deleted every variant .py file, which would
   * otherwise leave that entry pointing at a file that no longer exists).
   * Uses the same lock-guarded manifest_lock.js primitive candidate_reaper.js
   * uses for its own entry removal. Fail-open / best-effort — never throws,
   * never blocks the tournament's terminal-status write.
   */
  async _purgeOrphanedManifestEntry(stratId, notify) {
    try {
      const { withManifestLock } = require('../../lib/manifest_lock');
      let removed = false;
      await withManifestLock(MANIFEST_PATH, (m) => {
        const rec = m.strategies && m.strategies[stratId];
        if (rec && rec.state === 'candidate') {
          delete m.strategies[stratId];
          removed = true;
        }
        return m;
      }, { actor: 'system:tournament' });
      if (removed) {
        notify?.(`  [tournament] removed orphaned manifest.strategies['${stratId}'] entry ` +
                 `(0 surviving variants — a coder call had already written it as a candidate placeholder)`);
      }
    } catch (e) {
      notify?.(`  ⚠️ [tournament] manifest cleanup for ${stratId} failed (non-fatal): ${e.message}`);
    }
  }

  /**
   * Validate → redteam → prescreen → backtest, against one implementation
   * file. Extracted from _codeFromQueue (Task S2) so a tournament variant and
   * the single-shot path share IDENTICAL gate logic — only the file under
   * test, the notify/channelNotify wiring, and two flags differ:
   *   suppressQueueWrite — tournament variants share ONE implementation_queue
   *     row across N attempts; writing an intermediate failure status for
   *     variant k would clobber a later (or earlier, already-better) variant's
   *     standing and could leave a misleading terminal status if variant k
   *     turns out not to matter. The single-shot path (default false) is
   *     unaffected — it always owns the row outright.
   *   runEligibility — the single-shot path runs eligibility_assigner
   *     in-place (default true), exactly where it always has. The tournament
   *     path runs it once, after winner selection + DB re-attribution,
   *     against the canonical strategy_id (see _runTournament) — never per
   *     variant, which would target a soon-to-be-renamed-away file.
   *
   * Returns { ok: true, btResult, vPaperId } on a clean backtest execution —
   * "clean" meaning no execution error, NOT "good enough to win"; that
   * judgement is the single-shot Phase 3 promotion path (unconditional) or
   * the tournament's min-trades floor (_runTournament), exactly as before.
   * On any gate rejection, returns { ok: false, result } where `result` is
   * the EXACT object _codeFromQueue used to `return` directly pre-Task-S2 —
   * callers should propagate it verbatim.
   */
  async _runGateChain({ candidate_id, stratId, implPath, strategy_spec, notify, channelNotify, opts,
                        suppressQueueWrite = false, runEligibility = true }) {
    const onPhase = typeof opts.onPhase === 'function' ? opts.onPhase : () => {};

    // ── Phase 1: Contract validation ─────────────────────────────────────────
    onPhase('validate', 40);

    // QD E4: AST import lint BEFORE the 60s validate_strategy spawn. A file
    // that reaches for subprocess/requests/open() is rejected here, attributed
    // as import_violation rather than the generic contract_violation, and never
    // gets imported by anything.
    // --reject-intraday (operator 2026-12-02): a sub-daily / session-close
    // strategy is rejected HERE — the live chain cannot execute it and its
    // per-bar intraday simulation blows the approval backtest budget.
    const lint = await _spawnPython(['src/strategies/strategy_lint.py', implPath, '--reject-intraday'],
                                    { cwd: OPENCLAW_DIR, timeoutMs: 20_000, onChild: opts.onChild });
    let lintOut = null;
    try { lintOut = JSON.parse(lint.stdout); } catch (_) { lintOut = null; }
    if (lintOut && lintOut.ok === false) {
      const violations = lintOut.violations || [];
      const lintLog = violations
        .map(v => `line ${v.line}: ${v.kind}: ${v.detail}`).join('\n');
      // reasonCode reflects WHAT was found, not just that the lint rejected
      // the file: import/attribute/call/method/network are disallowed-import
      // findings; syntax/io-only output is the pre-existing "broken Python"
      // case (previously only caught downstream by validate_strategy.py) and
      // stays contract_violation so it isn't mislabeled as an import problem.
      const importKinds = new Set(['import', 'attribute', 'call', 'method', 'network']);
      const reasonCode = violations.some(v => v.kind === 'intraday_unsupported')
        ? 'intraday_not_supported'
        : violations.some(v => importKinds.has(v.kind)) ? 'import_violation' : 'contract_violation';
      const lPaperId = await paperIdForCandidate(candidate_id);
      if (!suppressQueueWrite) {
        await this._query(
          `UPDATE implementation_queue SET status = 'validation_failed', error_log = $1 WHERE candidate_id = $2`,
          [lintLog, candidate_id]
        );
      }
      await this._emitDecisionFn({
        paperId:      lPaperId,
        candidateId:  candidate_id,
        strategyId:   stratId,
        gateName:     'validate',
        outcome:      'reject',
        reasonCode,
        reasonDetail: lintLog,
        metadata:     { violations },
      });
      const humanReason = reasonCode === 'import_violation'
        ? 'disallowed imports/calls'
        : reasonCode === 'intraday_not_supported'
          ? 'intraday (sub-daily / session-close) strategy — not accepted as a candidate (operator 2026-12-02)'
          : 'a syntax/read error';
      notify?.(`  ❌ ${stratId} import lint failed: ${lintLog.slice(0, 200)}`);
      channelNotify?.(`❌ **${stratId}** rejected — ${humanReason} (see implementation_queue).`);
      return { ok: false, result: { promoted: false, reasonCode, error: lintLog } };
    }
    // lintOut === null means the lint itself failed to run (infra) — fail OPEN
    // and let validate_strategy.py's own in-process lint be the authority.

    const validResult = await this._validateFn(implPath, opts);

    const vPaperId = await paperIdForCandidate(candidate_id);
    if (!validResult.ok) {
      const errLog = (validResult.errors || []).join('\n');
      if (!suppressQueueWrite) {
        await this._query(
          `UPDATE implementation_queue SET status = 'validation_failed', error_log = $1 WHERE candidate_id = $2`,
          [errLog, candidate_id]
        );
      }
      await this._emitDecisionFn({
        paperId:      vPaperId,
        candidateId:  candidate_id,
        strategyId:   stratId,
        gateName:     'validate',
        outcome:      'reject',
        reasonCode:   'contract_violation',
        reasonDetail: errLog,
        metadata:     { errors: validResult.errors || [] },
      });
      notify?.(`  ❌ ${stratId} validation failed: ${errLog.slice(0, 200)}`);
      channelNotify?.(`❌ **${stratId}** failed contract validation — see implementation_queue for errors.`);
      return { ok: false, result: { promoted: false, reasonCode: 'contract_violation', error: errLog } };
    }
    const vWarnings = Array.isArray(validResult.warnings) ? validResult.warnings : [];
    await this._emitDecisionFn({
      paperId:     vPaperId,
      candidateId: candidate_id,
      strategyId:  stratId,
      gateName:    'validate',
      outcome:     'pass',
      metadata:    { signal_count: validResult.signal_count ?? null, warnings: vWarnings },
    });
    const zeroSignals = vWarnings.includes('zero_signals_synthetic') && _zeroSignalSkipEnabled();
    notify?.(`  ✅ ${stratId} validation passed — running red-team review...`);
    onPhase('redteam', 50);

    // ── Phase 1.5: Mandatory LLM red-team gate (Task S1) ──────────────────────
    let rtResult;
    if (zeroSignals) {
      // Reached only when OPENCLAW_ZERO_SIGNAL_SKIP_REDTEAM=1 (default OFF —
      // see _zeroSignalSkipEnabled() above for why: a zero-synthetic-signal
      // strategy may still be real-data-active, and that's exactly the case
      // the red-team's look-ahead / off-by-one / full-sample-fit /
      // survivorship checks exist to catch).
      //
      // Spec D3 (2026-09-12): validate_strategy emitted zero signals on the
      // synthetic LOW_VOL panel and the strategy is neither calendar_edge, nor
      // gated away from LOW_VOL, nor longer-lookback than the panel. With the
      // flag on, the operator has decided that for the current synthetic
      // panel a strategy in this shape is more often inert than aux-data-
      // driven, so the red-team turn is skipped rather than spent restating
      // what the harness observed. Skip the call, mark the candidate
      // needs_signal_check, and continue — the prescreen and the backtest
      // are the gates that decide. This branch NEVER blocks.
      rtResult = { verdict: 'pass', findings: [], infra_fail: false, skipped_zero_signals: true };
      await this._emitDecisionFn({
        paperId:      vPaperId,
        candidateId:  candidate_id,
        strategyId:   stratId,
        gateName:     'redteam',
        outcome:      'pass',
        reasonCode:   'needs_signal_check',
        reasonDetail: 'validate_strategy reported zero_signals_synthetic — red-team LLM skipped (warn only, never blocks)',
        metadata:     { warnings: vWarnings, signal_count: validResult.signal_count ?? null },
      });
      notify?.(`  ⚠️ ${stratId} emitted 0 signals on the synthetic panel — needs_signal_check; red-team LLM skipped (not a block).`);
    } else {
      try {
        rtResult = await this._redteamFn({
          implPath,
          paperContext: strategy_spec?.hypothesis_one_liner || strategy_spec?.signal_logic || null,
        });
      } catch (e) {
        console.error(`[redteam] unexpected exception auditing ${stratId}: ${e.message}`);
        rtResult = { verdict: 'pass', findings: [], infra_fail: true };
      }
    }

    if (rtResult.infra_fail) {
      await this._emitDecisionFn({
        paperId:     vPaperId,
        candidateId: candidate_id,
        strategyId:  stratId,
        gateName:    'redteam',
        outcome:     'pass',
        reasonCode:  'redteam_infra_fail',
        metadata:    { findings: rtResult.findings },
      });
      notify?.(`  ⚠️ ${stratId} red-team reviewer infra failure — WARN-and-pass, continuing to backtest.`);
    } else if (rtResult.verdict === 'block') {
      const criticalFindings = rtResult.findings.filter((f) => f.severity === 'critical');
      const reason = criticalFindings[0]?.concern || 'red-team gate blocked (no concern text)';
      if (!suppressQueueWrite) {
        await this._query(
          `UPDATE implementation_queue SET status = 'redteam_blocked', error_log = $1 WHERE candidate_id = $2`,
          [reason, candidate_id]
        );
      }
      await this._emitDecisionFn({
        paperId:      vPaperId,
        candidateId:  candidate_id,
        strategyId:   stratId,
        gateName:     'redteam',
        outcome:      'reject',
        reasonCode:   'redteam_blocked',
        reasonDetail: reason,
        metadata:     { findings: rtResult.findings },
      });
      notify?.(`  ❌ ${stratId} blocked by red-team gate: ${reason.slice(0, 200)}`);
      channelNotify?.(`❌ **${stratId}** blocked by red-team review — ${reason.slice(0, 200)}`);
      return { ok: false, result: { promoted: false, reasonCode: 'redteam_blocked', error: reason } };
    } else if (!rtResult.skipped_zero_signals) {
      // The zero-signal branch above already emitted this gate's decision —
      // emitting again would double-count the redteam gate in
      // paper_gate_decisions (e.g. the per-candidate gate-decision timeline
      // served by GET /api/research/papers/:candidateId, which reads that
      // table ordered by occurred_at). NOT curator_gate_calibration — that
      // view (migration 037) only ever aggregates paperhunter / researchjohn
      // / convergence; it has no 'redteam' gate_name to skew.
      await this._emitDecisionFn({
        paperId:     vPaperId,
        candidateId: candidate_id,
        strategyId:  stratId,
        gateName:    'redteam',
        outcome:     'pass',
        metadata:    { findings: rtResult.findings },
      });
    }

    // The zero-signal skip already posted its own ⚠️ needs_signal_check line
    // above — don't also claim the red-team "passed" here (minor, fix round 1).
    if (!rtResult.skipped_zero_signals) {
      notify?.(`  ✅ ${stratId} red-team review passed — running factor prescreen...`);
    }
    onPhase('prescreen', 55);

    // ── Phase 1.75: Cheap pre-backtest factor screen (Task R2) ────────────────
    const { psResult, psInfraFail, psInfraReason } = await this._prescreenFn(implPath, opts);

    if (psInfraFail) {
      await this._emitDecisionFn({
        paperId:      vPaperId,
        candidateId:  candidate_id,
        strategyId:   stratId,
        gateName:     'prescreen',
        outcome:      'pass',
        reasonCode:   'prescreen_infra_fail',
        reasonDetail: psInfraReason,
      });
      notify?.(`  ⚠️ ${stratId} factor prescreen infra failure — WARN-and-pass, continuing to backtest.`);
    } else if (psResult && psResult.pass === false) {
      if (!suppressQueueWrite) {
        await this._query(
          `UPDATE implementation_queue SET status = 'prescreen_failed', error_log = $1 WHERE candidate_id = $2`,
          [psResult.reason || 'prescreen_failed', candidate_id]
        );
      }
      await this._emitDecisionFn({
        paperId:     vPaperId,
        candidateId: candidate_id,
        strategyId:  stratId,
        gateName:    'prescreen',
        outcome:     'reject',
        reasonCode:  psResult.reason || 'prescreen_failed',
        metadata:    { stats: psResult.stats },
      });
      notify?.(`  ❌ ${stratId} blocked by factor prescreen: ${psResult.reason}`);
      channelNotify?.(`❌ **${stratId}** blocked by factor prescreen — ${psResult.reason}`);
      return { ok: false, result: { promoted: false, reasonCode: 'prescreen_failed', error: psResult.reason } };
    } else {
      await this._emitDecisionFn({
        paperId:     vPaperId,
        candidateId: candidate_id,
        strategyId:  stratId,
        gateName:    'prescreen',
        outcome:     'pass',
        reasonCode:  psResult?.reason || null,
        metadata:    { stats: psResult?.stats || null },
      });
    }

    notify?.(`  ✅ ${stratId} factor prescreen did not block — running IC screen...`);
    onPhase('ic_screen', 57);

    // ── Phase 1.9: rank-IC / quantile / turnover screen (spec D1, Task 8) ────
    // Placed after the prescreen rather than immediately after red-team: the
    // prescreen is the cheaper of the two screens (120 s vs 300 s) and its
    // block conditions are a strict subset of the states that make an IC
    // number meaningless, so screening cheap-first avoids a 300 s IC run on
    // a candidate the prescreen already killed. Still strictly after
    // red-team and strictly before the backtest slot.
    //
    // OPENCLAW_IC_SCREEN unset/not '1' (default) = shadow: compute + record
    // + log only, no candidate's fate changes, the backtest always runs. Set
    // to exactly '1', a 'flat' verdict — and ONLY 'flat' — skips the (up to 30 min)
    // backtest. 'weak' and 'skipped' annotate and continue in BOTH modes;
    // 'skipped' is the thin-cross-section / one-sided-partial-coverage guard
    // that keeps long-only decile strategies (and one-sided
    // minority-coverage strategies) out of 'flat' entirely (Task 7 fix
    // round, rulings R1-R8). A negative ic/icir is not a defect and is never
    // flagged as a warning here.
    const icEnforced = process.env.OPENCLAW_IC_SCREEN === '1';
    const { icResult, icInfraFail, icInfraReason } = await this._icScreenFn(implPath, opts);

    if (icInfraFail) {
      await this._emitDecisionFn({
        paperId:      vPaperId,
        candidateId:  candidate_id,
        strategyId:   stratId,
        gateName:     'ic_screen',
        outcome:      'pass',
        reasonCode:   'ic_screen_infra_fail',
        reasonDetail: icInfraReason,
        metadata:     { enforced: icEnforced },
      });
      notify?.(`  ⚠️ [ic_screen] ${stratId} infra failure (${icInfraReason}) — WARN-and-pass, continuing to backtest.`);
    } else {
      const v = icResult?.verdict || null;
      const n3 = (x) => (x === null || x === undefined ? 'n/a' : Number(x).toFixed(4));
      // Amendment from the Task 7 review (2026-09-24): the log line + gate
      // decision must carry verdict, reason, ic (H=5), icir (H=5,
      // annualized), ls_q5q1, turnover, coverage, one_sided, n_rebalances
      // (when present) — NOT n_qualifying_rebalances, which the original
      // plan text used before `coverage`/`one_sided` existed.
      const line = `verdict=${v ?? 'n/a'} reason=${icResult?.reason ?? 'n/a'} `
                 + `ic5=${n3(icResult?.ic?.['5'])} icir5=${n3(icResult?.icir?.['5'])} `
                 + `ls_q5q1=${n3(icResult?.ls_q5q1)} turnover=${n3(icResult?.turnover)} `
                 + `coverage=${n3(icResult?.coverage)} `
                 + `one_sided=${icResult?.one_sided ?? 'n/a'} `
                 + `n_rebalances=${icResult?.n_rebalances ?? 'n/a'}`;

      if (v === 'flat' && icEnforced) {
        const detail = `ic_screen flat (${icResult.reason || 'no reason'}): ${line}`;
        if (!suppressQueueWrite) {
          await this._query(
            `UPDATE implementation_queue SET status = 'ic_screen_flat', error_log = $1 WHERE candidate_id = $2`,
            [detail, candidate_id]
          );
        }
        await this._emitDecisionFn({
          paperId:      vPaperId,
          candidateId:  candidate_id,
          strategyId:   stratId,
          gateName:     'ic_screen',
          outcome:      'reject',
          reasonCode:   'ic_screen_flat',
          reasonDetail: detail,
          metadata:     { ic_screen: icResult, enforced: true },
        });
        notify?.(`  ❌ [ic_screen] ${stratId} blocked (flat, enforced) — ${detail}`);
        channelNotify?.(`❌ **${stratId}** skipped backtest — IC screen flat (${line})`);
        return { ok: false, result: { promoted: false, reasonCode: 'ic_screen_flat', error: detail } };
      }

      const shadowNote = (v === 'flat' && !icEnforced)
        ? ' (shadow: OPENCLAW_IC_SCREEN unset — would have skipped the backtest)'
        : '';
      await this._emitDecisionFn({
        paperId:      vPaperId,
        candidateId:  candidate_id,
        strategyId:   stratId,
        gateName:     'ic_screen',
        outcome:      'pass',
        reasonCode:   v ? `ic_screen_${v}` : null,
        reasonDetail: icResult?.reason || null,
        metadata:     { ic_screen: icResult || null, enforced: icEnforced },
      });
      notify?.(`  [ic_screen] ${stratId} ${line}${shadowNote}`);
    }

    notify?.(`  ✅ ${stratId} IC screen complete — running backtest (may take 2–5 min)...`);
    onPhase('backtest', 60);

    // ── Phase 2: Unified backtest convergence gate ────────────────────────────
    const btResult = await this._backtestFn(implPath, opts);

    // Auto-set eligible_regimes from the run's per-regime metrics. Best-effort;
    // a failure here doesn't block promotion (the operator can rerun later).
    // Single-shot only (runEligibility default true) — the tournament path
    // runs this once, post-selection, against the canonical strategy_id.
    if (runEligibility && btResult && !btResult.error && btResult.run_id) {
      await this._assignEligibility(stratId, notify);
    }

    // The only candidate→paper block is "code couldn't execute at all" —
    // signalled by auto_backtest.py setting `error` on contract violation,
    // import error, no strategy class, or missing prices. Metric-based
    // gating is gone: weak Sharpe / high DD / zero trades all still promote,
    // and the human judges from the persisted metrics in the dashboard.
    if (btResult.error) {
      if (!suppressQueueWrite) {
        await this._query(
          `UPDATE implementation_queue SET status = 'backtest_failed', backtest_result = $1 WHERE candidate_id = $2`,
          [JSON.stringify(btResult), candidate_id]
        );
      }
      const summary = String(btResult.error).slice(0, 300);
      await this._emitDecisionFn({
        paperId:      vPaperId,
        candidateId:  candidate_id,
        strategyId:   stratId,
        gateName:     'convergence',
        outcome:      'reject',
        reasonCode:   'backtest_error',
        reasonDetail: summary,
        metadata:     { error: summary },
      });
      notify?.(`  ❌ ${stratId} couldn't execute: ${summary}`);
      channelNotify?.(`❌ **${stratId}** couldn't execute — ${summary}.`);
      return { ok: false, result: { promoted: false, reasonCode: 'backtest_error', error: summary, backtest_result: btResult } };
    }
    await this._emitDecisionFn({
      paperId:     vPaperId,
      candidateId: candidate_id,
      strategyId:  stratId,
      gateName:    'convergence',
      outcome:     'pass',
      metadata: {
        sharpe:      btResult.sharpe      ?? null,
        max_dd:      btResult.max_dd      ?? null,
        trade_count: btResult.trade_count ?? null,
      },
    });

    return { ok: true, btResult, vPaperId };
  }

  /**
   * Code ONE tournament variant. Same canonical strategy_id goes to
   * strategycoder every time (see buildCoderContext's variantDirective param)
   * — only the interpretation-variant directive differs — so _codeStrategy's
   * existing _registerStrategy() idempotency (ON CONFLICT (id) DO NOTHING)
   * naturally collapses N coding calls into the same single strategy_registry
   * row single-shot would have produced, with no separate per-variant
   * registration path to maintain.
   *
   * The FILE gets the _tv<k> suffix post-hoc, once strategycoder returns:
   * this keeps the .py's internal `id = '...'` attribute and registry.py's
   * `_IMPL_MAP` entry canonical throughout (registry.py never sees a variant
   * id at all), and it means every variant's coder call sees a clean
   * canonical-path slate (skip-if-exists is checked against the VARIANT path,
   * per the brief — a prior partial/interrupted tournament run resumes
   * without re-coding a variant that already exists).
   *
   * `canonicalPath` is passed in by _runTournament (resolved ONCE, before
   * variant 1 runs) rather than re-resolved here per variant. Every variant
   * writes the strategy-coder skill's Artifact 3 (a manifest.json block) for
   * the SAME canonical strategy_id, and the coder prompt itself documents a
   * historical failure mode where `canonical_file` drifts case relative to
   * the actual filename on disk. _resolveImplPath(stratId) reads that
   * manifest field, so re-resolving mid-loop could hand a LATER variant a
   * different canonicalPath than variant 1 (and than the final winner
   * rename uses) — passing one fixed value down closes that drift class
   * entirely, at zero cost.
   */
  async _codeVariant(strategy_spec, stratId, canonicalPath, k, N, notify, opts) {
    const variantPath = _variantPath(canonicalPath, k);
    if (fs.existsSync(variantPath)) {
      notify?.('existing file — skipping strategycoder');
      return { implPath: variantPath };
    }
    notify?.(`coding ${stratId}...`);
    const directive =
      `Interpretation variant ${k} of ${N}: where the paper is ambiguous (parameter values, ` +
      `indicator construction, entry/exit details), deliberately choose a DIFFERENT defensible ` +
      `interpretation than a colleague would; do not change what the paper is unambiguous about.`;
    try {
      await this._codeStrategy(strategy_spec, directive);
    } catch (e) {
      notify?.(`coding failed: ${e.message}`);
      return { error: e.message, reasonCode: 'coding_failed' };
    }
    if (!fs.existsSync(canonicalPath)) {
      const msg = `strategycoder produced no output file at ${canonicalPath}`;
      notify?.(msg);
      return { error: msg, reasonCode: 'coding_failed' };
    }
    fs.renameSync(canonicalPath, variantPath);
    notify?.('coded — running gate chain...');
    return { implPath: variantPath };
  }

  /**
   * Run the N-variant tournament for one Tier-A queue row. See the module
   * header comment block (top of _codeFromQueue) for the pure-superset guard
   * that decides whether this ever gets called.
   *
   * Global constraint (fingerprint dedup): _isDuplicateCandidate() already
   * runs ONCE per paper, in the CALLERS (saturday_brain_finisher.js /
   * saturday_brain_recovery.js), before _codeFromQueue is ever invoked — so
   * "before the fan-out" is satisfied by the existing call order; nothing
   * here re-runs or needs to re-run it.
   */
  async _runTournament({ candidate_id, strategy_spec, stratId, N, notify, channelNotify, opts }) {
    const canonicalPath   = _resolveImplPath(stratId);
    const instrumentClass = _validateInferredClass(strategy_spec?.inferred_instrument_class ?? null);
    const minTrades       = getPromotionThreshold(instrumentClass).min_trades;
    // Computed once — paperIdForCandidate() depends only on candidate_id, so
    // every tournament-level decision (winner AND every loser, whichever
    // stage each variant died at) can share this single value instead of
    // each variant's own (sometimes-absent, e.g. for a gate-failed variant)
    // vPaperId.
    const tournamentPaperId = await paperIdForCandidate(candidate_id);
    notify?.(`  🏁 ${stratId}: tournament of ${N} variants (instrument_class=${instrumentClass}, min_trades floor=${minTrades})`);

    const attempts = [];  // { k, implPath, ok, btResult, reasonCode, error, vPaperId }
    for (let k = 1; k <= N; k++) {
      const vNotify = (msg) => notify?.(`  [tv${k}/${N}] ${msg}`);
      const coded = await this._codeVariant(strategy_spec, stratId, canonicalPath, k, N, vNotify, opts);
      if (!coded.implPath) {
        attempts.push({ k, ok: false, reasonCode: coded.reasonCode, error: coded.error });
        continue;
      }
      // Tournament losers are NEVER written to the ejected-signatures archive
      // and never tombstoned — candidate_reaper.js only ever ejects a
      // manifest entry that survived 21 days in state==='candidate', and a
      // loser's manifest.json block (each coder call writes one for the
      // shared canonical strategy_id, per the strategy-coder prompt) is
      // superseded the moment Phase 3 registers/transitions the WINNER under
      // that same id, or purged outright by _purgeOrphanedManifestEntry if
      // zero variants survive — recorded instead as tournament_loser gate
      // decisions below and their files deleted.
      const gate = await this._runGateChain({
        candidate_id, stratId, implPath: coded.implPath, strategy_spec,
        notify: vNotify, channelNotify: null, opts,
        suppressQueueWrite: true, runEligibility: false,
      });
      if (!gate.ok) {
        attempts.push({ k, ok: false, implPath: coded.implPath,
                         reasonCode: gate.result.reasonCode, error: gate.result.error });
        continue;
      }
      attempts.push({ k, ok: true, implPath: coded.implPath, btResult: gate.btResult, vPaperId: gate.vPaperId });
    }

    // Winner: highest primary-run Sharpe among variants whose backtest met
    // the existing minimum-trades floor (promotion_service.js's per-class
    // min_trades — the same field the CANDIDATE→LIVE promotion gate reads).
    const survivors = attempts.filter(a => a.ok
      && Number.isFinite(a.btResult?.sharpe)
      && Number.isFinite(a.btResult?.trade_count)
      && a.btResult.trade_count >= minTrades);

    if (survivors.length === 0) {
      for (const a of attempts) {
        if (a.implPath) { try { fs.unlinkSync(a.implPath); } catch (_) {} }
      }
      // Every variant coder call writes the strategy-coder skill's Artifact 3
      // (a manifest.json block, state:'candidate') for the same canonical
      // strategy_id it always uses — see _codeVariant's doc comment. With
      // zero survivors, no lifecycle.py promotion ever runs for this id, so
      // unlike single-shot's failure paths (which never delete the .py file,
      // keeping manifest+file consistent even on a validation_failed), this
      // branch would otherwise leave a manifest entry claiming
      // canonical_file='{stratId}.py' pointing at a file we just deleted.
      // Purge it — the guard at the top of _codeFromQueue (!fs.existsSync at
      // entry) guarantees no PRE-EXISTING real strategy could be at this id,
      // so any 'candidate'-state entry found here is this tournament's own
      // leftover, never a live/staging strategy.
      await this._purgeOrphanedManifestEntry(stratId, notify);
      const backtested = attempts.filter(a => a.ok);
      // MINOR fix (review): every loser — whether it died at a gate or
      // backtested cleanly but missed the floor — gets the SAME
      // reasonCode='tournament_loser', with the actual failure reason moved
      // into metadata. This makes `WHERE reason_code = 'tournament_loser'`
      // return every losing variant uniformly, rather than a mix of
      // 'tournament_loser' and raw gate reasonCodes.
      for (const a of attempts) {
        await this._emitDecisionFn({
          paperId:      tournamentPaperId,
          candidateId:  candidate_id,
          strategyId:   stratId,
          gateName:     'tournament',
          outcome:      'reject',
          reasonCode:   'tournament_loser',
          reasonDetail: a.ok
            ? `trade_count ${a.btResult.trade_count} < min_trades floor ${minTrades}`
            : a.error,
          metadata: {
            variant: a.k,
            sharpe: a.btResult?.sharpe ?? null,
            trade_count: a.btResult?.trade_count ?? null,
            gate_failure_reason: a.ok ? null : (a.reasonCode || null),
          },
        });
      }

      let terminalStatus, reasonCode, errorMsg;
      if (backtested.length === 0) {
        // Every variant died at a gate before backtest ever ran — reuse
        // variant 1's OWN real single-shot-shaped failure (the exact status
        // string the N==1 path would have written for that same gate), per
        // "the queue row fails with the same status the single-shot failure
        // path uses today."
        const first = attempts[0];
        reasonCode = first.reasonCode;
        terminalStatus = QUEUE_STATUS_FOR_REASON[reasonCode] || 'failed';
        errorMsg = first.error || 'tournament: variant 1 failed with no error detail';
      } else {
        // At least one variant backtested with no execution error, but NONE
        // cleared the min-trades floor. There is no single-shot precedent
        // for this case — single-shot never gates on trade count (see the
        // "Metric-based gating is gone" comment above Phase 3) — so this is
        // a NEW terminal reasonCode, documented in task-S2-report.md.
        reasonCode = 'tournament_no_survivors';
        terminalStatus = 'backtest_failed';
        errorMsg = `0/${N} variants cleared the min_trades floor (${minTrades}): ` +
          attempts.map(a => a.ok
            ? `tv${a.k}(sharpe=${a.btResult.sharpe?.toFixed?.(2)},trades=${a.btResult.trade_count})`
            : `tv${a.k}(${a.reasonCode})`).join(', ');
      }
      await this._query(
        `UPDATE implementation_queue SET status = $1, error_log = $2 WHERE candidate_id = $3`,
        [terminalStatus, errorMsg, candidate_id]
      );
      notify?.(`  ❌ tournament: 0/${N} variants survived (${reasonCode})`);
      channelNotify?.(`❌ **${stratId}** tournament — 0/${N} variants survived (${reasonCode}).`);
      return { ok: false, result: { promoted: false, reasonCode, error: errorMsg } };
    }

    // Ties → higher trade count.
    survivors.sort((a, b) => {
      const ds = b.btResult.sharpe - a.btResult.sharpe;
      return Math.abs(ds) > 1e-9 ? ds : (b.btResult.trade_count - a.btResult.trade_count);
    });
    const winner = survivors[0];
    const losers = attempts.filter(a => a !== winner);

    // Winner finalization: rename to the canonical (un-suffixed) path.
    fs.renameSync(winner.implPath, canonicalPath);

    // Re-attribute the winner's backtest run to the canonical strategy_id so
    // the promotion path's read (promotion_service.js:127-129 — "strategy_id
    // = $1 AND primary_window = TRUE ORDER BY run_at DESC LIMIT 1", and
    // eligibility_assigner.compute_eligible, same predicate) finds it.
    // unified_backtest.py keys the row by Path(--strategy-file).stem, which
    // was the suffixed variant filename at run time. Chosen over re-running
    // the backtest: strategy_id is plain TEXT with only non-unique indexes on
    // strategy_backtest_runs AND strategy_backtest_trades (no PK/unique
    // constraint risk — strategy_backtest_regimes has no strategy_id column
    // at all), the backtest is deterministic (PYTHONHASHSEED=0 — content is
    // unchanged by a rename), and a re-run would burn a second ~900s run for
    // numbers we already have.
    if (winner.btResult?.run_id) {
      try {
        const dupe = await this._query(
          `SELECT COUNT(*)::int AS n FROM strategy_backtest_runs
            WHERE strategy_id = $1 AND primary_window = TRUE AND run_id <> $2`,
          [stratId, winner.btResult.run_id]
        );
        if ((dupe.rows[0] && dupe.rows[0].n) > 0) {
          notify?.(`  ⚠️ tournament: ${stratId} already had ${dupe.rows[0].n} primary_window run(s) ` +
                   `before re-attribution — promotion path reads latest by run_at; verify manually.`);
        }
      } catch (_) { /* advisory only, never blocks finalization */ }
      await this._query(`UPDATE strategy_backtest_runs SET strategy_id = $1 WHERE run_id = $2`,
        [stratId, winner.btResult.run_id]);
      await this._query(`UPDATE strategy_backtest_trades SET strategy_id = $1 WHERE run_id = $2`,
        [stratId, winner.btResult.run_id]);
      // Hot cache (migration 166) mirrors the rename. Never throws: a missing table
      // (migration not yet applied) or any failure is repaired by --resync.
      try {
        await this._query(`UPDATE strategy_backtest_trades_primary SET strategy_id = $1 WHERE run_id = $2`,
          [stratId, winner.btResult.run_id]);
      } catch (e) {
        notify?.(`  ⚠️ tournament: hot-table re-attribution failed (${e.message}) — run python3 -m backtest.trades_primary --resync ${stratId}`);
      }
    }

    // Verify (never mutate) that the winner resolves under its canonical id
    // through the REAL Python loader — see _verifyWinnerLoadable's doc for
    // why an in-process registry.py rewrite was removed after review. Result
    // is surfaced loudly on failure and recorded in the winner decision's
    // metadata below; it never blocks promotion either way.
    const loadCheck = await this._verifyWinnerLoadable(stratId, notify);

    // Single eligibility_assigner run for this queue row, now that the run
    // row is attributed to the canonical id.
    if (winner.btResult && !winner.btResult.error && winner.btResult.run_id) {
      await this._assignEligibility(stratId, notify);
    }

    // Losers: delete files. Never archived to strategy_signatures_ejected.json,
    // never tombstoned — recorded only as tournament_loser gate decisions.
    for (const l of losers) {
      if (l.implPath) { try { fs.unlinkSync(l.implPath); } catch (_) {} }
    }

    await this._emitDecisionFn({
      paperId:     tournamentPaperId,
      candidateId: candidate_id,
      strategyId:  stratId,
      gateName:    'tournament',
      outcome:     'pass',
      reasonCode:  'tournament_winner',
      metadata: {
        winner_variant: winner.k,
        winner_loadable: loadCheck.loadable,  // true | false | null (unverified)
        variants: attempts.map(a => ({
          k: a.k, ok: a.ok,
          sharpe: a.btResult?.sharpe ?? null,
          trade_count: a.btResult?.trade_count ?? null,
          reasonCode: a.ok ? null : a.reasonCode,
        })),
      },
    });
    // MINOR fix (review): uniform reasonCode='tournament_loser' for every
    // loser (gate-failed or floor-missed alike) — see the same fix in the
    // zero-survivors branch above.
    for (const l of losers) {
      await this._emitDecisionFn({
        paperId:      tournamentPaperId,
        candidateId:  candidate_id,
        strategyId:   stratId,
        gateName:     'tournament',
        outcome:      'reject',
        reasonCode:   'tournament_loser',
        reasonDetail: l.ok ? null : l.error,
        metadata: {
          variant: l.k,
          sharpe: l.btResult?.sharpe ?? null,
          trade_count: l.btResult?.trade_count ?? null,
          gate_failure_reason: l.ok ? null : (l.reasonCode || null),
        },
      });
    }

    notify?.(`  🏆 tournament: variant ${winner.k}/${N} wins (Sharpe ${winner.btResult.sharpe?.toFixed(2)}, ${winner.btResult.trade_count} trades) over ${losers.length} other(s)`);
    channelNotify?.(`🏆 **${stratId}** tournament (${N} variants) — variant ${winner.k} wins, Sharpe ${winner.btResult.sharpe?.toFixed(2)}.`);

    return { ok: true, btResult: winner.btResult, vPaperId: winner.vPaperId };
  }

  // ── DataWiringAgent ─────────────────────────────────────────────────────────

  /**
   * Wire a new data column after BotJohn approval.
   * queueRow: row from data_ingestion_queue
   */
  async _wireColumn(queueRow) {
    const ctx = {
      role:           'add_column',
      REQUEST_ID:     queueRow.request_id,
      COLUMN_NAME:    queueRow.column_name,
      transform_spec: queueRow.transform_spec,
      provider:       queueRow.provider_preferred,
      refresh:        queueRow.refresh_cadence,
    };

    let result;
    try {
      result = await this._runSubagent('datawiring', queueRow.column_name, ctx);
      await this._query(
        `UPDATE data_ingestion_queue
         SET status = 'APPROVED_WIRED', wired_at = NOW()
         WHERE request_id = $1`,
        [queueRow.request_id]
      );
    } catch (e) {
      await this._query(
        `UPDATE data_ingestion_queue
         SET status = 'FAILED', failure_reason = $1
         WHERE request_id = $2`,
        [e.message, queueRow.request_id]
      );
      throw e;
    }
    return result;
  }

  // _unwireColumn + runReaperPass removed 2026-04-28 per CLAUDE.md
  // NEVER-DELETE-DATA core invariant. The data ledger is append-only —
  // orphaned columns from deprecated strategies stay collected so future
  // strategies can opt into them without re-backfilling history.

  // ── Internal helpers ────────────────────────────────────────────────────────

  async _runPaperHunter(candidateRow) {
    const ledger = await this._loadLedgerSnapshot();
    // Hydrate the paper's abstract + biblio from research_corpus so the
    // hunter has primary content even when WebFetch fails on a paywalled
    // DOI. With Sonnet 4.6 + a 1500-char abstract, ~80% of papers can be
    // blueprinted directly from the abstract; fetch becomes an optional
    // enhancement rather than a hard prerequisite.
    let paperBlock = { title: '', abstract: '', authors: [], venue: '', published_date: '' };
    try {
      const r = await this._query(
        `SELECT title, abstract, authors, venue, published_date::text AS published_date
           FROM research_corpus WHERE source_url = $1 LIMIT 1`,
        [candidateRow.source_url]
      );
      if (r.rows[0]) paperBlock = r.rows[0];
    } catch (_) { /* best-effort */ }

    const ctx = {
      role:            'extract',
      SOURCE_URL:      candidateRow.source_url,
      CANDIDATE_ID:    candidateRow.candidate_id,
      AVAILABLE_DATA:  JSON.stringify(ledger),
      PAPER_TITLE:     paperBlock.title || '',
      PAPER_ABSTRACT:  (paperBlock.abstract || '').slice(0, 8000),  // generous cap
      PAPER_AUTHORS:   Array.isArray(paperBlock.authors) ? paperBlock.authors.join(', ') : (paperBlock.authors || ''),
      PAPER_VENUE:     paperBlock.venue || '',
      PAPER_DATE:      paperBlock.published_date || '',
    };
    const raw = await this._runSubagent('paperhunter', candidateRow.candidate_id.slice(0, 8), ctx);
    return this._parseJSON(raw) || { rejection_reason_if_any: 'parse_failed', candidate_id: candidateRow.candidate_id };
  }

  /**
   * Saturday-brain fan-out: take an explicit list of candidate IDs (already
   * promoted to research_candidates by mastermind corpus rating), spawn
   * paperhunter in parallel for each, persist hunter_result_json + emit
   * paper_gate_decisions, and return the array of results in the same order.
   *
   * Differs from processQueue() in three ways:
   *   - Candidate IDs are passed in (no pending-status claim).
   *   - We do NOT invoke researchjohn classification or _codeFromQueue here;
   *     the saturday brain's Phase 5 (data_tier_filter) decides what runs
   *     synchronously in Phase 6 vs. drops to STAGING in Phase 7.
   *   - Concurrency is capped explicitly (paperhunter is parallel-safe but
   *     we don't want a 200-wide spawn storm overwhelming claude-bin).
   *
   * @param {string[]} candidateIds  array of research_candidates.candidate_id
   * @param {object}   opts
   *    - concurrency: max parallel paperhunters (default 8)
   *    - notify:      progress callback `(msg) => void`
   *    - onResult:    per-candidate callback `(idx, result) => void`
   * @returns {Promise<object[]>}    hunter results, indexed parallel to input
   */
  async runHunterFanout(candidateIds, opts = {}) {
    if (!Array.isArray(candidateIds) || candidateIds.length === 0) return [];
    const concurrency = Math.max(1, Math.min(opts.concurrency || 8, 32));
    const notify = opts.notify || (() => {});
    const onResult = opts.onResult || (() => {});

    // Hydrate candidate rows by ID. Order-preserving via a map.
    const { rows: rows } = await this._query(
      `SELECT candidate_id, source_url, kind, hunter_result_json
         FROM research_candidates
        WHERE candidate_id::text = ANY($1::text[])`,
      [candidateIds]
    );
    const byId = new Map(rows.map(r => [r.candidate_id, r]));
    const ordered = candidateIds
      .map(id => byId.get(id))
      .filter(Boolean);

    notify(`runHunterFanout: ${ordered.length}/${candidateIds.length} candidates resolved; concurrency=${concurrency}`);

    const results = new Array(ordered.length);
    let cursor = 0;
    let done = 0;

    const worker = async () => {
      while (true) {
        const i = cursor++;
        if (i >= ordered.length) return;
        const row = ordered[i];
        try {
          let result;
          if (row.kind === 'internal' && row.hunter_result_json && typeof row.hunter_result_json === 'object') {
            // MasterMindJohn pre-filled spec (e.g. ideator drafts) — skip
            // paperhunter spawn, just pass the spec through with bypass tag.
            result = {
              ...row.hunter_result_json,
              candidate_id: row.candidate_id,
              source_url:   row.source_url,
              _bypass:      'kind_internal',
            };
          } else {
            result = await this._runPaperHunter(row);
          }
          results[i] = result;

          // Persist + emit gate decision (mirrors processQueue:341–363).
          const isBypass = result?._bypass === 'kind_internal';
          if (!isBypass) {
            await this._query(
              `UPDATE research_candidates SET hunter_result_json = $1 WHERE candidate_id = $2`,
              [JSON.stringify(result), row.candidate_id]
            ).catch(() => {});
          }
          try {
            const paperId   = await paperIdForCandidate(row.candidate_id);
            const rejection = result?.rejection_reason_if_any;
            await emitGateDecision({
              paperId,
              candidateId:  row.candidate_id,
              strategyId:   result?.strategy_id || null,
              gateName:     'paperhunter',
              outcome:      rejection ? 'reject' : 'pass',
              reasonCode:   rejection || (isBypass ? 'kind_internal_bypass' : null),
              reasonDetail: rejection ? (result.rejection_detail || null) : null,
              metadata:     { has_spec: Boolean(result?.strategy_id), bypass: isBypass || undefined, source: 'saturday_brain' },
            });
          } catch (_) { /* gate emit best-effort */ }
        } catch (e) {
          results[i] = {
            rejection_reason_if_any: 'fetch_failed',
            candidate_id: row.candidate_id,
            source_url:   row.source_url,
            error:        e.message,
          };
        }
        done += 1;
        if (done % 10 === 0 || done === ordered.length) {
          notify(`runHunterFanout: ${done}/${ordered.length} done`);
        }
        try { onResult(i, results[i]); } catch (_) {}
      }
    };
    await Promise.all(Array.from({ length: concurrency }, () => worker()));
    return results;
  }

  async _codeStrategy(strategySpec, variantDirective = null) {
    // ctx construction (validation + SP-4 option-envelope guard + porting hook)
    // extracted to the pure, unit-tested buildCoderContext. The guard still
    // throws synchronously on an unsupported option underlying, which rejects
    // this async method's promise exactly as the inline throw did → propagates
    // to _codeFromQueue's catch.
    // variantDirective (Task S2): null on every call except a tournament
    // variant's — see _codeVariant. Threaded straight through to
    // buildCoderContext, which no-ops when it's null.
    const ctx = buildCoderContext(strategySpec, variantDirective);
    const result = await this._runSubagent('strategycoder', strategySpec.strategy_id || 'strategy', ctx);
    await this._registerStrategy(strategySpec).catch((e) =>
      console.error('[research-orch] strategy_registry insert failed:', e.message)
    );
    return result;
  }

  async _registerStrategy(spec) {
    const stratId = spec.strategy_id;
    if (!stratId) return;

    const pg = process.env.POSTGRES_URI;
    if (!pg) return;

    const { Pool } = require('pg');
    const pool = new Pool({ connectionString: pg });
    try {
      const params = {
        stop_pct:            spec.stop_pct,
        target_pct:          spec.target_pct,
        holding_period:      spec.holding_period,
        required_columns:    spec.data_requirements || [],
      };
      const universe = spec.universe
        ? [String(spec.universe).replace(/\s+/g, '')]
        : ['SP500'];
      const regimeConditions = Array.isArray(spec.regime_conditions)
        ? spec.regime_conditions.reduce((acc, r) => { acc[r] = true; return acc; }, {})
        : (spec.regime_conditions || {});

      // DEPRECATED: registry backtest_* mirror (read-consumers retired 2026-07-05)
      // backtest_sharpe seeded here is placeholder-only (initial registration,
      // pre-first-real-backtest); canonical strategy_backtest_runs is what
      // every reader now consults. See
      // docs/archive/superpowers/specs/2026-07-05-option-b-mirror-retirement-design.md.
      await pool.query(
        `INSERT INTO strategy_registry
           (id, name, description, tier, implementation_path, parameters, regime_conditions, universe, status, backtest_sharpe)
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 'pending_approval', $9)
         ON CONFLICT (id) DO NOTHING`,
        [
          stratId,
          stratId,
          spec.signal_logic || spec.hypothesis_one_liner || stratId,
          2,
          `src/strategies/implementations/${stratId}.py`,
          JSON.stringify(params),
          JSON.stringify(regimeConditions),
          universe,
          spec.reported_sharpe ?? spec.reported_metrics?.sharpe ?? null,
        ]
      );
      console.log(`[research-orch] strategy_registry: registered ${stratId} as pending_approval`);
    } finally {
      await pool.end();
    }
  }

  _loadManifestIds() {
    try {
      const p = path.join(OPENCLAW_DIR, 'src/strategies/manifest.json');
      if (!fs.existsSync(p)) return [];
      const manifest = JSON.parse(fs.readFileSync(p, 'utf8'));
      const strats   = manifest.strategies || {};
      return Object.keys(strats);
    } catch { return []; }
  }

  _loadStrategySignatures() {
    try {
      const p = path.join(OPENCLAW_DIR, 'src/strategies/strategy_signatures.json');
      if (!fs.existsSync(p)) return {};
      return JSON.parse(fs.readFileSync(p, 'utf8'));
    } catch { return {}; }
  }

  async _loadLedgerSnapshot() {
    try {
      // Query data_columns directly to get coverage fields (min_date, max_date, row_count)
      // which the materialized view data_ledger does not expose.
      const { rows } = await this._query(
        `SELECT column_name, provider, min_date, max_date, row_count, ticker_count
         FROM data_columns LIMIT 500`
      );
      return rows;
    } catch { return []; }
  }

  _parseJSON(raw) {
    if (!raw) return null;
    if (typeof raw === 'object') return raw;
    const text = String(raw);

    // 1. Try a fenced ```json block first — Sonnet 4.6 reliably ignores
    //    "no markdown" instructions and wraps in ```json...``` even when
    //    told otherwise. (2026-05-02 saturday-brain hit this — 2/2
    //    paperhunter outputs failed parse via the old greedy regex.)
    const fence = text.match(/```(?:json)?\s*\n?([\s\S]*?)```/i);
    if (fence) {
      try { return JSON.parse(fence[1].trim()); } catch (_) { /* fallthrough */ }
    }

    // 2. Try balanced-brace extraction starting at the first `{` or `[`.
    //    The pre-2026-05-02 regex /[\[{][\s\S]*[\]}]/ is greedy across
    //    nested/multi-block content; e.g. an opening `[` inside the
    //    preamble plus a closing `}` after the JSON yields invalid spans.
    const start = text.search(/[\[{]/);
    if (start >= 0) {
      const open  = text[start];
      const close = open === '{' ? '}' : ']';
      let depth = 0, inStr = false, esc = false;
      for (let i = start; i < text.length; i++) {
        const c = text[i];
        if (inStr) {
          if (esc) { esc = false; continue; }
          if (c === '\\') { esc = true; continue; }
          if (c === '"') { inStr = false; }
          continue;
        }
        if (c === '"') { inStr = true; continue; }
        if (c === open)  depth++;
        else if (c === close) {
          depth--;
          if (depth === 0) {
            const slice = text.slice(start, i + 1);
            try { return JSON.parse(slice); } catch (_) { break; }
          }
        }
      }
    }

    // 3. Direct parse of the trimmed text (LLM occasionally complies).
    try { return JSON.parse(text.trim()); } catch (_) { /* nope */ }

    // 4. Last resort — log a truncated snippet so the operator can
    //    diagnose why parse failed (pre-fix this was silent → "parse_failed"
    //    sentinel hid root cause for weeks).
    console.error(`[research-orch] _parseJSON failed; raw head: ${text.slice(0, 400).replace(/\n/g, '\\n')}`);
    return null;
  }

  // ── Core subagent runner ────────────────────────────────────────────────────

  _runSubagent(type, ticker, contextObj) {
    const tmpFile = `/tmp/research-ctx-${Date.now()}-${Math.random().toString(36).slice(2)}.json`;
    const ctxStr  = typeof contextObj === 'string' ? contextObj : JSON.stringify(contextObj, null, 2);

    try {
      fs.writeFileSync(tmpFile, ctxStr);
    } catch (e) {
      return Promise.reject(new Error(`Failed to write context file: ${e.message}`));
    }

    // Hard wall-clock cap so a single wedged claude-bin child can't block the
    // hunt fan-out (Promise.all over workers) until systemd's 6h ceiling. On
    // timeout the child is SIGKILLed and this rejects → the worker's per-
    // candidate catch degrades it to `fetch_failed` and the batch continues.
    // Backstop against an INFINITE hang, not a tight SLA — set well above the
    // longest legitimate paperhunter/strategycoder run (a complex strategycoder
    // can take many minutes). 20min default; override via env.
    const timeoutMs = (parseInt(process.env.OPENCLAW_SUBAGENT_TIMEOUT_S || '1200', 10) || 1200) * 1000;

    return spawnWithTimeout('node', [
      NODE_CLI,
      '--type',         type,
      '--ticker',       String(ticker),
      '--workspace',    DEFAULT_WORKSPACE,
      '--context-file', tmpFile,
    ], {
      cwd:   OPENCLAW_DIR,
      env:   { ...process.env, OPENCLAW_DIR },
      stdio: ['ignore', 'pipe', 'pipe'],
    }, { timeoutMs }).then(({ code, stdout, stderr, timedOut, error }) => {
      fs.unlink(tmpFile, () => {});
      if (timedOut) {
        throw new Error(`${type} timed out after ${timeoutMs / 1000}s (SIGKILLed)`);
      }
      if (error && code === -1) {
        throw new Error(`${type} spawn error: ${error}`);
      }
      if (code !== 0) {
        // claude-bin sometimes exits non-zero with all useful detail on
        // stdout (the Anthropic CLI dumps its error JSON there in --print
        // mode). Capture both streams so the operator sees the actual cause
        // — auth failure, rate limit, prompt parse error — instead of just
        // the spawn-line preamble.
        const combined = [
          stderr ? `stderr: ${stderr.trim()}` : '',
          stdout ? `stdout: ${stdout.trim()}` : '',
        ].filter(Boolean).join(' | ').slice(0, 1500);
        throw new Error(`${type} exited ${code}: ${combined || '(no output captured)'}`);
      }
      try {
        const parsed = JSON.parse(stdout);
        this._sessionCost += parsed.total_cost_usd ?? 0;
        return parsed.result ?? stdout;
      } catch {
        return stdout;
      }
    });
  }

  // ── Postgres helpers ────────────────────────────────────────────────────────

  async _query(sql, params = []) {
    if (!this._pool) {
      const { Pool } = require('pg');
      this._pool = new Pool({
        connectionString: process.env.POSTGRES_URI,
        max: 5,
      });
    }
    return this._pool.query(sql, params);
  }

  async _getPendingCount() {
    try {
      const { rows } = await this._query(
        `SELECT COUNT(*)::int AS n FROM research_candidates WHERE status = 'pending'`
      );
      return rows[0]?.n || 0;
    } catch { return 0; }
  }

  // ── Redis helpers ───────────────────────────────────────────────────────────

  async _getRedis() {
    if (!this._redis) {
      const Redis = require('ioredis');
      this._redis = new Redis(process.env.REDIS_URL || 'redis://localhost:6379', {
        maxRetriesPerRequest: 3,
        lazyConnect: true,
      });
      this._redis.on('error', (e) => console.error('[research-orch] Redis error:', e.message));
    }
    return this._redis;
  }
}

module.exports = ResearchOrchestrator;
module.exports._validateInferredFilter = _validateInferredFilter;
module.exports._validateInferredClass = _validateInferredClass;
module.exports._optionUnderlyingSupported = _optionUnderlyingSupported;
module.exports._isPrescreenShape = _isPrescreenShape;
module.exports._isIcScreenShape = _isIcScreenShape;
module.exports.buildCoderContext = buildCoderContext;
module.exports._variantPath = _variantPath;
module.exports.QUEUE_STATUS_FOR_REASON = QUEUE_STATUS_FOR_REASON;
module.exports.approvalBacktestTimeoutMs = approvalBacktestTimeoutMs;
module.exports._generateTearsheet = _generateTearsheet;
