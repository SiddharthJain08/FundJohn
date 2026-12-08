# Monte Carlo Stage 1 — Verdict + Gate Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give every strategy a Monte Carlo verdict per regime cell (bootstrap confidence + random-entry luck test), and gate failures: failing cells OFF, strategies with nothing passing → deprecated (Inactive Stack).

**Architecture:** A new `src/montecarlo/` package that reads the primary run's stored trades, rebuilds the same daily series the run of record uses, replays random books through a numpy kernel that mirrors `simulate_trade`, writes verdict rows, and applies the gate through the existing registry / lifecycle / `strategy_regime_params` paths. One CLI drives fleet and single-strategy runs.

**Tech Stack:** Python 3 (numpy, pandas, psycopg2, pyarrow — all already installed; **no new dependencies**), PostgreSQL migration, pytest, Node (dashboard `server.js`, `promotion_service.js`).

**Spec:** `docs/superpowers/specs/2026-12-08-monte-carlo-validation-engine-design.md` (§6, §9, §10 are this plan; §7–§8 get their own plans after the fleet run).

## Global Constraints

- Box is 2 cores / 8 GB / no swap and runs a live book. **Never** load the whole `prices.parquet`; always pass a ticker list (`backtest_panel.load_prices(tickers)` — an EMPTY list reads everything, guard it). Never run the full pytest suite; run only the files named in each task. No heavy compute 19:45–21:30Z on weekdays.
- Tests on this box reach the REAL database (`.env` loads at import). Every test in this plan uses in-memory fixtures or a monkeypatched connection; a test that writes to a real table is a defect. Fixture tickers must be fake (`ZZT1`, `ZZT2` …).
- Master data is append-only. Nothing here deletes rows anywhere; "superseded" is a flag.
- Seeded RNG everywhere: `numpy.random.default_rng(seed)`, seed derived from `zlib.crc32(f"{run_id}:{purpose}".encode())`. Same inputs ⇒ identical verdict.
- Defaults, verbatim from the spec: bootstrap B = 5 000, block floor 5 days; nulls N = 1 000; `mc_q_luck_max` 0.10; `mc_p_pos_min` 0.90; `OPENCLAW_MC_PARITY_TOL` 0.10; `OPENCLAW_MC_MAX_TRADES` 20 000; kill switch `OPENCLAW_MC_GATE=0` = report-only.
- Sharpe is always computed by the engine's own code (`unified_backtest.aggregate_metrics` / `_portfolio_daily_returns`), never re-derived.
- Benchmark sleeves (`benchmark_sleeve=True`: `S_beta_spy`, `S_beta_btc`) are never gated.
- Commit after each task on `main` (production tree): only files of that task, never a half-edited state; message prefix `mc:`; end with the `Co-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>` line. Do not push; do not restart any service.

## Review Focus

1. **Zero-trade / tiny cells** — 73 primary runs have zero trades; a cell with < 5 trades has `sharpe=None`. Expect `insufficient`, no exception, no gate action. (Task 2, Task 6 tests.)
2. **Constant or all-zero daily series** — std = 0 ⇒ Sharpe undefined; bootstrap and nulls must return NaN-safe results and the row is `insufficient`. (Task 3 test.)
3. **Ticker with no bars / entry date outside bars** in a null draw — trade dropped and counted, never a crash or a silent zero-pnl trade. (Task 5 test.)
4. **Parity-failing strategy** — must come out `unverifiable` and produce zero gate actions even when its numbers look terrible. (Task 6 + Task 8 tests.)
5. **Gate re-run idempotence** — running the gate twice writes no second deprecation, no duplicate audit rows, and `OPENCLAW_MC_GATE=0` writes nothing at all. (Task 8 test.)

---

### Task 1: Schema + statistics primitives

**Files:**
- Create: `src/database/migrations/173_strategy_mc_verdicts.sql`
- Create: `src/montecarlo/__init__.py`, `src/montecarlo/stats.py`
- Test: `tests/montecarlo/__init__.py`, `tests/montecarlo/test_stats.py`

