# Monte Carlo validation + optimisation engine — design

Date: 2026-12-08 · Status: DRAFT for operator approval · Size: project (three stages)

## 1. Intent

Today a strategy's standing rests on one backtest point estimate per regime
(activation: in-regime Sharpe ≥ bench + excess, n ≥ min trades), and its
stop / target / hold / size are tuned on Saturdays by an LLM proposing changes
that a single backtest accepts on any ΔSharpe > 0. Neither says whether the
edge is distinguishable from luck, and the tuning is an educated guess scored
on the same data it was guessed from.

The operator wants a Monte Carlo engine, built around the existing backtest
system, that

1. tests every strategy rigorously and **solidifies the live set** — a strategy
   whose alpha is not informative leaves the book;
2. **finds parameters concretely** (exits first, signal parameters at research
   time) instead of by guesswork;
3. **replaces the strategy-adjustment system**.

## 2. Operator decisions (as made, 2026-12-08)

- Scope is **staged, all three**: (1) verdict for every strategy, (2) exit-knob
  search, (3) signal-parameter search at research time only.
- Build approach **A — replay engine on our own records**; statistics from the
  literature are adopted where they fit (see §4).
- A failing strategy is **gated immediately** and moved to the **Inactive
  Stack** (no shadow period).

Everything else in this document is the designer's call and is marked
**[call]** where it is a choice a reader may want to overturn.

## 3. Goals / non-goals / anti-goals

Goals
- A verdict per (strategy, regime cell) and per strategy, reproducible from
  stored data, with a stated false-positive rate.
- Parameter choices that carry an explicit overfitting discount and are
  confirmed by one full backtest before anything is applied.
- The Saturday adjustment steps retired once Stage 2 is live.

Non-goals
- Synthetic price-path generation (approach B) and porting strategies to a
  vectorised library (approach C).
- Options-leg strategies (trades from `options_backtest`), intraday-engine
  trades and exit-hook exits in the replay kernel — v1 reports them
  `unsupported` and does not gate them.
- Changing sizing (rule C, weights formula), the bench definitions or the
  activation sliders.

Anti-goals (would make this a failure even if it runs)
- A verdict that disagrees with the run of record on the same trades (the
  11-24 shrink-Sharpe defect). Every verdict starts with a parity check.
- An optimiser that picks the best of N and reports its in-sample Sharpe.
- A statistics bug that deprecates the live book. The engine must prove
  itself on planted cases in the same run before it may gate (§8).
- Heavy compute inside the 15:00–16:15 ET window or alongside the fleet.

## 4. Approaches considered

A. **Replay engine on stored trades + the engine's own `simulate_trade`**
   (chosen). Verdict from resampling stored results; exits searched by
   replaying stored entries; signal parameters by budgeted full re-runs.
   Cheap, and measures exactly what the run of record measured. Trade-off:
   exit replay ignores that a changed exit can change later entries →
   mitigated by one confirming full backtest.
B. **Synthetic markets** — full backtest per simulated price history. 100
   paths × 113 strategies × 9–16 min > 1 year on this box, and synthetic
   prices break fundamentals / earnings / cross-sectional structure. Rejected.
