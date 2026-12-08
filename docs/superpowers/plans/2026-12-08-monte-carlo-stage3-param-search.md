# Monte Carlo Stage 3 — Signal-Parameter Search Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a strategy declare the free parameters of its paper (`PARAM_SPACE`), search ≤ 16 parameter variants with full backtests under the Stage 2 overfitting gates, and make a winning set the strategy's parameters in BOTH backtest and live.

**Architecture:** A new table `strategy_tuned_params` is the single source of tuned parameters; `run_backtest` and the live strategy loader both merge it over `default_parameters()`. `src/montecarlo/param_search.py` draws a space-filling set of variants (defaults always included), runs each as an isolated, memory-capped subprocess that backtests uncommitted, extracts the daily return series and rolls back, then selects with CSCV/PBO, a paired bootstrap and the White reality check. A winner is re-run as a deferred-commit primary run and written with its parameters in one transaction. The search is queued, not run inside the staging lane.

**Tech Stack:** Python 3 (numpy, pandas, psycopg2), PostgreSQL, Node (dashboard strings, prompts), systemd unit files (documented, not installed).

**Spec:** `docs/superpowers/specs/2026-12-08-monte-carlo-validation-engine-design.md` — §8 as amended by **§17** (written with this plan; §17 wins), §16 (Stage 2 as built).

## Global Constraints

- Work only in the git worktree for branch `mc-stage3`; `data/`, `.env`, `node_modules` there are symlinks to production — read-only.
- Box is 2 cores / 8 GB / no swap with a live book. Never load whole `prices.parquet`; never run the full pytest suite (only the files a task names); no heavy compute weekdays 19:45–21:30Z or 10:45–11:45Z; real-data commands under `nice -n 19`. A full backtest needs ~4.5 GB: never two at once.
- Tests reach the REAL database unless stubbed: every test uses fakes/monkeypatches and fake tickers (`ZZT1`…). A test that writes a real table, runs a real backtest, posts to Discord or spawns a process is a defect.
- Master data is append-only; no `DELETE` on any existing table. `strategy_tuned_params` is "current state" (upsert); its history lives in the append-only `strategy_tuned_param_changes`.
- Seeded RNG everywhere: `numpy.random.default_rng(seed)`, seeds from `zlib.crc32(f"{run_id}:{purpose}".encode())`.
- Sharpe is the engine's (`bootstrap.series_sharpe`); never an independent formula.
- **Byte-identity rule:** with no `strategy_tuned_params` row for a strategy (every strategy today) `run_backtest` and the live loader must produce exactly what they produce now. A test pins this.
- Parameter precedence (exact): backtest = `default_parameters()` < tuned row; live = `default_parameters()` < registry `parameters` (as today) < tuned row. An explicit `strategy_params` argument to `run_backtest` replaces the tuned row for that run (`{}` = pure defaults).
- Variants: ≤ `OPENCLAW_MC_PARAM_VARIANTS` (default 16) including the defaults as variant 0; minimum 6, else decision `insufficient_budget`.
- Gates (exact, same constants as Stage 2): PBO < 0.30 (CSCV, 10 blocks); paired bootstrap P(candidate > defaults) ≥ 0.90 (B = 5000); White reality check over the non-default variants `p_reality ≤ 0.05` (B = 2000). A variant with < 30 trades is excluded (all-NaN column).
- Apply (exact): the confirming run IS the winner's committed run — accept iff its total Sharpe − the defaults variant's Sharpe (same search, same data vintage) ≥ 0.10.
- Search preconditions: strategy declares a non-empty `PARAM_SPACE`; current primary run total Sharpe > 0; current strategy-level MC verdict is not `fail`; registry status in (`pending_approval`, `approved`).
- Auto-apply only when registry status ≠ `approved`. For an approved (live) strategy the backlog records `candidate`; only an explicit `--param-search SID` applies.
- Whole search wall-clock cap 5 h (`OPENCLAW_MC_PARAM_BUDGET_MINS`, default 300); per-variant timeout 45 min; per-variant memory cap 4500M.
- No broker calls. No new systemd unit is installed or enabled by this plan (unit files are added under `docs/systemd/` only).
- Commit subject prefix `mc:`; message ends `Co-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>`.

## Review Focus

