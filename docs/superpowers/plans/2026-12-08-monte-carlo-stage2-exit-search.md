# Monte Carlo Stage 2 — Exit Search Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** For each strategy that passed Monte Carlo validation, search a grid of stop/target scale factors by replaying its stored trades, select a variant under overfitting controls, confirm it with one real backtest, and apply it as a scale on the strategy's own exit geometry — replacing the Saturday LLM adjustment steps.

**Architecture:** `src/montecarlo/exit_search.py` replays the real entries through the Stage 1 kernel once per variant to get a (days × variants) return matrix, selects with CSCV/PBO + plateau scoring, and gates on PBO, a paired bootstrap against the baseline and a Deflated Sharpe. An accepted variant is confirmed by a deferred-commit `run_backtest` carrying a new **scale** override, then written to `strategy_regime_params.stop_scale / target_scale`, which the shared override function applies in both backtest and live. Every search is recorded in `strategy_mc_searches`.

**Tech Stack:** Python 3 (numpy, pandas, psycopg2), PostgreSQL, Node (dashboard strings in `src/channels/api/server.js`), bash (`weekend_saturday.sh`).

**Spec:** `docs/superpowers/specs/2026-12-08-monte-carlo-validation-engine-design.md` — §7 as amended by **§15** (written with this plan; §15 wins where they differ), §9, §14.

## Global Constraints

- Work only in the git worktree for branch `mc-stage2`; `data/`, `.env`, `node_modules` there are symlinks to production — read-only.
- Box is 2 cores / 8 GB / no swap and runs a live book. Never load whole `prices.parquet`; never run the full pytest suite (only the files a task names); no heavy compute 19:45–21:30Z weekdays or across 11:05Z; real-data commands under `nice -n 19`.
- Tests reach the REAL database unless stubbed: every test uses fakes/monkeypatches; fixture tickers are fake (`ZZT1`…). A test that writes a real table, runs a real backtest, posts to Discord or spawns a process is a defect.
- Master data is append-only; no `DELETE` anywhere.
- Seeded RNG everywhere: `numpy.random.default_rng(seed)`, seeds from `zlib.crc32(f"{run_id}:{purpose}".encode())`.
- Sharpe is the engine's (`bootstrap.series_sharpe` / `nulls.book_sharpe`); never an independent formula.
- **Byte-identity rule:** with `stop_scale` and `target_scale` NULL (every row today) the backtest and live paths must produce exactly what they produce now. A test pins this.
- Grid (exact): stop scale ∈ {0.5, 0.75, 1.0, 1.5, 2.0, 3.0} × target scale ∈ {0.5, 1.0, 1.5, 2.0, 3.0, 4.0} = 36 variants; baseline = (1.0, 1.0). No max-hold dimension, no "no target".
- Apply gates (exact): PBO < 0.30; P(Sharpe_candidate − Sharpe_baseline > 0) ≥ 0.90 (paired block bootstrap, B = 5000); Deflated Sharpe of the candidate with `n_trials = 36` ≥ 0.95; confirming backtest total Sharpe − baseline run total Sharpe > 0 with ≥ 30 trades.
- CSCV: S = 10 contiguous time blocks, all C(10,5) = 252 splits.
- Minimum search set: 300 trades; fewer ⇒ decision `insufficient`.
- Scale bounds after composition with an existing scale: stop_scale ∈ [0.25, 4.0], target_scale ∈ [0.25, 6.0]; outside ⇒ clamp and record.
- No broker calls anywhere in this plan (open positions are not re-anchored; new geometry reaches new signals only).
- Commit subject prefix `mc:`; message ends `Co-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>`.

## Review Focus

1. A strategy whose stored trades already carry a non-NULL scale or an absolute `stop_pct` override: the replayed ×k must compose (new scale = old scale × k) and the confirming run must test exactly that composed policy.
2. Days on which a variant has no open position: the return matrix must not treat them as zero-return days differently between variants (NaN, NaN-aware Sharpe), or CSCV ranks variants on exposure instead of edge.
3. A confirming run that fails, errors or is OOM-killed mid-way: nothing may be left committed or half-applied (run rolled back, no params written, a `strategy_mc_searches` row with the reason).
4. Pure noise: the search must apply nothing (PBO near 0.5, bootstrap gate fails).
5. NULL scales in live signals: `engine._apply_regime_overrides_to_signals` must leave stop/target untouched; a non-finite or non-positive scale must be ignored with a log line, never produce a NaN level.

---

### Task 1: CSCV / PBO and plateau ranking (pure statistics)

**Files:** Modify `src/montecarlo/stats.py`; Test `tests/montecarlo/test_stats.py`