C. **External library** (vectorbt, mlfinlab-style). Requires strategies as
   vectorised signal matrices; ours are per-bar code with PIT universes, exit
   hooks, honest costs. Porting = no longer testing what trades. Rejected as
   an engine; its literature is used inside A:
   - stationary block bootstrap (Politis–Romano; automatic block length
     Politis–White) for Sharpe intervals;
   - Deflated Sharpe Ratio (Bailey & López de Prado) for "best of N trials";
   - Probability of Backtest Overfitting via combinatorially symmetric
     cross-validation, CSCV (Bailey, Borwein, López de Prado, Zhu);
   - Benjamini–Hochberg false-discovery control across the fleet;
   - random-entry / permutation nulls (White's reality-check family).

## 5. Facts the design rests on (verified 2026-12-08)

- `strategy_backtest_trades`: 35 M rows; columns `run_id, strategy_id, ticker,
  direction, entry_date, entry_price, exit_date, exit_price, exit_reason,
  pnl_pct, holding_days, entry_regime, signal_stop, signal_target`. No stored
  daily marks; `backtest_panel.prepare_trades_for_curve` re-attaches them from
  closes and `unified_backtest._portfolio_daily_returns` builds the
  equal-weight daily series the run of record uses.
- `unified_backtest.simulate_trade(bars, entry_date, direction, entry_price,
  stop_loss, target_1, max_hold_days, …)` is a standalone per-trade simulator.
- Primary run per strategy: `strategy_backtest_runs.primary_window`; 113
  approved strategies, median 3 863 trades (p10 495); some runs carry > 100 k.
- A full backtest takes ~9–16 min (7 logged `elapsed_s`, p50 534 s); box is
  2 cores / 8 GB / no swap.
- Activation bench per regime: `pipeline_config.strategy_activation_bench_sharpe`
  (`_crypto` for crypto), from the `S_beta_spy` / `S_beta_btc` runs.
- Per-regime knobs live in `strategy_regime_params`
  (`eligible, size_scalar, stop_pct, target_pct, max_hold_days, set_by`).
- Inactive Stack on the Strategies page = lifecycle state ∈ {deprecated,
  archived, orphan}. Transitions go through `strategies/lifecycle.py
  .transition()` (manifest) and the registry row; the engine runs registry
  `status='approved'`, and demotion is registry-first.
- Adjustment system = `src/maintenance/weekend_saturday.sh` steps 3
  (position-recs, LLM), 4 (`execution.backtest_coupled_recs`), 4b
  (`strategies.proposal_manager --auto-apply-batch`), 5b (candidate tuner,
  LLM code edits kept if Sharpe does not regress); tables
  `strategy_sizing_recommendations`, `strategy_regime_param_proposals`;
  dashboard tab "Strategy Adjustments".
- Two older modules, `metrics/regime_param_montecarlo.py` and
  `metrics/intraday_path_montecarlo.py`, serve only the dashboard's sizing
  proposal routes (`routes_regime_2d.js`). They are not extended; they retire
  with the adjustment tab.
- 121 of 379 strategy files define `default_parameters()`; none declares a
  search space.

## 6. Stage 1 — the verdict

### 6.1 Inputs and parity
For each strategy with a primary run (registry `approved` and
`pending_approval`, manifest candidates/staging): load the run's trades and
attach marks.

**Which trades [call]: the book that trades.** Where the strategy has chosen
rows in `universe_shrink_metrics_effective` (88 of 113 approved), the verdict
judges the chosen-universe subset of the run's trades — the same set
`activation_assigner` scores — rebuilt the way `run_universe_shrink.py`
builds it. Where it has none, or its shrink parity verdict is a fail
(`universe_shrink_parity`, the long/short books), it judges the full primary
run, exactly as the effective view's readers fall back today.

**What a cell is: the run of record's entry-regime sub-book.** Trades are
grouped by `entry_regime` and each group gets its own equal-weight daily
series (`aggregate_per_regime` semantics: a trade books all its days to the
regime it was entered in). The `ALL` row is the series over every trade. No
day-tagging.

**Parity check, per row:** the recomputed Sharpe of each cell and of `ALL`
must match the stored number activation reads for it (effective shrink row,
else `strategy_backtest_regimes` / `total_sharpe`) within
`OPENCLAW_MC_PARITY_TOL` (default 0.10). A row that fails is `unverifiable`:
reported, never gated.

### 6.2 Test 1 — how sure is the Sharpe (paired block bootstrap)
For each row (each cell series and `ALL`): stationary block bootstrap of that
series **jointly with the bench sleeve's matching series on the same dates**
(the sleeve's same-entry-regime sub-book for a cell, its full series for
`ALL`; dates the sleeve lacks contribute to the strategy's Sharpe only).
B = 5 000, block length by Politis–White on the strategy series, floor 5
days. Outputs per row:
`sharpe`, `ci05`, `ci95`, `p_pos` = P(Sharpe > 0),
`p_beat_bench` = P(Sharpe_strategy − Sharpe_bench > 0).
Pairing makes the bench's own uncertainty part of the answer.

### 6.3 Test 2 — is it luck (random-entry nulls)
Two nulls, each N = 1 000 simulated books, replayed through the kernel (§6.5)
with the trade's own bracket geometry (stop / target as a fraction of entry,
same max hold, same costs):

- **Timing null (structure-preserving):** the book's entry-date clustering is
  kept. Each real entry date, with all the trades opened on it, is moved as
  one block to a date drawn at random from the same regime (without
  replacement across blocks; a trade whose ticker has no bar there is
  dropped and counted). Tickers, directions and per-date counts are
  unchanged, so a monthly-rebalance or calendar book is compared with
  equally clustered random books and cannot beat the null on diversification
  alone. Tests whether *when* matters.
- **Selection null:** same entry dates and directions; ticker drawn from the
  set of tickers the strategy traded within ±1 year of that date **[call:
  a cheap stand-in for the PIT universe; the builder may use the bounded
  resolver instead if it is fast enough]**. Tests whether *which name*
  matters. Skipped (not counted) for strategies with < 5 distinct tickers.

p-value per null = share of simulated books whose Sharpe ≥ the real one,
computed for the total and for each regime cell. A strategy/cell's luck
p-value is `min(p_timing, p_selection) × (number of nulls run)` (Bonferroni),
because an edge may legitimately come from either.

Runs with more trades than `OPENCLAW_MC_MAX_TRADES` (default 20 000) are
subsampled, stratified by regime and year, for the nulls only.

### 6.4 Fleet-level correction and the verdict rule
- Benjamini–Hochberg across all cells tested in the run → `q_luck`.
- Deflated Sharpe Ratio of the total Sharpe, trials = number of registry rows
  ever created for the class — **reported, not gated [call]** (it is very
  punitive at N ≈ 350 and the luck test already answers the question).

A **cell** (strategy, regime) is:
- `insufficient` if trades < the activation min-trades value for its class —
  not judged; existing activation rules decide it as today;
- `pass` if `q_luck ≤ 0.10` **and** `p_pos ≥ 0.90`;
- `fail` otherwise.

The **`ALL` row** is judged by the same rule (min trades = the class value).

A **strategy** is:
- `pass` if at least one cell passes **or** the `ALL` row passes;
- `fail` if at least one row was judged and none passes;
- `insufficient` / `unverifiable` / `unsupported` otherwise (not gated).

When only `ALL` passes, the strategy stays and its individually failing cells
are still switched off; cells that were `insufficient` remain with activation
**[call]**.

**BH family [call]:** the cells and `ALL` rows of registry-`approved`
strategies in a *fleet run*. The fleet run stores the resulting critical
p-value (`pipeline_config.mc_bh_critical_p`). Candidates, pending_approval
strategies and any single-strategy run are judged against that stored
critical value and never change another strategy's verdict. The family is
recomputed only by a fleet run (the first one, then on operator request or an
engine epoch), so verdicts do not depend on arrival order and the live set
does not move when a candidate is backtested.

Thresholds are `pipeline_config` rows (`mc_q_luck_max`, `mc_p_pos_min`,
`mc_bootstrap_n`, `mc_null_n`) with the defaults above **[call]**.
`p_beat_bench` is reported and shown, but beating the bench stays the
activation step's job (one comparator, as ruled 12-01) **[call]**.

### 6.5 Replay kernel
A vectorised (numpy) re-implementation of `simulate_trade`'s daily bracket
walk: inputs are arrays of (ticker, entry index, direction, entry price, stop,
target, max hold); output pnl, exit index, exit reason, daily marks. It must
honour the same fill model, gap-fill, double-touch rule, slippage and cost
model the primary run recorded in `config_json`. **Parity test:** on the real
trades of 10 reference strategies, kernel exits must equal stored exits for
≥ 99 % of non-hook trades, and the rebuilt Sharpe must match within 0.05.
Bars come from the hive/parquet prices store restricted to the strategy's
traded tickers (never the whole panel).

### 6.6 The gate (immediate, per operator)
Applied at the end of each verdict run, unless `OPENCLAW_MC_GATE=0`
(report-only kill switch):

- **Failing cell** of a passing strategy → `strategy_regime_params.eligible =
  false`, `set_by='mc_verdict'`. `activation_assigner` treats an
  `mc_verdict` fail as a hard OFF it may not switch back on; a later `pass`
  releases it.
- **Failing strategy** → registry `status='deprecated'` first, then manifest
  → `deprecated` via `lifecycle.transition` (actor `system:mc_verdict`,
  reason = the numbers). It appears in the Inactive Stack with an
  "MC fail" badge. Open positions unwind through the normal orphan-close
  path at the next cycle.
- **Candidates / pending_approval** are not deprecated (the 21-day reaper owns
  that) but `auto_approval` and `promotion_service` require verdict ≠ `fail`.
- **Benchmark sleeves** (`benchmark_sleeve=True`) are exempt.
- After gating: `activation_assigner --all` then `strategy_weights --rebuild`
  (activation before weights), one Discord digest to #botjohn-log.
- The hard-OFF is keyed on the verdict table (current row `fail`), not on
  `set_by`, which `activation_assigner` overwrites.
- **Deprecation is one-way unless the operator acts [call].** The lifecycle
  has no route from DEPRECATED back to live, and a deprecated strategy gets
  no new runs, so there is no automatic self-heal. `scripts/
  run_mc_validation.py --resurrect <sid>` does what was done by hand for
  kelly/tsmom on 11-28: manifest → `candidate` (fresh 21-day clock), registry
  → `pending_approval`, verdict rows marked superseded; the strategy then
  re-earns promotion through the normal gate, verdict included. Every gate
  action is a row in the audit table.

### 6.7 Cadence
A verdict is a deterministic function of the primary run (seeded RNG), so
re-running without a new run changes nothing. Therefore:
- one **fleet run** when Stage 1 lands (est. a few hours, serialised,
  transient systemd unit, `nice -n 19`, MemoryMax);
- thereafter **event-driven**: any new primary run triggers a verdict for that
  strategy (hook next to the existing post-commit panel rebuild), with
  `q_luck` recomputed against the stored fleet p-values;
- research: the staging/approval lane runs the verdict right after a
  candidate's approval backtest.

## 7. Stage 2 — exit search (replaces Saturday steps 3, 4, 4b)

Per strategy with verdict `pass`, non-hook, replay-supported:

- **Grid:** stop distance × {0.5, 0.75, 1, 1.5, 2, 3} of the trade's own
  stored stop distance; target × {0.5, 1, 1.5, 2, 3, none}; max hold ×
  {0.5, 1, 2} of the configured value → 108 variants, all strategy-relative
  so it works for ATR and fixed geometries alike **[call]**. Searched per
  strategy; per-regime only for cells with ≥ 500 trades.
- **Replay** stored entries through the kernel for every variant → a
  (days × variants) return matrix. Seconds to minutes per strategy.
- **Selection:** CSCV with S = 10 time blocks → PBO; candidate = the variant
  with the best median out-of-sample rank, preferring plateaus (score
  averaged with its grid neighbours).
- **Apply only if all hold:** PBO < 0.30; paired bootstrap
  P(Sharpe_candidate − Sharpe_baseline > 0) ≥ 0.90; DSR of the candidate with
  108 trials ≥ 0.95; **and** one confirming full backtest (deferred-commit,
  as coupling does today) reproduces an improvement. Then the candidate run
  becomes the primary run and `strategy_regime_params` gets the new values,
  `set_by='mc_exit_search'`; open positions' broker stops are re-anchored
  through the existing `alpaca_replace_stop` path. Otherwise: keep baseline,
  record why.
- **Cadence:** once per strategy (backlog for the passing fleet, ~15 min each
  dominated by the confirming run), then only when a new primary run lands
  for another reason (engine epoch, signal-parameter change). No weekly loop.

When Stage 2 is live, `weekend_saturday.sh` steps 3, 4, 4b are removed, the
"Strategy Adjustments" tab becomes "Validation" (verdict table + applied
changes log), and LLM size scalars stop being written (size comes from the
Sharpe weights). Steps 1–2 (comprehensive review, critique) stay only if
something other than position-recs reads them — builder to check and report.
Step 5b (candidate tuner — LLM *code* fixes on candidates) is a repair tool,
not parameter tuning; **kept [call]**, but its keep-if-Sharpe-not-worse test
becomes "verdict not worse".

## 8. Stage 3 — signal-parameter search (research time only)

- Strategies declare a class-level `PARAM_SPACE = {name: (low, high) | [..]}`
  for the parameters the paper leaves free. `strategycoder.md` requires it
  for new candidates; `strategy_lint` warns when `default_parameters()` is
  non-empty and `PARAM_SPACE` is absent.
- Run in the staging lane after the candidate's first backtest, only when that
  run has total Sharpe > 0 and verdict ≠ `fail` (no budget for junk).
- ≤ `OPENCLAW_MC_PARAM_VARIANTS` (default 16) variants by a space-filling
  draw that always includes the defaults; each is a full `run_backtest` with a
  parameter override, not committed; serialised; whole search capped at 5 h.
- Same selection rules as Stage 2 (CSCV PBO < 0.30, paired bootstrap ≥ 0.90,
  DSR with the trial count, plateau preference). Winner → registry
  `parameters`, its run committed as primary, then Stage 1 verdict and Stage 2
  exit search run on it. No winner → defaults stand.
- Existing strategies: no automatic backlog. `scripts/run_mc_validation.py
  --param-search <sid>` runs it on demand once a `PARAM_SPACE` is added.

## 9. Self-proof before gating (acceptance)

Unit-level, in the test suite, and re-run as a preflight inside every *fleet*
gating run (abort without gating on failure; single-strategy runs rely on the
suite):
- **Null strategies** (random entries on real bars, 200 seeds): ≤ 15 % reach
  `pass` at the default thresholds.
- **Clustered null** (long-only, entries bunched on month-ends, random
  names, no skill): same ≤ 15 % bound — guards the timing null against
  rewarding diversification or plain beta.
- **Planted edge** (random entries plus a +10 bp/day drift on held names): ≥
  90 % reach `pass`.
- **Exit search on noise:** applies nothing; PBO centred near 0.5.
- **Kernel parity** (§6.5) and **Sharpe parity** (§6.1).

## 10. Storage and layout

- Migration 173: `strategy_mc_verdicts` (strategy_id, run_id, regime | 'ALL',
  n_trades, sharpe, ci05, ci95, p_pos, p_beat_bench, p_timing, p_selection,
  q_luck, dsr, verdict, reasons jsonb, config jsonb, computed_at; latest row
  per (strategy_id, regime) is current), `strategy_mc_searches` (strategy_id,
  stage, base_run_id, grid jsonb, pbo, chosen jsonb, decision, new_run_id,
  computed_at), `strategy_mc_gate_actions` (audit).
- Code: `src/montecarlo/` — `series.py` (load + parity), `kernel.py`,
  `bootstrap.py`, `nulls.py`, `stats.py` (DSR, PBO/CSCV, BH), `verdict.py`,
  `gate.py`, `exit_search.py`, `param_search.py`; CLI
  `scripts/run_mc_validation.py` (`--all | --strategy`, `--no-gate`,
  `--exit-search`, `--param-search`, `--resurrect`).
- API `/api/strategies/mc` + Strategies-page columns (verdict badge, q, CI).
- System check `mc_verdict_coverage`: every approved strategy has a verdict
  for its current primary run.

## 11. Delivery order

Stage 1 (kernel → series/bootstrap/nulls/stats → verdict → self-proof → gate
→ fleet run → dashboard) is one plan and ships alone. Stage 2 and Stage 3 get
their own plans after the Stage 1 fleet results are in, because those results
(how many pass, runtimes, how sharp the tests are) decide their budgets.

## 12. Left to the builder

Block-length estimator details; kernel memory layout; subsampling scheme;
exact digest wording; how the event-driven hook is attached; whether the
selection null can afford the real resolver.

## 13. Known consequences

- The book has trailed SPY since September; a large share of the 113 may fail.
  With an immediate gate the live book can shrink sharply on the first run.
  The run prints the full verdict table before applying, and
  `OPENCLAW_MC_GATE=0` / `--no-gate` exist, but the default is to apply.
- 48 of the 113 approved primary runs have total Sharpe ≤ 0 and are live only
  through individual regime cells; they stand or fall on those cells.
- 35 approved runs exceed 20 000 trades (nulls subsampled); only 2 use exit
  hooks; all 113 share one engine config, so one kernel configuration covers
  the fleet.
- Long/short cross-sectional books are judged on the same equal-weight
  per-trade series as the run of record; if a book's parity check fails it is
  `unverifiable`, not failed.

## 14. Stage 1 as built (2026-12-08, branch `mc-stage1`)

Where the build departs from §6 / §9 / §13, this section is authoritative.

**Luck test (replaces the two separate nulls of §6.3).** One joint null per
row: the book's entry dates are circularly shifted on a regime clock (cells)
or the full calendar (`ALL`), and each ticker is redrawn from the pool of
names traded within ±365 days, at most once per signal date. `p_luck` is the
joint p-value; timing-only and selection-only p-values are diagnostics run at
n/5. Stopping is sequential (Besag–Clifford, h = 30) so a clearly failing row
costs seconds. Calibration on no-skill books: uniform 0.067, clumped 0.125,
month-end 0.058 pass at α = 0.10 before BH.

**Parity.** The real book's Sharpe in the luck test, and the series handed to
the bootstrap, are the kernel replay of the stored trades — never the stored
figure. A row is judged only when the kernel reproduces ≥ 99 % of stored
non-hook exits (`kernel_match`); below that it is `unverifiable`. More than
1 % strategy-hook exits ⇒ `unsupported`. The Sharpe-tolerance comparison of
§6 is diagnostic only. Further `unverifiable` reasons: `no_run_window`,
`regimes_unavailable`, `trade_set_mismatch` (a cell's judged trade count ≠
the count activation scores), `regime_relabelled` (> 5 % of a cell's trades
fall off today's regime clock), `no_critical_p`.

**Gate.**
- A strategy is deprecated only when its strategy-level verdict is `fail`
  and none of its rows is `unverifiable` / `unsupported`; otherwise its
  failing cells are switched off and it stays approved.
- Verdict rows carry `config.enforced`. Only rows written by a run that
  really applied the gate drive the activation hard-off and the promotion
  block (strategy-level fail, and failing cells excluded from qualifying
  regimes). Rows from `--no-gate`, a skipped self-proof, a window stop or the
  interlock are current and visible but inert.
- A verdict for a superseded primary run triggers no action. A compute error
  never overwrites a current verdict of the same run.
- Degenerate fleet run (empty BH family or zero rejections): rows kept as
  superseded evidence, `mc_bh_critical_p` untouched, no gate, rc = 7.
- Mass-deprecation interlock: planned deprecations above
  `pipeline_config.mc_max_deprecate_share` (default 0.50) of the judged
  approved non-sleeve strategies ⇒ nothing applied, rc = 8, unless
  `--allow-mass-deprecate`.
- Compute window 19:45–21:30Z weekdays: checked before every strategy (20-min
  lead), before the gate and the follow-ups, and by single-strategy runs
  (which exit 0). `--resume` continues from the JSONL checkpoint.
- Gate is ON when `OPENCLAW_MC_GATE` is unset (operator ruling §2).
- Operator ruling 2026-12-08: the gate runs CELLS-ONLY by default
  (`pipeline_config.mc_gate_mode`, overridden per run by `--gate-mode`;
  missing / unreadable / unknown value ⇒ `cells_only`): a strategy that would
  be deprecated keeps its registry status and gets `cell_off` on each failing
  regime cell (never `ALL`), audit detail `gate_mode: cells_only`; the rc = 8
  interlock therefore never trips. Applies to `--all`, `--strategy` and the
  primary-run hook child; not part of the checkpoint fingerprint.
- `mc_gate_mode = full` (or `--gate-mode full`) restores deprecation exactly
  as described in the first bullet.

**Self-proof (§9).** Synthetic market with a common daily factor shock
(σ 0.008); batches: no-skill, clustered no-skill (long-only, month-end
entries), planted +10 bp/day at 800 trades; BH within each batch. Fleet
preflight uses 120 seeds (≈ 25 min): 0 / 120, 0 / 120, 113 / 120. Known
power limits, reported not gated: the planted edge passes 0.875 when the
three batches share one BH family, and 0.825 at 400 trades.

**CLI.** `scripts/run_mc_validation.py (--all | --strategy SID | --resurrect
SID --actor operator:<name>) [--no-gate] [--dry-run] [--skip-selfproof
[--gate-without-selfproof]] [--selfproof-seeds N] [--limit N] [--resume]
[--force-window] [--allow-mass-deprecate]`. Exit codes: 2 unknown id, 3
self-proof failed, 4 follow-up failed, 5 compute window, 6 lock held, 7
degenerate run, 8 interlock.

**Operations.**
- Fleet re-gates: set `OPENCLAW_MC_ON_PRIMARY_RUN=0` in the drop-in and run
  one `--all` afterwards (a hook child can overlap the next backtest; in a
  burst most children exit on the lock).
- Runs committed outside `run_backtest` get no hook; `mc_verdict_coverage`
  shows them.
- A newer non-gating run supersedes enforced rows and releases their cells
  until the next gating run; deprecations stay.
- Crypto primary runs older than the 2026-11-23 bar backfill, and any
  strategy with per-signal hold caps, come out `unverifiable` until
  re-backtested.

## 15. Stage 2 amendments (2026-12-08, before build)

Grounding §7 against the code showed four things it assumed that are not
true. Where §7 and this section differ, this section wins.

1. **Scale, not absolute.** `strategy_regime_params.stop_pct / target_pct`
   and the backtest `param_override` are absolute fractions that REPLACE every
   trade's geometry, so a confirming run would test a flat stop while the
   replay tested "× k of the trade's own stop". Stage 2 adds
   `stop_scale` / `target_scale` (migration 174): final distance = (absolute
   override if set, else the strategy's own distance) × scale, NULL = × 1,
   applied by the one override function the backtest and the live engine
   share. NULL scales are byte-identical to today.
2. **No "no target".** Live brackets always carry a take-profit leg and the
   executor maps a non-finite target to a ±1 % bracket. The target axis is
   {0.5, 1, 1.5, 2, 3, 4}.
3. **No max-hold axis.** The live engine enforces max hold only for exit-hook
   strategies; for the rest a max-hold change would alter backtests and
   nothing else. Grid = 6 × 6 = 36 variants; DSR uses 36 trials.
4. **One scale pair per strategy, over its live cells.** The search set is the
   judged trades entered in currently eligible cells (≥ 300), and the chosen
   pair is written to those cells. The per-regime search of §7 is deferred.
5. **No broker re-anchor call.** Stage 2 makes no broker calls, but open
   positions DO migrate: the engine's re-emission updates the open
   `execution_signals` row's stop/target and `stop_reattach` follows the most
   recent submission — the same behaviour as today's absolute overrides. A
   tightened stop can therefore close a held position at the next cycle.
6. **Confirming run** reuses the coupling module's deferred-commit helpers;
   because a deferred commit skips the primary-run hook, the exit search
   computes the new run's verdict itself.
7. **Kept as is:** `OPENCLAW_BACKTEST_COUPLED_RECS=1` (it gates every override
   read, scales included); existing `size_scalar` values (the live sizer still
   reads them — resetting them is an operator decision); step 5b's Sharpe
   keep-test (a verdict on an uncommitted run needs Stage 3's in-memory path).
8. **Saturday script:** steps 2 (critique — read only by step 3), 3, 4 and 4b
   are removed and replaced by one `--exit-search-backlog` step; step 1 memos
   stay (chat, research page and paper hunt read them) but stop writing
   size/eligibility proposals unless `OPENCLAW_REVIEW_PROPOSALS=1`.

## 16. Stage 2 as built (2026-12-08, branch `mc-stage2`)

- **Search** (`src/montecarlo/exit_search.py`): 7 × 7 grid, stop × {0.25, 0.5,
  0.75, 1, 1.5, 2, 3}, target × {0.25, 0.5, 1, 1.5, 2, 3, 4} (widened to 0.25×
  on operator order 2026-12-08 21:58Z; 49 variants — 0.25 is now the lower
  edge, 0.5 an interior value); search set = non-hook trades entered in
  currently eligible cells, ≥ 300; one kernel replay per variant →
  (days × 49) matrix, NaN on days without a position.
- **Gates:** CSCV (10 blocks, 252 splits) PBO < 0.30; paired block bootstrap
  P(candidate > baseline) ≥ 0.90; White reality check on the 48 difference
  series (joint stationary bootstrap, max statistic, fixed-scale
  studentisation) `p_reality ≤ 0.05` — this REPLACED the planned Deflated
  Sharpe gate, which tested "Sharpe > 0" and was trivially 1.0 for any Stage 1
  pass (`chosen.dsr` now stores 1 − p_reality; `dsr_level` is informational).
  Candidate = best plateau score, ties to the variant nearest the baseline.
- **Never auto-applied:** a gated optimum on the grid edge
  (`candidate_at_edge`); a candidate whose median stop/target distance × scale
  leaves the live executor's [1 %, 50 %] bracket bounds
  (`distance_out_of_live_bounds`).
- **Confirm + apply** (`confirm_and_apply`): one deferred-commit backtest with
  an injected map carrying every regime's existing overrides plus the composed
  scales (existing × candidate, clamped [0.25, 4] / [0.25, 6]); accept iff
  Sharpe − baseline ≥ 0.10 and ≥ 30 trades; chosen-tier strategies need a
  chosen-tier baseline, and their full-universe run must not be below the
  stored total. Params are written only after the last backtest; any failure
  rolls back and restores. The new run's verdict is computed in-process
  (`applied` / `applied_unjudged` / `applied_verdict_regressed`).
- **Storage:** migration 174 — `strategy_regime_params.stop_scale /
  target_scale` (NULL = × 1, byte-identical to before), and
  `strategy_mc_searches.reasons / superseded / applied`; metrics live in
  `chosen` JSONB. Rows that must not block a retry are written superseded.
- **CLI:** `scripts/run_mc_validation.py --exit-search SID |
  --exit-search-backlog [--no-apply] [--dry-run] [--limit N]`; same lock; leads
  30 min before a search, 60 / 80 before a confirm, plus a 10:45–11:45Z guard
  (options refresh). Summary line `mc_exit_search: strategies= candidate=
  at_edge= applied= unjudged= regressed= keep_baseline= …`.
- **Saturday script:** critique / position-recs / coupling / auto-apply steps
  removed; one `--exit-search-backlog --no-apply` step (search and record
  only — applies are operator-run until the operator enables auto-apply);
  comprehensive-review memos stay, their size/eligibility proposals are off
  unless `OPENCLAW_REVIEW_PROPOSALS=1`.
- **Dashboard:** "Strategy Adjustments" → "Validation" (recent changes incl.
  stop× / target× deltas, exit-search table from `/api/mc/exit-searches`).
- **Known limits:** daily bars understate the intraday path, so tight
  stop/target variants are flattered (edge rule covers 0.5×, not 0.75×); the
  objective is exposure-blind; scales compose again on every re-search
  (bounded by the clamps); max hold and per-regime search are not built; step
  5b's keep-test is still Sharpe-based.

## 17. Stage 3 amendments (2026-12-08, before build)

Grounding §8 against the code changed it. Where §8 and this section differ,
this section wins.

1. **Tuned parameters get their own store.** Only the live loader reads
   registry `parameters`; every backtest instantiates with
   `default_parameters()`, and the registry column is a mixed metadata bag that
   one upsert replaces wholesale. A winner written there would trade live and
   never be backtested. New table `strategy_tuned_params` (migration 175, with
   an append-only change log); `run_backtest` and the live loader both merge it
   over the defaults. No row = unchanged behaviour.
2. **Queued, not in the staging lane.** 16 full backtests are ~3 h at the
   fleet median (10.7 min) against a 90-min lane. The search runs from
   `--param-search-backlog` (unit files documented, not installed).
3. **Variants are isolated subprocesses** (one at a time, 4500M cap, 45-min
   timeout) that backtest uncommitted, extract the daily series and roll back;
   finished variants are cached so an interrupted search resumes.
4. **Selection** = Stage 2's gates as built (PBO < 0.30, paired bootstrap
   ≥ 0.90, White reality check p ≤ 0.05; no DSR). Plateau preference = the
   variant's median out-of-sample rank averaged with its 2 nearest neighbours
   in normalised parameter space. All variants share the base run's end date.
5. **Apply** = the winner's own deferred-commit run must beat the defaults
   variant of the same search by ≥ 0.10 Sharpe; the run and the tuned row
   commit in one transaction; the new run's verdict is computed in-process.
6. **Live strategies are not auto-changed.** The staging approver promotes
   right after the first backtest, so a search may land on a live strategy:
   the backlog applies only to non-approved strategies; an approved one is
   recorded as `candidate` and applied by an explicit `--param-search SID`.
7. **Stage 2 does not chain at research time** (it needs an approved strategy
   with eligible cells and ≥ 300 trades); its own backlog picks the strategy up.
8. **Own lock** (`logs/.mc_param_search.lock`) so primary-run verdict hooks
   keep working during a multi-hour search.

## 18. Stage 3 as built (2026-12-09)

Plan `docs/superpowers/plans/2026-12-08-monte-carlo-stage3-param-search.md`;
§17 amendments stand except where this section says otherwise.

- **Store.** `strategy_tuned_params` (+ append-only
  `strategy_tuned_param_changes`; migrations 175, 176 — `n_trials`,
  `code_sha`, `space_fingerprint`). `run_backtest(strategy_params=None)` and
  the live loader (`registry.get_approved_strategies(cur=)`, the engine's
  on-demand exit-hook instance) merge the row over `default_parameters()`.
  No row ⇒ byte-identical. `config_json` records `strategy_params` /
  `strategy_params_source` only when non-empty. A failed tuned lookup ABORTS a
  backtest (missing table still = defaults); live falls back to defaults and
  logs `TUNED_PARAMS_LOOKUP_FAILED`.
- **Declaration.** Class attribute `PARAM_SPACE = {name: (low, high) | [choices]}`
  (tuple = bounds, list = choices, int bounds for int defaults, no bool,
  default inside). Lint WARN kinds `param_space_missing`,
  `param_space_unknown_key`, `param_space_malformed` (advisory); coder prompt
  and skill require it. Worked example: `S24_52wk_high_proximity`.
- **Search** (`src/montecarlo/param_search.py`, worker
  `scripts/mc_param_variant.py`). ≤ `OPENCLAW_MC_PARAM_VARIANTS` (16) variants
  by seeded Latin hypercube, seed = (strategy, space) so a re-search repeats
  them; variant 0 = coded defaults; an existing tuned row is the INCUMBENT and
  the baseline. Each variant: capped subprocess (4500M, 45 min, own
  `oom_score_adj`), uncommitted backtest → series → rollback → npz cache keyed
  by base run + space + content hashes of the strategy file / engine / worker /
  series code. Eligible: non-empty valid space, registry pending/approved,
  primary Sharpe > 0, enforced verdict not fail. Variant 0 must reproduce the
  base run within 0.05 engine Sharpe. Gates as Stage 2 (PBO < 0.30, paired
  bootstrap ≥ 0.90, reality check ≤ 0.05) against the baseline; plateau =
  median OOS rank averaged with the 2 nearest neighbours.
- **Apply.** One deferred-commit run of the candidate; it must reproduce the
  candidate variant (±0.05) and beat the baseline's engine Sharpe by ≥ 0.10.
  **The confirm is a reproduction, not independent validation** — the gates
  and the in-sample delta are the evidence. Run + tuned row commit in one
  transaction; registry status is re-read under `FOR SHARE` first. Never
  applied: a budget-truncated selection; an approved strategy from the
  backlog. Applying explicit runs need `--actor operator:<name>`.
- **Stage 1 on a tuned run.** Luck p × cumulative `n_trials` before the
  BH / critical-p comparison (`verdict.compute_strategy`); untuned runs
  untouched.
- **CLI.** `--param-search SID [--no-apply|--dry-run]`,
  `--param-search-backlog` (90-day cooldown `OPENCLAW_MC_PARAM_COOLDOWN_DAYS`,
  5 h budget `OPENCLAW_MC_PARAM_BUDGET_MINS`), `--param-revert SID --actor …`
  (defaults run + emptied row in one transaction). Own lock
  `logs/.mc_param_search.lock`; rc 5 = guarded window or another backtest
  running (waits 10 min first), rc 6 = lock held. Unit files in
  `docs/systemd/mc-param-search/` — NOT installed.
- **Surfaces.** `/api/mc/param-searches`, `/api/mc/tuned-params`, dashboard
  Validation section (tables "Tuned parameters in force", "Parameter search");
  system check `tuned_params_consistency`.
- **Known limits.** Searches the full/capped universe, not the chosen tier;
  only luck p is trial-corrected; Stage 2 and Stage 3 each re-open on the
  other's new primary run (cooldown only on Stage 3); OOM-killed variants
  count toward the 2-attempt limit; `applied_unjudged` waits for the next
  fleet run; `validate_strategy`, `auto_backtest`, `universe_grid_cli`, factor
  screens still instantiate on defaults.