1. A tuned row exists and someone re-backtests the strategy for another reason (fleet re-gate, Stage 2 confirm, candidate tuner): the run must use the tuned parameters and say so in `config_json`; otherwise live and backtest diverge silently.
2. A variant subprocess is OOM-killed, times out or raises: that variant becomes an excluded column, the search continues, nothing is left committed (no orphan run rows, no demoted primary run).
3. A `PARAM_SPACE` key that the strategy never reads, a bound pair with low ≥ high, a non-numeric bound, an empty choice list: rejected with a named reason before any backtest is spent.
4. Pure noise across variants: the search applies nothing.
5. The search is interrupted (window, reboot): a later run resumes from finished variants and never re-spends them; a changed primary run or changed `PARAM_SPACE` invalidates the cache.

---

### Task 1: Tuned-parameter store and the backtest/live seam

**Files:**
- Create `src/database/migrations/175_strategy_tuned_params.sql`, `src/strategies/tuned_params.py`
- Modify `src/backtest/unified_backtest.py` (`run_backtest` signature + instantiation ~1894 + `config_json` ~2022–2101), `src/strategies/registry.py` (`get_approved_strategies` ~643–664)
- Tests: `tests/strategies/test_tuned_params.py`, plus cases in the existing test files covering `get_approved_strategies` and `run_backtest` instantiation (find with grep; fully stubbed only)

**Migration 175 (additive, idempotent):**
```sql
CREATE TABLE IF NOT EXISTS strategy_tuned_params (
  strategy_id TEXT PRIMARY KEY, params JSONB NOT NULL, base_run_id UUID, run_id UUID,
  set_by TEXT NOT NULL, set_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS strategy_tuned_param_changes (
  id BIGSERIAL PRIMARY KEY, strategy_id TEXT NOT NULL, before_params JSONB, after_params JSONB,
  base_run_id UUID, run_id UUID, actor TEXT NOT NULL, reason TEXT, changed_at TIMESTAMPTZ NOT NULL DEFAULT now());
```
Apply it to the live DB in this task (execute once via a dotenv-loaded psycopg2 snippet, verify with `information_schema.tables`) — the only real-DB write of this task.