**Interfaces — Produces:**
```python
def cscv_pbo(M: np.ndarray, rf: np.ndarray, *, n_blocks: int = 10) -> dict
# M: (n_days, n_variants) daily returns, NaN = no position; rf: (n_days,) daily rf.
# -> {'pbo': float, 'oos_rank': (n_splits, n_variants) float array of OOS relative ranks in (0,1)
#     (1 = best), 'is_best': (n_splits,) int, 'n_splits': int, 'logits': (n_splits,) float}
# PBO = share of splits whose IS-best variant has OOS relative rank <= 0.5.
# Sharpe per (split half, variant) = bootstrap.series_sharpe on the concatenated half (NaN-aware).
# A variant with < 20 finite days in a half gets Sharpe = -inf for that half.
def plateau_scores(median_rank: np.ndarray, shape: tuple) -> np.ndarray
# median_rank: (n_variants,) laid out row-major on `shape` (n_stop, n_target);
# score = mean of the cell and its existing 4-neighbours' median ranks.
```

- [ ] **Step 1: failing tests** — (a) `cscv_pbo` on 36 iid-noise columns (1500 days, seed 0): `0.30 <= pbo <= 0.70`, `n_splits == 252`; (b) one column with +8 bp/day drift added to noise: `pbo < 0.10` and that column has the highest median `oos_rank`; (c) all-NaN column never becomes `is_best`; (d) `plateau_scores` on a 6×6 array with a single spike at an interior cell ranks the spike's score below a broad 3×3 plateau of slightly lower values (construct both; assert order); (e) corner cell averages over itself + 2 neighbours (exact value).
- [ ] **Step 2:** run `python3 -m pytest tests/montecarlo/test_stats.py -q` → new tests FAIL.
- [ ] **Step 3:** implement (contiguous near-equal blocks via `np.array_split`; itertools.combinations).
- [ ] **Step 4:** tests PASS.
- [ ] **Step 5:** commit.

### Task 2: Exit-search core (replay grid → decision; no DB writes, no backtest)

**Files:** Create `src/montecarlo/exit_search.py`; Test `tests/montecarlo/test_exit_search.py`

**Interfaces — Consumes:** `nulls._Ctx(trades, store, run_config)` with per-trade arrays `.sf .tf .mh .hook`, `nulls._full_row(ctx, chunk) -> (kernel_match, mismatch_by_reason, dates, rets, _)`; `bootstrap.paired_bootstrap(dates, returns, bench_dates, bench_returns, *, n, block_floor, seed) -> {… 'p_beat_bench' …}`; `stats.deflated_sharpe(sharpe_ann, n_days, skew, kurt, n_trials, trials_sharpe_std)`; `stats.cscv_pbo`, `stats.plateau_scores`; `risk_free.rf_daily_for`.

**Produces:**
```python
STOP_SCALES   = (0.5, 0.75, 1.0, 1.5, 2.0, 3.0)
TARGET_SCALES = (0.5, 1.0, 1.5, 2.0, 3.0, 4.0)
MIN_TRADES = 300
def variant_matrix(trades: list, store, run_config: dict, *, chunk: int = 20000) -> dict
# -> {'dates': ndarray[datetime64[D]] (union calendar of all variants), 'M': (n_days, 36) float (NaN = no position),
#     'variants': [(ks, kt), ...] row-major over STOP_SCALES x TARGET_SCALES, 'baseline_idx': int,
#     'n_trades': int, 'kernel_match': float (baseline variant only)}
# Trades flagged ctx.hook are excluded from every variant (they are not bracket exits).
# A trade with NaN stop (or NaN target) keeps NaN for that leg in every variant.
def search(trades: list, store, run_config: dict, *, seed: int, n_bootstrap: int = 5000,
           block_floor: int = 5) -> dict
# -> {'decision': 'candidate' | 'keep_baseline' | 'insufficient' | 'unsupported',
#     'reasons': [str, ...], 'n_trades', 'pbo', 'candidate': {'stop_scale','target_scale'} | None,
#     'baseline_sharpe', 'candidate_sharpe', 'p_improve', 'dsr', 'kernel_match',
#     'grid': [{'stop_scale','target_scale','sharpe','median_oos_rank','plateau'} x 36]}
# insufficient: < MIN_TRADES non-hook trades. unsupported: baseline kernel_match < 0.99.
# candidate = argmax plateau score; if it is the baseline variant -> keep_baseline ('baseline_is_best').
# keep_baseline with the failing gate named in reasons when any of: pbo >= 0.30, p_improve < 0.90, dsr < 0.95.
```