**Interfaces — Produces:**
- Tables (all `CREATE TABLE IF NOT EXISTS`, idempotent — johnbot re-applies every migration at start):
  - `strategy_mc_verdicts(id bigserial pk, strategy_id text, run_id uuid, regime text /* LOW_VOL|TRANSITIONING|HIGH_VOL|CRISIS|ALL */, trade_set text /* 'chosen'|'full' */, n_trades int, sharpe float8, ci05 float8, ci95 float8, p_pos float8, p_beat_bench float8, p_timing float8, p_selection float8, p_luck float8, q_luck float8, dsr float8, verdict text CHECK IN ('pass','fail','insufficient','unverifiable','unsupported'), reasons jsonb, config jsonb, superseded boolean default false, computed_at timestamptz default now())`, index `(strategy_id, regime, computed_at desc)`.
  - View `strategy_mc_verdicts_current`: latest non-superseded row per `(strategy_id, regime)`.
  - `strategy_mc_gate_actions(id bigserial pk, strategy_id text, regime text null, action text /* 'cell_off'|'deprecate'|'resurrect' */, verdict_id bigint, detail jsonb, dry_run boolean, created_at timestamptz default now())`.
  - `strategy_mc_searches` exactly as spec §10 (unused until Stage 2).
- `stats.benjamini_hochberg(p: np.ndarray, q: float) -> tuple[np.ndarray, float]` → (q-values aligned to input, critical p = largest p with q-value ≤ q, 0.0 when none). NaN p-values are ignored and return NaN q.
- `stats.q_against_critical(p: float, critical_p: float, q: float) -> float` → `q` if `p <= critical_p` else `1.0` (single-strategy runs, spec §6.4).
- `stats.deflated_sharpe(sharpe_ann: float, n_days: int, skew: float, kurt: float, n_trials: int, trials_sharpe_std: float) -> float` (Bailey–López de Prado; returns probability in [0,1]).
- `stats.politis_white_block(x: np.ndarray, floor: int = 5) -> int`.

- [ ] **Step 1:** Write `tests/montecarlo/test_stats.py`: BH on `[0.001, 0.008, 0.039, 0.041, 0.6]` at q=0.10 → all of the first four have q ≤ 0.10, critical p == 0.041; all-ones → critical 0.0; NaN passthrough. DSR: `n_trials=1` with Sharpe 2.0 over 1000 normal days > 0.95; same Sharpe with `n_trials=350, trials_sharpe_std=1.0` strictly lower. `politis_white_block` on white noise returns the floor; on an AR(1) φ=0.8 series of 2 000 points returns > 5.
- [ ] **Step 2:** `pytest tests/montecarlo/test_stats.py -q` → FAIL (module missing).
- [ ] **Step 3:** Write the migration and `stats.py`.
- [ ] **Step 4:** `pytest tests/montecarlo/test_stats.py -q` → PASS. Apply the migration by hand with psycopg2 against the `.env` URI (pattern: mig 172 was applied by hand); verify `\d`-equivalent SELECT on `information_schema.columns` shows the three tables + view.
- [ ] **Step 5:** Commit.

### Task 2: Series builder + parity

**Files:**
- Create: `src/montecarlo/series.py`
- Test: `tests/montecarlo/test_series.py`

**Interfaces — Consumes:** `backtest.backtest_panel.{load_prices, build_close_lookup, prepare_trades_for_curve, instrument_class_for}`, `backtest.unified_backtest.{_portfolio_daily_returns, aggregate_metrics, aggregate_per_regime, CANONICAL_REGIMES}`, `backtest.universe_shrink.{load_membership, bucket_trades}`; chosen tier = the `tier` of rows `universe_shrink_metrics WHERE run_id=%s AND chosen`; parity verdict table `universe_shrink_parity`; artifact path as `scripts/run_universe_shrink.py::ensure_artifact` resolves it.