**Interfaces — Produces:**
```python
# src/strategies/tuned_params.py
def load(cur, strategy_id: str) -> dict            # {} when no row / table missing / params not an object; never raises
def load_many(cur, strategy_ids: list) -> dict     # {sid: params}
def set_params(cur, strategy_id: str, params: dict | None, *, actor: str, reason: str = '',
               base_run_id=None, run_id=None) -> dict
# upsert (params None => row removed via UPDATE-free path: write an audit row and set params = '{}'::jsonb);
# always appends strategy_tuned_param_changes; does NOT commit (caller owns the transaction); returns {'before','after'}.
```
- `run_backtest(..., strategy_params: dict | None = None)`: `None` ⇒ `tuned_params.load` on the run's connection; a dict ⇒ exactly that dict. Instance = `strategy_cls(parameters=<merged or None>)`; when the resolved dict is empty call `strategy_cls()` exactly as today. `config_json` gains `'strategy_params'` (the resolved dict) and `'strategy_params_source'` (`'defaults'|'tuned'|'explicit'`) ONLY when the resolved dict is non-empty (byte-identity).
- `get_approved_strategies`: after today's registry `params`, merge the tuned row on top (one `load_many` query for all ids; a failure logs once and falls back to today's behaviour).
- CLI of `unified_backtest`: add `--strategy-params JSON` passing through to `run_backtest` (used by the variant worker's manual debugging; default absent).

- [ ] **Step 1: failing tests** — (a) `load` returns `{}` for no row, for a DB error (cursor raising), and for a non-object value; (b) `set_params` writes the upsert and one audit row with before/after, does not call commit; `None` empties the row and audits it; (c) `run_backtest` instantiation helper (factor the resolve into a small pure function `resolve_strategy_params(cur, strategy_id, explicit) -> (dict, source)` and test it): no row ⇒ `({}, 'defaults')`; row ⇒ `(row, 'tuned')`; explicit `{}` ⇒ `({}, 'defaults')` even when a row exists; explicit dict ⇒ `(dict, 'explicit')`; (d) byte-identity: with no row the strategy class is called with NO arguments and `config_json` has neither new key (assert on a stubbed class + the config builder); (e) `get_approved_strategies` with a stub registry row `{a: 1}`, defaults `{a: 0, b: 2}`, tuned `{b: 5}` ⇒ instance parameters `{a: 1, b: 5}`; tuned lookup raising ⇒ `{a: 1, b: 2}` and one log line.
- [ ] **Step 2–4:** FAIL → implement → PASS (name every test file you ran).
- [ ] **Step 5:** apply migration 175, verify, commit.

### Task 2: Parameter space, variant draw and selection (pure; no DB, no backtests)

**Files:** Create `src/montecarlo/param_search.py`; Test `tests/montecarlo/test_param_search.py`

**Interfaces — Consumes:** `stats.cscv_pbo(M, rf, *, n_blocks=10)`, `exit_search.reality_check(D, c, *, n, seed, block_floor=5) -> {'p_reality',…}`, `bootstrap.paired_bootstrap(...)['p_beat_bench']`, `bootstrap.series_sharpe`, `risk_free.rf_daily_for`, constants `exit_search.PBO_MAX / P_IMPROVE_MIN / P_REALITY_MAX` (import them; do not copy values).

**Produces:**
```python
MIN_VARIANTS = 6
MIN_VARIANT_TRADES = 30
APPLY_MIN_DELTA = 0.10
def parse_space(strategy_cls) -> tuple[dict, list[str]]
# -> ({name: ('float', lo, hi) | ('int', lo, hi) | ('choice', [..])}, problems). Problems (each a named reason):
# 'no_param_space', 'not_a_dict', f'unknown_key:{k}' (k not in default_parameters()), f'bad_bounds:{k}' (non-numeric, lo >= hi),
# f'empty_choices:{k}', f'default_outside:{k}' (the default not inside [lo, hi] / not among choices). bool is not numeric.
# ('int', …) iff both bounds are ints and the default is an int.
def draw_variants(space: dict, defaults: dict, n: int, seed: int) -> list[dict]
# variant 0 == {k: defaults[k] for k in space}; variants 1..n-1 by a seeded Latin hypercube over the numeric dims
# (ints rounded, clipped to bounds) and a balanced seeded draw over choices; no duplicates (re-draw; fewer than n is allowed
# when the space is small); deterministic for (space, defaults, n, seed).
def space_fingerprint(space: dict, defaults: dict) -> str     # sha1 hex of the canonical JSON
def variant_key(params: dict) -> str                          # sha1 hex of the canonical JSON (sorted keys, repr floats)
def build_matrix(series: list) -> dict
# series[i] = None | {'dates': [...], 'returns': ndarray, 'n_trades': int, 'sharpe': float}
# -> {'dates': ndarray[datetime64[D]], 'M': (n_days, n_variants) with NaN (never 0) where a variant has no position;
#     a None entry or one with n_trades < MIN_VARIANT_TRADES is an all-NaN column}
def select(variants: list, series: list, *, seed: int, n_bootstrap: int = 5000, n_reality: int = 2000) -> dict
# -> {'decision': 'candidate' | 'keep_defaults' | 'insufficient', 'reasons': [...], 'pbo', 'p_improve', 'p_reality',
#     'candidate_idx' | None, 'candidate': params | None, 'defaults_sharpe', 'candidate_sharpe',
#     'grid': [{'params', 'sharpe', 'n_trades', 'median_oos_rank', 'score', 'usable'} per variant]}
# insufficient: defaults column unusable ('defaults_unusable') or < MIN_VARIANTS usable columns ('too_few_variants').
# score = mean of the variant's median OOS rank and those of its 2 nearest usable neighbours in normalised parameter
# coordinates (numeric dims scaled to [0,1], a choice mismatch counts distance 1); candidate = argmax score among usable
# non-default variants, ties to the one nearest the defaults; if the defaults variant has the top score -> keep_defaults
# ('defaults_are_best'); otherwise keep_defaults naming each failing gate.
```

- [ ] **Step 1: failing tests** — `parse_space`: each problem reason fires on a minimal stub class; int/float/choice typing; bool rejected. `draw_variants`: variant 0 is the defaults; deterministic; all inside bounds; ints are ints; no duplicates; a 1-dim 3-choice space yields ≤ 3 variants. `build_matrix`: NaN-not-zero, unusable columns all-NaN, union calendar sorted. `select` on synthetic series (build daily-return arrays directly — no kernel needed): (a) 16 iid-noise variants over 1500 days, 20 seeds ⇒ zero `candidate`; (b) one variant with a strong planted mean and its two nearest neighbours mildly better ⇒ `candidate` with that index, all three gates passing honestly; (c) defaults all-NaN ⇒ `insufficient`/`defaults_unusable`; (d) 5 usable columns ⇒ `too_few_variants`; (e) a lone spike whose neighbours are poor loses to a broad plateau (assert chosen index). Never weaken a threshold; lower `n_bootstrap`/`n_reality` in tests for speed.
- [ ] **Step 2–4:** FAIL → implement → PASS (`PYTHONPATH=src python3 -m pytest tests/montecarlo/test_param_search.py -q`, < 120 s).
- [ ] **Step 5:** commit.

### Task 3: Variant worker, orchestration, apply and record

**Files:** Create `scripts/mc_param_variant.py`; Modify `src/montecarlo/param_search.py` (orchestration functions), `src/montecarlo/exit_search.py` (`record` gains `stage: str = 'exit'`; supersede scoped to that stage; all existing callers unchanged); Tests `tests/montecarlo/test_param_search_run.py`, existing `tests/montecarlo/test_exit_search_apply.py` stays green.

**Variant worker** `scripts/mc_param_variant.py --strategy SID --params JSON --out PATH [--universe-cap X] [--end-date D]`: opens its own connection; `run_backtest(SID, conn=c, commit=False, return_metrics=True, strategy_params=params, universe_cap=…, end_date=…, generate_tearsheet=False)`; on the SAME connection `series.load_strategy_series(c, SID)` and takes `rows['ALL']`; ALWAYS `c.rollback()` in `finally`; writes `PATH` atomically (tmp + `os.replace`) as `.npz` with `dates` (datetime64[D]), `returns`, `n_trades`, `sharpe`, `elapsed_s`, `params_json`; exit 0 on success, non-zero otherwise. It must never commit and must never call anything that rolls back before the series is read.

**Produces (param_search.py):**
```python
ACTOR = 'mc_param_search'
def eligible(conn, strategy_id: str) -> tuple[bool, str]
# registry status in ('pending_approval','approved'); not a benchmark sleeve; a primary run with total_sharpe > 0;
# current strategy-level MC verdict (gate.strategy_verdict) is not 'fail'; parse_space has no problems (else the first problem).
def plan(conn, strategy_id: str, *, n_variants: int, budget_mins: int) -> dict
# -> {'strategy_id','base_run_id','space','defaults','variants', 'universe_cap' (from the base run's config_json, may be None),
#     'end_date' (the base run's end date — every variant uses it, so all share one data vintage),
#     'est_minutes_per_run' (base run duration if recorded, else 15), 'fingerprint'}
# n is reduced so that n * est_minutes_per_run <= budget_mins; n < MIN_VARIANTS => decision 'insufficient_budget'.
def run_variants(plan: dict, *, cache_dir, runner=None, window_hit=None, deadline=None) -> list
# serial; per variant: cache hit (cache_dir/<sid>/<base_run_id>/<fingerprint>/<variant_key>.npz) => load; else
# runner(plan, params, out_path, timeout_s=2700) (default runner = capped subprocess of the worker: `systemd-run --scope
# -p MemoryMax=4500M` when uid 0 and the probe works, else plain; nice 19; env PYTHONHASHSEED=0, NUMEXPR_MAX_THREADS=1,
# OPENCLAW_MC_ON_PRIMARY_RUN=0, OPENCLAW_BT_TEARSHEET=0). Failure/timeout => None for that variant (logged), continue.
# Before each uncached variant: window_hit(lead=50) or deadline passed => raise SearchInterrupted (finished variants stay cached).
def search_strategy(conn, strategy_id, *, cfg, runner=None, window_hit=None) -> dict
# eligible -> plan -> run_variants -> select; result adds 'strategy_id','base_run_id','n_variants','n_usable','elapsed_s','fingerprint'.
def confirm_and_apply(conn, result: dict, *, dry_run: bool, allow_live: bool, backtest=None, window_hit=None) -> dict
# decision 'candidate' only. Registry status 'approved' and not allow_live => unchanged result with reason 'live_requires_explicit'.
# Refuse when the strategy's primary run is no longer base_run_id ('stale_base_run'). Then ONE deferred-commit run on its own
# connection: run_backtest(conn=c, commit=False, return_metrics=True, strategy_params=candidate, same universe_cap/end_date);
# accept iff metrics['sharpe'] - result['defaults_sharpe'] >= APPLY_MIN_DELTA and trades >= 30; accept => tuned_params.set_params
# on c (actor ACTOR, base_run_id, run_id) then c.commit(); then panel rebuild and chosen-tier reassign as Stage 2's apply does
# (reuse its helpers); reject/exception => c.rollback(), nothing written. -> result + {'applied','new_run_id','confirm_sharpe','apply_reason'}
def record(conn, result) -> int     # exit_search.record(conn, result, stage='param') with params/metrics inside `chosen`
```
Decisions recorded: `applied`, `applied_unjudged`, `applied_verdict_regressed` (set by the CLI as in Stage 2), `confirm_rejected`, `candidate`, `keep_defaults`, `insufficient`, `insufficient_budget`, `interrupted` (superseded=TRUE so it is retried), `error`.

- [ ] **Step 1: failing tests** (fake conn, injected `runner`/`backtest`, tmp cache dir; no processes): worker — with `run_backtest`, `load_strategy_series` and the connection stubbed: rollback is called on success AND on an exception, commit never; the npz round-trips. `run_variants` — cache hit skips the runner; a runner failure yields None and the loop continues; `window_hit` true before variant 3 raises `SearchInterrupted` with variants 1–2 cached; a different fingerprint or base_run_id misses the cache. `plan` — n reduced by budget; `insufficient_budget` under 6; variant 0 is the defaults. `eligible` — each refusal reason. `confirm_and_apply` — accept path: `set_params` then commit on the candidate connection, order asserted; reject (Δ < 0.10) ⇒ rollback, no `set_params`; backtest raising ⇒ rollback, reason recorded; approved without `allow_live` ⇒ no backtest; stale base run ⇒ no backtest; `dry_run` ⇒ nothing. `exit_search.record(stage='param')` supersedes only `stage='param'` rows (SQL params asserted) and the default call is unchanged.
- [ ] **Step 2–4:** FAIL → implement → PASS (`tests/montecarlo/test_param_search_run.py`, `test_param_search.py`, `test_exit_search_apply.py`).
- [ ] **Step 5:** commit.

### Task 4: CLI, queue, unit files

**Files:** Modify `scripts/run_mc_validation.py`; Create `docs/systemd/openclaw-mc-param-search.service`, `docs/systemd/openclaw-mc-param-search.timer` (documented only — do NOT install or enable); Modify `docs/systemd/README.md` (one line); Tests `tests/montecarlo/test_cli.py`.

**Requirements:**
- New exclusive modes `--param-search SID` (repeatable; applies, including to approved strategies = `allow_live=True`) and `--param-search-backlog` (every strategy passing `param_search.eligible` with no non-superseded `stage='param'` row whose `base_run_id` OR `new_run_id` equals its current primary run; applies only to non-approved strategies). `--no-apply`, `--dry-run` (plan only: prints the variants and the budget estimate, runs nothing, writes nothing), `--limit`, `--force-window` behave as for exit search.
- Own lock file `logs/.mc_param_search.lock` (held ⇒ rc 6), so primary-run verdict hooks keep working during a multi-hour search. For the new run's verdict after an apply, acquire the main validation lock with a bounded wait (poll ≤ 10 min); on timeout the decision is `applied_unjudged`.
- Windows: both guarded windows (19:45–21:30Z and 10:45–11:45Z weekdays) via the exit-search helpers; lead 50 min before each variant and before the confirming run; an interruption records `interrupted` (superseded) and exits rc 5.
- Budget: `OPENCLAW_MC_PARAM_VARIANTS` (16), `OPENCLAW_MC_PARAM_BUDGET_MINS` (300); the batch stops starting new strategies when the remaining budget is under one estimated search.
- Summary line: `mc_param_search: strategies=N candidate=N applied=N unjudged=N regressed=N keep_defaults=N insufficient=N interrupted=N ineligible=N errors=N elapsed_s=…`; digest to #botjohn-log through the existing `_post_digest`, naming applied strategies with old → new parameters and Sharpe defaults → winner.
- Unit files: oneshot service `ExecStart=/usr/bin/python3 scripts/run_mc_validation.py --param-search-backlog`, `WorkingDirectory=/root/openclaw`, `Nice=19`, `MemoryMax=5G`, `TimeoutStartSec=21600`, `Environment=PYTHONPATH=src PYTHONHASHSEED=0 NUMEXPR_MAX_THREADS=1`; timer `OnCalendar=Sun *-*-* 00:30:00 America/New_York`, `Persistent=false`. README line says they are not installed.

- [ ] **Step 1–5:** failing tests (stubbed `param_search` functions, fake lock/clock as the existing `env`/`xenv` fixtures do): mode exclusivity; backlog selection; approved strategy in backlog ⇒ `allow_live=False`; explicit ⇒ `True`; interruption ⇒ rc 5 + superseded row; lock held ⇒ rc 6; main-lock wait timeout ⇒ `applied_unjudged`; `--dry-run` writes nothing; summary regex → implement → `tests/montecarlo/test_cli.py` PASS → read-only smoke outside the guarded windows: `nice -n 19 env PYTHONPATH=src python3 scripts/run_mc_validation.py --param-search-backlog --dry-run` (expect 0 eligible today — no strategy declares `PARAM_SPACE`; paste the summary) → commit.

### Task 5: Lint rule, coder prompts, dashboard, one worked example

**Files:** Modify `src/strategies/strategy_lint.py`, `tests/strategies/test_strategy_lint.py`, `src/agent/prompts/subagents/strategycoder.md`, `src/plugins/fundjohn/skills/strategy-coder/SKILL.md`, `src/lib/mc_exit_search_api.js` (+ its test), `src/channels/api/server.js` (Validation section), ONE strategy implementation as the worked example.

**Requirements:**
- Lint WARN kinds (advisory channel, `WARN_KINDS`): `param_space_missing` (class has a non-empty `default_parameters()` literal and no class-level `PARAM_SPACE`); `param_space_unknown_key` (a `PARAM_SPACE` key absent from the `default_parameters()` literal). Tests in `TestWarnRules` (fires / does not fire on clean forms). The fleet-census test must stay green — if it counts warnings by kind, extend its expectations, do not silence the rule.
- `strategycoder.md`: new subsection `### Tunable parameters — PARAM_SPACE` after `### Canonical regime tags — active_in_regimes`: every numeric choice the paper leaves free goes in `default_parameters()` AND is read through `self.parameters[...]` (no module constants for them); `PARAM_SPACE = {name: (low, high) | [choices]}` lists ONLY those, with bounds the paper or common practice supports, the default inside the bounds; values fixed by the paper are not listed; no stop/target/hold knobs (Stage 2 owns exits); 1–6 entries. Mirror it as one bullet under the skill's `### Required class structure`.
- API: `loadExitSearches(dbQuery, days, stage = 'exit')` generalised by stage (SQL parameterised); new `GET /api/mc/param-searches?days=30`; row mapping adds `params` (winner), `defaults_sharpe`, `n_variants`, `p_reality`. Dashboard Validation section: a second table "Parameter search" (Strategy, Decision, Parameters, PBO, P(improve), P(luck), Sharpe defaults → winner, When), escaped like its neighbour. `node --check`.
- Worked example: add `PARAM_SPACE` to `src/strategies/implementations/S24_52wk_high_proximity.py` for the keys of its `default_parameters()` that are genuinely free (read the file; bounds must contain the defaults; do not change any default or logic). Byte-identity of its signals is trivially kept (a class attribute only).

- [ ] **Step 1–5:** failing tests → implement → `PYTHONPATH=src python3 -m pytest tests/strategies/test_strategy_lint.py -q`, `node --test tests/test_mc_exit_search_api.test.js`, `node --check src/channels/api/server.js` → commit.

### Task 6 (controller): final review, merge, first real search

Whole-branch review; one fix wave; merge after the weekday window. First real run (transient unit, off the guarded windows): `--param-search S24_52wk_high_proximity --no-apply` if it is eligible (else report why); verify at the DB; changelog, spec §18 as-built, `/root/CLAUDE.md`, memory. Installing/enabling the timer is the operator's decision.