- [ ] **Step 1: failing tests** using `montecarlo.selfproof` builders (`make_strategy`, `run_config`, `stored_trades`) and the `_const_rf` pattern from `tests/montecarlo/test_nulls.py`: (a) `variant_matrix` baseline column reproduces the row's kernel series (`np.allclose` with `_full_row` on the unscaled ctx) and `kernel_match >= 0.99`; (b) doubling the stop scale never increases the count of `stop` exits (compare via a direct `kernel.replay` on the same trades); (c) **noise**: 400-trade no-skill book ⇒ `decision == 'keep_baseline'`; over 20 seeds, median `pbo` within [0.30, 0.70] and zero `candidate` decisions (mark slow parts so the file runs < 120 s; reduce `n_bootstrap` in tests, never thresholds); (d) **planted**: build bars where every held name mean-reverts hard after +3 % (so a tighter target is truly better — construct by adding a deterministic give-back after the target level) and assert the chosen `target_scale < 1.0` with `decision == 'candidate'`; if a deterministic construction cannot make all three gates pass honestly, assert instead that the best-plateau variant has `target_scale < 1.0` and `p_improve >= 0.90`, and say so in the report; (e) 200 trades ⇒ `insufficient`; (f) hook trades excluded (count).
- [ ] **Step 2–4:** FAIL → implement (one `_Ctx`, save base `sf/tf`, per variant set `ctx.sf = base_sf*ks`, `ctx.tf = base_tf*kt`, call `_full_row`; align on the union calendar with NaN; Sharpe via `series_sharpe`; `trials_sharpe_std` = std of the 36 variant Sharpes; p_improve = `paired_bootstrap(candidate, bench=baseline)['p_beat_bench']`) → PASS.
- [ ] **Step 5:** commit.

### Task 3: Scale semantics in the shared override path

**Files:**
- Create `src/database/migrations/174_exit_scale_and_search_columns.sql`
- Modify `src/execution/regime_param_override.py`, `src/execution/regime_param_resolver.py`, `src/execution/eligibility_manager.py`
- Tests: the existing test files that cover those three modules (find with `grep -rln "regime_param_override\|eligibility_manager\|regime_param_resolver" tests`), adding cases there.

**Migration 174 (additive, idempotent, `IF NOT EXISTS`):**
```sql
ALTER TABLE strategy_regime_params ADD COLUMN IF NOT EXISTS stop_scale DOUBLE PRECISION;
ALTER TABLE strategy_regime_params ADD COLUMN IF NOT EXISTS target_scale DOUBLE PRECISION;
ALTER TABLE strategy_mc_searches ADD COLUMN IF NOT EXISTS reasons JSONB;
ALTER TABLE strategy_mc_searches ADD COLUMN IF NOT EXISTS superseded BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE strategy_mc_searches ADD COLUMN IF NOT EXISTS applied BOOLEAN NOT NULL DEFAULT FALSE;
CREATE INDEX IF NOT EXISTS strategy_mc_searches_sid_idx ON strategy_mc_searches (strategy_id, computed_at DESC);
```
Apply it to the live DB in this task (read the file, execute once, verify the columns exist) — the only real-DB write this task makes.

**Semantics (exact):** final distance from the fill = (absolute `stop_pct` override if set, else the strategy's own distance) × `stop_scale` (NULL ⇒ ×1). Same for target. A scale that is non-finite or ≤ 0 is ignored with one log line. Scales live per (strategy, regime) like the other columns; the injected `param_override` map accepts `'stop_scale'` / `'target_scale'` keys beside `'stop_pct'` / `'target_pct'`. The same `OPENCLAW_BACKTEST_COUPLED_RECS` gate governs them.

**Interfaces — Produces:**
- `regime_param_resolver.stop_scale_override(strategy_id, regime_state) -> float | None`, `target_scale_override(...) -> float | None`.
- `regime_param_override.resolve_override(...)` returns the scales alongside what it returns today, and `apply_override(...)` applies them — keep both existing call sites (`unified_backtest.py` ~1303, `engine._apply_regime_overrides_to_signals`) working WITHOUT edits if the current signatures allow; if a signature must change, change both call sites in this task and list them.
- `eligibility_manager.set_params(..., stop_scale=None, target_scale=None, ...)` (None = keep, `NULL_SENTINEL` = reset), included in the audit before/after rows.

- [ ] **Step 1: failing tests** — (a) byte-identity: for a table of (entry, stop, target, direction) cases, `apply_override` with scales None returns exactly today's output (capture today's output first by running the unmodified function in the RED step and pinning the values); (b) long and short: scale 2.0 on a 4 % stop ⇒ 8 % distance on the correct side; (c) absolute `stop_pct=0.05` with `stop_scale=1.5` ⇒ 7.5 %; (d) NaN / 0 / negative scale ignored, levels unchanged, one log line; (e) injected map `{regime: {'stop_scale': 1.5}}` applies with no DB row; a regime absent from an injected map gets no scale (documenting the existing injected-map rule); (f) `set_params(stop_scale=1.5)` writes the column and the audit rows; `NULL_SENTINEL` resets; (g) resolver returns None for NULL.
- [ ] **Step 2–4:** FAIL → implement → PASS; run every test file you touched plus `tests/montecarlo/test_gate.py` (it fakes `strategy_regime_params`).
- [ ] **Step 5:** apply migration 174, verify with a SELECT on `information_schema.columns`, commit.