**Produces:**
```python
@dataclass
class Row:               # one judged unit
    regime: str          # a CANONICAL_REGIMES value or 'ALL'
    trades: list[dict]   # marks attached
    dates: list          # sorted trading days
    returns: np.ndarray  # equal-weight daily series (engine code)
    sharpe: float | None # aggregate_metrics(trades)['sharpe']
    stored_sharpe: float | None
    parity_ok: bool | None   # None when stored_sharpe is None
    status: str | None       # 'unsupported' | 'insufficient' | None (= judge it)

@dataclass
class StrategySeries:
    strategy_id: str; run_id: str; instrument_class: str
    trade_set: str           # 'chosen' | 'full'
    rows: dict[str, Row]     # keys: 4 regimes + 'ALL'
    bars: dict[str, pd.DataFrame]   # per-ticker OHLC for the kernel
    run_config: dict         # strategy_backtest_runs.config_json

def load_strategy_series(conn, strategy_id: str, *, parity_tol: float = None,
                         prices_loader=None) -> StrategySeries | None   # None = no primary run
def build_rows(trades: list[dict], stored: dict[str, float | None],
               min_trades: int, parity_tol: float) -> dict[str, Row]    # pure, DB-free
```
Rules: `trade_set='chosen'` iff chosen shrink rows exist for the run AND `universe_shrink_parity.parity_ok` is not false; then trades = `bucket_trades(...)[tier]`, stored Sharpe per regime from `universe_shrink_metrics_effective` (regime `TOTAL` → `ALL`). Else full run: stored from `strategy_backtest_regimes` and `total_sharpe`. Cells group by `entry_regime` (not day tags). `status='unsupported'` when the run's `config_json` shows options trades (`methodology` containing `options`) or `intraday_trades > 0`. `status='insufficient'` when `len(trades) < min_trades` (from `activation_assigner.get_activation_min_trades(cur, cls)`, class gate 100 when unset) or `sharpe is None`. `parity_ok = abs(sharpe - stored) <= tol`.

- [ ] **Step 1:** Tests on `build_rows` with synthetic trades on fake tickers carrying `daily_marks`: (a) trades split across two regimes produce two populated rows + `ALL`, `ALL.sharpe == aggregate_metrics(all)['sharpe']`; (b) stored Sharpe off by 0.5 → `parity_ok False`; (c) zero trades → every row `insufficient`, no exception; (d) a cell with 3 trades → `insufficient`; (e) `stored=None` → `parity_ok None`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement. `load_strategy_series` loads prices only for the strategy's own tickers plus nothing else, guards the empty-ticker case, and returns `bars` as `{ticker: DataFrame[open,high,low,close] indexed by date}`.
- [ ] **Step 4:** Run → PASS. Then a read-only smoke against the real DB for `S_beta_spy` and one multi-ticker approved strategy: print each row's `sharpe` vs `stored_sharpe`; both must be `parity_ok`. Paste the output in the task report.
- [ ] **Step 5:** Commit.

### Task 3: Paired stationary bootstrap

**Files:** Create `src/montecarlo/bootstrap.py`; Test `tests/montecarlo/test_bootstrap.py`

**Produces:**
```python
def paired_bootstrap(dates, returns: np.ndarray, bench_dates, bench_returns: np.ndarray, *,
                     n: int = 5000, block_floor: int = 5, seed: int) -> dict
# -> {'ci05','ci95','p_pos','p_beat_bench','block','n_eff'}; values None when undefined
```
Sharpe on a resample = the same annualisation the engine's daily-series Sharpe uses (read it in `aggregate_metrics`; replicate the formula in one vectorised helper `series_sharpe(mat)` and assert in a test that it equals `aggregate_metrics` on a marks fixture to 1e-9). Stationary bootstrap (geometric block lengths, mean = `politis_white_block`), index draws shared by strategy and bench on the strategy's dates; bench value NaN on dates it lacks and bench Sharpe computed over its non-NaN draws; `p_beat_bench=None` when the bench has < 20 overlapping days.