### Task 4: Apply path and CLI

**Files:** Modify `src/montecarlo/exit_search.py` (apply functions), `scripts/run_mc_validation.py`; Create `src/system_checks/checks/mc_exit_search_coverage.py`; Tests `tests/montecarlo/test_exit_search_apply.py`, `tests/montecarlo/test_cli.py`, `tests/system_checks/test_mc_exit_search_coverage.py`

**Consumes:** `exit_search.search`; `series.load_strategy_series`; `kernel.BarStore`, `kernel.engine_prices_loader`; `gate.strategy_verdict(conn, sid, enforced_only=True)`; coupling helpers in `src/execution/backtest_coupled_recs.py` (`_run_candidate(strategy_id, param_override, max_hold_days=None, resolver=None) -> (conn, run_id, metrics)`, `_chosen_resolver`, `_chosen_baseline_sharpe`, `_stored_baseline`, the apply sequence at ~409–491) — reuse them, do not re-implement the deferred-commit dance; `eligibility_manager.set_params(actor='mc_exit_search', source='mc_exit_search', ...)`; the CLI's `acquire_lock`, `_window_hit`, `_connect`, `_post_digest`, `run_strategies`.

**Produces:**
```python
# exit_search.py
def eligible(conn, strategy_id: str) -> tuple[bool, str]
# registry approved, not a benchmark sleeve, enforced strategy-level verdict == 'pass'.
def search_strategy(conn, strategy_id: str, *, cfg: dict) -> dict
# loads the primary run; search set = judged trades whose entry_regime is a currently ELIGIBLE cell
# (strategy_regime_params.eligible); result of search() plus {'strategy_id','base_run_id','regimes': [...]}.
def confirm_and_apply(conn, result: dict, *, dry_run: bool, runner=None) -> dict
# candidate only. Builds param_override carrying EVERY regime's existing overrides plus, for result['regimes'],
# stop_scale/target_scale = existing scale (or 1.0) x candidate, clamped to the bounds. Runs ONE deferred-commit
# confirming backtest. Accept iff confirm Sharpe - baseline run Sharpe > 0 and trades >= 30.
# Accept: set_params per regime, commit the run, panel rebuild, chosen-tier reassign exactly as coupling does.
# Reject / exception: rollback, nothing written. dry_run: no backtest, no writes.
# -> result + {'applied': bool, 'confirm_sharpe', 'new_run_id', 'apply_reason'}
def record(conn, result: dict) -> int   # INSERT strategy_mc_searches (stage='exit'), supersede older rows of the strategy
```
CLI: new members of the exclusive mode group — `--exit-search SID` (repeatable) and `--exit-search-backlog` (every eligible strategy whose current primary run has no non-superseded `stage='exit'` search row) — with `--no-apply` (search and record only) and the existing `--dry-run` (nothing written at all), `--limit`, `--force-window`. Takes the same lock (held ⇒ rc 6) and compute-window guard (20-min lead before each strategy; rc 5) as `--all`. After an applied change: compute and persist the new run's verdict through the existing single-strategy path (`run_strategies` internals, gate per the current mode), then digest. Summary line: `mc_exit_search: strategies=N candidate=N applied=N keep_baseline=N insufficient=N unsupported=N ineligible=N errors=N elapsed_s=…`. Per-strategy `try/except`: an error is recorded (`decision='error'`) and never aborts the batch.
System check `mc_exit_search_coverage` (tag `strategies`): WARN (not FAIL) listing eligible strategies whose current primary run has no exit-search row.

- [ ] **Step 1: failing tests** (all stubbed: fake conn, `runner` injected, coupling helpers monkeypatched): (a) confirm improves ⇒ `set_params` called once per regime in `result['regimes']` with composed scales, run committed, `applied True`; (b) confirm not better ⇒ rollback called, zero `set_params`, `applied False`, reason `confirm_not_better`; (c) runner raises ⇒ rollback, zero writes, reason carries the exception, `record` still writes a row; (d) existing scale 1.5 × candidate 2.0 ⇒ 3.0; × candidate 3.0 ⇒ clamped 4.0 with `clamped` in reasons; (e) the override map carries regimes outside `result['regimes']` unchanged; (f) `--dry-run` ⇒ no runner call, no writes; `--no-apply` ⇒ `record` called, runner not; (g) ineligible strategy skipped with its reason; (h) backlog selection SQL returns only strategies lacking a search row for the current run (fake rows); (i) one strategy raising does not stop the next; summary line format; (j) system check PASS/WARN.
- [ ] **Step 2–4:** FAIL → implement → PASS (`tests/montecarlo/test_exit_search_apply.py`, `test_cli.py`, the system-check test).
- [ ] **Step 5:** read-only smoke, outside 19:25–21:30Z: `nice -n 19 env PYTHONPATH=src python3 scripts/run_mc_validation.py --exit-search S_earnings_sue_pead --dry-run` — paste decision, PBO, p_improve, DSR, wall time and peak RSS (`/usr/bin/time -v`) in the report; confirm zero rows written.
- [ ] **Step 6:** commit.

### Task 5: Retire the Saturday adjustment steps; "Validation" section

**Files:** Modify `src/maintenance/weekend_saturday.sh`, `src/agent/curators/comprehensive_review.js` (proposal writes), `src/channels/api/server.js` (section `#rp-section`, ~5005–5038 and its JS ~9617–10260), `src/channels/api/routes_regime_proposals.js` (`/applied` source filter), `src/maintenance/doctor.py` (required-file list), `src/agent/run_maintenance.js` (weekend-sat verify prompt); Create `src/lib/mc_exit_search_api.js`; Test `tests/test_mc_exit_search_api.test.js` + the existing test of `routes_regime_proposals` if one exists.

**Requirements:**
- `weekend_saturday.sh`: remove steps "2/8 critique", "3/8 position-recs", "4/8 backtest-coupling" and "4b proposal auto-apply"; insert one step `mc exit-search backlog` = `python3 scripts/run_mc_validation.py --exit-search-backlog` (non-fatal: log the rc and continue); renumber the labels; delete the dead `BT_RC` block. Step 1 (comprehensive review), 5, 5b, 6, 7, 8 stay. `bash -n` must pass.
- `comprehensive_review.js`: stop inserting `strategy_regime_param_proposals` unless `OPENCLAW_REVIEW_PROPOSALS=1` (default off); memos unchanged.
- Do not delete `position_recommender.js`, `backtest_coupled_recs.py`, `proposal_manager.py` or their units (still runnable by hand; Stage 2 imports coupling helpers); remove `position_recommender.js` from doctor's required list only if doctor would otherwise fail — report what you found.
- `/api/regime-proposals/applied`: add `'mc_exit_search'` to the source list.
- New `GET /api/mc/exit-searches?days=30` served from `src/lib/mc_exit_search_api.js` (`loadExitSearches(dbQuery, days) -> [{strategy_id, decision, applied, pbo, stop_scale, target_scale, baseline_sharpe, candidate_sharpe, p_improve, dsr, confirm_sharpe, reasons, computed_at}]`, non-superseded rows, fails open to `[]`).
- Dashboard: section title "Strategy Adjustments" → "Validation"; keep the "Recent changes" table; replace the "Noted" table with an "Exit search" table fed by the new endpoint (columns: Strategy, Decision, Stop ×, Target ×, PBO, P(improve), DSR, Confirm Sharpe, When); every interpolated value through `_escStr`; existing badge palette only; remove the now-dead pending-proposals approve/reject UI only if nothing else references it — otherwise leave it and say so.
- Tests: the row-mapping helper (null-safe, applied flag, reasons); `node --check src/channels/api/server.js`.
- Do not restart any service.

- [ ] **Step 1–5:** failing test → implement → `node --test tests/test_mc_exit_search_api.test.js`, `node --check`, `bash -n src/maintenance/weekend_saturday.sh` → commit.

### Task 6 (controller): final review, merge, backlog run

Final whole-branch review; merge; apply nothing by hand. Run `--exit-search-backlog` as a transient unit (`MemoryMax=4500M`, nice 19) after 21:30Z and clear of 11:05Z; verify at the DB (`strategy_mc_searches`, `strategy_regime_params.stop_scale/target_scale`, new primary runs + their verdicts); report decisions per strategy and runtimes; changelog, spec §15 as-built notes, `/root/CLAUDE.md`, memory; johnbot restart on operator request.