- [ ] **Step 1:** Tests: (a) i.i.d. N(0.001, 0.01) × 1 500 days → `ci05 < true Sharpe < ci95`, `p_pos > 0.95`; (b) zero-mean noise → `0.2 < p_pos < 0.8`; (c) strategy == bench (identical series) → excess is exactly 0 on every draw, so `p_beat_bench == 0.0` (ties count as not beating); bench = strategy minus 5 bp/day → `p_beat_bench > 0.95`; (d) all-zero series → every value None, no warning raised as error; (e) same seed twice → identical dict.
- [ ] **Step 2–4:** Run FAIL → implement (matrix of index draws, chunked so peak memory < 300 MB at B = 5 000 × 3 000 days) → PASS.
- [ ] **Step 5:** Commit.

### Task 4: Replay kernel

**Files:** Create `src/montecarlo/kernel.py`; Test `tests/montecarlo/test_kernel.py`

**Consumes:** `unified_backtest.simulate_trade` (the oracle), its env-driven behaviours (`OPENCLAW_BT_DOUBLE_TOUCH`, gap-fill, fill model `same_close`, slippage, `resolve_cost_model_bps` / `load_ticker_cost_bps`) — read `simulate_trade` and `_per_bar_simulate`'s call site to see exactly which arguments the fleet config (`same_close`, `gap_fill=open`, `double_touch=stop`, `atr_r`) passes.

**Produces:**
```python
class BarStore:                       # built once per strategy from StrategySeries.bars
    def __init__(self, bars: dict[str, pd.DataFrame]): ...
    def index_of(self, ticker: str, date) -> int | None   # None = no bar that day
    def dates(self, ticker: str) -> np.ndarray

def replay(store: BarStore, ticker: list[str], entry_idx: np.ndarray, direction: np.ndarray,
           stop_frac: np.ndarray, target_frac: np.ndarray, max_hold: np.ndarray, *,
           run_config: dict) -> list[dict]
# each dict: ticker, direction, entry_date, entry_price, exit_date, exit_price, exit_reason,
#            pnl_pct, holding_days, daily_marks  — same keys/semantics as simulate_trade output
def geometry_of(trade: dict, max_hold_default: int) -> tuple[float, float, int]
# (stop_frac, target_frac, max_hold) from stored signal_stop/signal_target/entry_price;
# NaN frac = that leg absent
```
Entry price for a replayed trade = the bar the run of record would fill at for that entry index under the recorded fill model. A correct first version may loop per trade over numpy arrays (no pandas inside the loop); vectorise only as far as needed to hit the budget below.

- [ ] **Step 1:** Tests: build a 300-bar random-walk OHLC fixture for 3 fake tickers; for 200 random (ticker, entry, direction, stop, target, hold) tuples assert `replay` equals `simulate_trade` on `exit_date`, `exit_reason`, and `pnl_pct` (1e-9), including a constructed double-touch bar, a gap through the stop, a max-hold exit, and an entry on the last bar. `geometry_of` round-trips a long and a short.
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5:** Real-data parity (read-only), spec §6.5: for 10 approved strategies (include `S_beta_spy`, one L/S book, one > 20 k-trade run), replay each stored trade from its own entry with `geometry_of`; report share of non-hook trades whose exit date+reason match (must be ≥ 99 %) and rebuilt-vs-stored Sharpe gap (≤ 0.05). Report timing: trades/second. If parity is below the bar, stop and report the mismatch classes instead of loosening the test.
- [ ] **Step 6:** Commit.

### Task 5: Random-entry nulls

**Files:** Create `src/montecarlo/nulls.py`; Test `tests/montecarlo/test_nulls.py`

**Consumes:** Task 2 `Row`, Task 4 `BarStore`, `replay`, `geometry_of`; `load_regimes(instrument_class)`.

**Produces:**
```python
def timing_null(row_trades, store, regimes: pd.Series, run_config, *, n: int, seed: int) -> np.ndarray   # n null Sharpes
def selection_null(row_trades, store, run_config, *, n: int, seed: int) -> np.ndarray | None            # None if < 5 distinct tickers
def luck_p(real_sharpe: float, null_sharpes: np.ndarray) -> float      # (1 + #{null >= real}) / (1 + n_valid)
def subsample(trades, max_trades: int, seed: int) -> list[dict]        # stratified by entry_regime × year
def run_nulls(row: Row, store, regimes, run_config, *, n: int, max_trades: int, seed: int) -> dict
# -> {'p_timing','p_selection','p_luck','n_nulls_run','dropped_frac','subsampled': bool}
```
Timing null (spec §6.3, structure-preserving): each distinct real entry date with all its trades moves as one block to a date drawn without replacement from the dates sharing that block's `entry_regime`; tickers, directions, geometry, per-date counts unchanged; a trade whose ticker has no bar on the new date is dropped and counted. Selection null: dates/directions/geometry fixed, ticker drawn from the tickers the strategy traded within ±365 days of that entry. Null Sharpe = `aggregate_metrics(replayed)['sharpe']` (None → excluded from `n_valid`). `p_luck = min(p_i) × (number of nulls run)`, capped at 1. When the row was subsampled, the real Sharpe compared against the nulls is the Sharpe of the **subsample replayed through the kernel**, not the stored one.

- [ ] **Step 1:** Tests on fixtures with a drifting fake market: (a) uniform random entries → over 40 seeds, share with `p_luck ≤ 0.10` is ≤ 0.25; (b) entries placed the day before each ticker's 20 largest up-moves → `p_timing < 0.02`; (c) one ticker with strong drift among 9 flat, strategy trades only it → `p_selection < 0.05`; (d) month-end clustered long-only random names in a rising market → `p_timing > 0.10` (the diversification trap); (e) 3 distinct tickers → `p_selection None`, `n_nulls_run == 1`; (f) a ticker missing bars in half the window → `dropped_frac > 0`, no exception; (g) `subsample` keeps every regime×year stratum non-empty and is seed-stable.
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5:** Commit.

### Task 6: Verdict assembly + persistence

**Files:** Create `src/montecarlo/verdict.py`; Test `tests/montecarlo/test_verdict.py`

**Produces:**
```python
def judge_row(stats: dict, *, q_max: float, p_pos_min: float) -> tuple[str, list[str]]
# stats has status, parity_ok, q_luck, p_pos -> ('pass'|'fail'|'insufficient'|'unverifiable'|'unsupported', reasons)
def judge_strategy(row_verdicts: dict[str, str]) -> str
# pass if any regime cell or 'ALL' passes; fail if >=1 row judged (pass/fail) and none passes; else
# 'unsupported' > 'unverifiable' > 'insufficient' by presence
def compute_strategy(conn, strategy_id: str, *, cfg: dict, bench_series_for) -> dict
# {'strategy_id','run_id','trade_set','rows': {regime: stats}, } ; p-values filled, q_luck NOT yet
def finalize_fleet(results: list[dict], *, approved_ids: set[str], cfg: dict) -> float
# BH over rows of approved strategies (judgeable rows only); fills q_luck + verdict on every result
# (non-approved via q_against_critical); returns critical p
def finalize_single(result: dict, critical_p: float, cfg: dict) -> None
def persist(conn, results: list[dict], *, dry_run: bool) -> list[int]   # verdict ids; supersedes nothing, view picks latest
def load_cfg(conn) -> dict
# pipeline_config keys mc_q_luck_max, mc_p_pos_min, mc_bootstrap_n, mc_null_n, mc_bh_critical_p + env overrides
```
`bench_series_for(instrument_class, regime) -> (dates, returns)` comes from `load_strategy_series` on the class's bench sleeve (`activation_assigner.resolve_bench_sleeve_id`), built once per run and cached. A row whose `parity_ok is False` → `unverifiable`; `parity_ok None` with enough trades is judged (no stored number to disagree with). DSR for `ALL` uses `n_trials` = count of `strategy_registry` rows of the class and the std of approved `total_sharpe`s; stored, never judged.

- [ ] **Step 1:** Tests (pure functions): `judge_row` truth table incl. `q=0.10,p_pos=0.90` → pass (inclusive), `q=0.11` → fail, parity false + terrible stats → `unverifiable`; `judge_strategy`: only `ALL` passes → pass; all four cells fail + ALL fail → fail; all insufficient → insufficient; one unverifiable + rest insufficient → unverifiable. `finalize_fleet`: a candidate's junk p-values do not change approved q-values (compute with and without the candidate, assert equal); `finalize_single` leaves other results untouched. `persist(dry_run=True)` executes no INSERT (mock cursor).
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5:** Commit.

### Task 7: Self-proof

**Files:** Create `src/montecarlo/selfproof.py`; Test `tests/montecarlo/test_selfproof.py`

**Produces:** `run_selfproof(*, seeds: int = 200, cfg: dict) -> dict` → `{'null_pass_rate','clustered_null_pass_rate','planted_pass_rate','ok': bool, 'detail'}` with `ok` iff null ≤ 0.15, clustered null ≤ 0.15, planted ≥ 0.90 (spec §9). Synthetic strategies are generated on a synthetic multi-ticker OHLC market built in-process (no DB, no parquet): ~1 500 days, 40 tickers, common drift + idiosyncratic noise; each synthetic strategy ~400 trades in one regime, judged through the real `bootstrap` + `nulls` + `judge_row` path with q computed by BH within the batch. Planted edge = entries followed by +10 bp/day extra drift on the held name while held.

- [ ] **Step 1:** Test: `run_selfproof(seeds=40, cfg=small_n_cfg)` (bootstrap 500, nulls 200 for speed) returns `ok True`; a deliberately broken judge (monkeypatch `luck_p` to return 0.0) makes `ok False`.
- [ ] **Step 2–4:** FAIL → implement → PASS (test must finish < 120 s; reduce fixture sizes, not thresholds, to get there). If the real thresholds cannot be met honestly, stop and report the measured rates — that is a finding about the test design, not something to tune away.
- [ ] **Step 5:** Commit.

### Task 8: The gate

**Files:**
- Create: `src/montecarlo/gate.py`; Test: `tests/montecarlo/test_gate.py`
- Modify: `src/backtest/activation_assigner.py` (`_judge` / `apply_one`: a cell whose current MC verdict is `fail` is forced ineligible), test in `tests/backtest/test_activation_assigner.py`
- Modify: the Python auto-approval gate and `src/agent/approvals/promotion_service.js` (promotion requires current strategy-level verdict ≠ `fail`); locate the Python gate with `grep -rn "candidates-only" src scripts`.

**Consumes:** `strategy_mc_verdicts_current`; registry-first deprecation exactly as `src/agent/curators/candidate_reaper.js:156` does it (registry `status='deprecated', deprecated_at=NOW()`), then manifest via `strategies/lifecycle.py` `transition(sid, StrategyState.DEPRECATED, actor='system:mc_verdict', reason=…)` under the manifest lock; `benchmark_sleeve` flag from registry `parameters`.

**Produces:**
```python
def plan_actions(conn, results: list[dict]) -> list[dict]
# [{'strategy_id','regime'|None,'action':'cell_off'|'deprecate','verdict_id','detail'}], pure read
def apply_actions(conn, actions: list[dict], *, dry_run: bool) -> dict   # {'cell_off':n,'deprecate':n,'skipped':n}
def mc_failed_cells(conn, strategy_id: str) -> set[str]                  # used by activation_assigner
def strategy_verdict(conn, strategy_id: str) -> str | None               # used by approval gates
def gate_enabled() -> bool                                               # os.environ OPENCLAW_MC_GATE != '0'
def resurrect(conn, strategy_id: str, *, actor: str) -> None
# manifest -> candidate (via ARCHIVED per VALID_TRANSITIONS), registry -> pending_approval,
# verdict rows superseded=true, audit row
```
Rules: only registry-`approved` strategies are deprecated; candidates/pending_approval get no action; sleeves exempt; `deprecate` only when the strategy-level verdict is `fail`; `cell_off` for each `fail` cell of a `pass` strategy (`strategy_regime_params.eligible=false`, `set_by='mc_verdict'`). Already-deprecated / already-off ⇒ no action, no audit row. `gate_enabled()` false ⇒ `apply_actions` behaves as `dry_run=True` and writes nothing, audit included.

- [ ] **Step 1:** Tests with a fake connection/cursor recording SQL: (a) pass strategy with two fail cells → two `cell_off`, no deprecate; (b) fail strategy approved → one `deprecate`, registry UPDATE issued before the manifest transition; (c) fail candidate → no actions; (d) `S_beta_spy` fail → no actions; (e) unverifiable strategy → no actions; (f) second `apply_actions` on the same state → zero writes; (g) `OPENCLAW_MC_GATE=0` → zero writes; (h) activation: a cell that clears the bench but is in `mc_failed_cells` comes out ineligible, and with an empty set the existing activation tests are unchanged.
- [ ] **Step 2–4:** FAIL → implement → PASS; also run `pytest tests/backtest/test_activation_assigner.py -q` and the JS test file(s) covering `promotion_service` (`node --test` on the specific file).
- [ ] **Step 5:** Commit.

### Task 9: CLI, digest, event hook, system check

**Files:**
- Create: `scripts/run_mc_validation.py`; `src/system_checks/checks/mc_verdict_coverage.py`
- Modify: the post-commit hook site in `src/backtest/unified_backtest.py` where `backtest_panel.rebuild` is called after a primary run is committed (add a single-strategy verdict spawn, env `OPENCLAW_MC_ON_PRIMARY_RUN`, default ON, failures logged and swallowed, spawned detached under `systemd-run --scope -p MemoryMax=2G nice -n 19` when available so the backtest process never carries it)
- Test: `tests/montecarlo/test_cli.py`, `tests/system_checks/test_mc_verdict_coverage.py`

**Produces (CLI):** `python3 scripts/run_mc_validation.py (--all | --strategy SID …) [--no-gate] [--dry-run] [--skip-selfproof] [--resurrect SID] [--limit N] [--resume]`
- `--all`: self-proof first (abort rc=3 without gating when `ok` is false) → every strategy with a primary run, serialised, per-strategy `try/except` (an error marks the strategy `unverifiable` with the exception in `reasons`, never aborts the fleet) and `gc.collect()` between strategies → `finalize_fleet` → persist → store `pipeline_config.mc_bh_critical_p` → print the full verdict table → `plan_actions` → print planned actions → `apply_actions` unless `--no-gate`/`--dry-run`/`OPENCLAW_MC_GATE=0` → `activation_assigner --all` then `strategy_weights --rebuild` (same commands the daily cycle uses; grep `trigger=daily_cycle`) → Discord digest to #botjohn-log via the existing webhook helper used by `activation_assigner._notify_botjohn_log`.
- `--resume`: per-strategy results (p-values, before fleet finalisation) are appended to a JSONL checkpoint `logs/mc_fleet_<date>.jsonl` as each strategy finishes; `--resume` reloads entries whose `run_id` still equals the strategy's current primary run and computes only the rest. The verdict table only ever receives finalised rows.
- `--strategy`: no self-proof; `finalize_single` against the stored critical p (if none stored: refuse to gate, print why); gate applies to that strategy only.
- Final summary line (grep-able): `mc_validation: strategies=N pass=N fail=N insufficient=N unverifiable=N unsupported=N cells_off=N deprecated=N gate=on|off critical_p=… elapsed_s=…`.
- System check `mc_verdict_coverage` (tag `strategies`): FAIL when an approved non-sleeve strategy has no current verdict row for its current primary `run_id`; WARN-level before the first fleet run (no `mc_bh_critical_p` row).

- [ ] **Step 1:** Tests: CLI with all compute functions monkeypatched — self-proof `ok False` → rc 3 and `apply_actions` never called; `--no-gate` → `apply_actions` called with `dry_run=True`; one strategy raising → summary shows it `unverifiable`, others processed; summary line format. System check: fake rows → PASS/FAIL cases.
- [ ] **Step 2–4:** FAIL → implement → PASS; `python3 -m system_checks --check mc_verdict_coverage` runs.
- [ ] **Step 5:** Smoke on the real DB, read-only: `python3 scripts/run_mc_validation.py --strategy S_beta_spy --strategy <one approved> --dry-run --no-gate` — paste the table and wall time in the report.
- [ ] **Step 6:** Commit.

### Task 10: API + Strategies page

**Files:** Modify `src/channels/api/server.js` (strategy rows payload + Active/Inactive Stack tables); Test `tests/test_mc_verdict_api.test.js`

**Produces:** each strategy row from the existing strategies endpoint gains `mc: {verdict, q_luck, p_pos, ci05, ci95, computed_at, cells: {REGIME: verdict}}` (null when no verdict), read from `strategy_mc_verdicts_current` in one query. Active Stack: a compact "MC" column — badge `pass` / `fail` / `—` with the `ALL` row's `ci05…ci95` as tooltip, per-cell dots. Inactive Stack: badge "MC fail" when the latest `strategy_mc_gate_actions` row for the strategy is `deprecate`. Follow the existing lifecycle-badge styles at `server.js:4050`; no new colours beyond the existing badge palette.

- [ ] **Step 1:** Test the pure row-mapping helper (extract it as a function) for: no verdict → `mc: null`; mixed cells; deprecated-by-MC flag.
- [ ] **Step 2–4:** FAIL → implement → `node --test tests/test_mc_verdict_api.test.js` PASS; `node --check src/channels/api/server.js`.
- [ ] **Step 5:** Commit. (Visible only after the next johnbot restart — do not restart.)

### Task 11: First fleet run (controller, not a subagent)

- [ ] **Step 1:** Confirm no fleet/compute unit is active (`systemctl list-units 'openclaw-*' --state=activating,running`; `systemctl list-timers` for the next heavy window) and free memory ≥ 3 GB.
- [ ] **Step 2:** Launch as a transient system unit, outside 19:45–21:30Z: `systemd-run --unit mc-fleet-<date> -p MemoryMax=3G -p Nice=19 -p WorkingDirectory=/root/openclaw` running the `.env` launcher pattern (`scratchpad/with_env.py`-style dotenv launcher, never `source .env`) → `scripts/run_mc_validation.py --all`, log `logs/mc_fleet_<date>.log`.
- [ ] **Step 3:** On completion read the summary line, the self-proof rates and the action counts (counters, not the exit code). Verify at the DB: registry statuses, `strategy_regime_params` rows with `set_by='mc_verdict'`, weights row count. Report to the operator: how many pass/fail, which strategies left the book, runtime per strategy.
- [ ] **Step 4:** Update `docs/archive/changelog.md`, the spec's as-built section, `/root/CLAUDE.md` project entry and memory; push; request the johnbot restart from the operator (dashboard + `promotion_service.js`).

---

## Self-review notes

- Spec §6.1–6.7, §9, §10 → Tasks 2, 3, 5, 6, 4, 8, 9, 7, 1/10. §6.7 research-lane verdict = Task 9's primary-run hook (the approval backtest commits a primary run). §7–§8 deliberately out of this plan.
- Not built here: `strategy_mc_searches` is created but unused; dashboard "Validation" tab rename is Stage 2.
