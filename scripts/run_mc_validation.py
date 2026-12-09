#!/usr/bin/env python3
"""Monte Carlo validation engine, Stage 1: CLI entry point.

  run_mc_validation.py (--all | --strategy SID ...) [--no-gate] [--dry-run]
                       [--skip-selfproof [--gate-without-selfproof]]
                       [--selfproof-seeds N] [--limit N] [--resume]
                       [--force-window] [--allow-mass-deprecate]
                       [--gate-mode {cells_only,full}]
  run_mc_validation.py --resurrect SID --actor operator:<name>
  run_mc_validation.py (--exit-search SID ... | --exit-search-backlog)
                       [--no-apply] [--dry-run] [--limit N] [--force-window]
  run_mc_validation.py (--param-search SID ... | --param-search-backlog)
                       [--no-apply] [--dry-run] [--limit N] [--force-window]
  run_mc_validation.py --param-revert SID --actor operator:<name> [--force-window]

--param-revert (Stage 3): one deferred-commit backtest of SID with the coded
            defaults (strategy_params={}); on success the tuned row is emptied
            (n_trials kept) in the SAME transaction as the new primary run;
            then panel rebuild / reassign / verdict as an apply; row
            stage='param' decision `reverted`. No tuned row ⇒ rc 0, nothing
            run. Same windows (rc 5) and own lock (rc 6) as --param-search.

--param-search / --param-search-backlog (Stage 3): per strategy —
            param_search.eligible (else `ineligible`, no row) → search_strategy
            (variant backtests in capped worker processes, cached) → a
            `candidate` gets ONE deferred-commit confirming run
            (param_search.confirm_and_apply) → applied ⇒ the new primary run's
            verdict through the single-strategy path, under the MAIN
            validation lock taken with a bounded wait (MAIN_LOCK_WAIT_S, 10
            min; timeout ⇒ `applied_unjudged`) and released right after →
            a strategy_mc_searches row (stage='param'). Explicit
            --param-search may apply to approved strategies and then needs
            --actor operator:<name> (argparse error otherwise, unless
            --no-apply / --dry-run; written as mc_param_search:<actor>); a
            budget-truncated selection is never applied (candidate,
            truncated_review_only); an applied run whose verdict could not
            run gets the detached primary-run hook; the backlog
            (approved / pending_approval non-sleeve strategies whose current
            primary run has no live param row as base_run_id or new_run_id)
            applies to non-approved strategies only (an approved candidate is
            recorded `candidate`, live_requires_explicit). Own lock
            logs/.mc_param_search.lock (held ⇒ rc=6), so primary-run verdict
            hooks keep running during a multi-hour search. Windows: both
            exit-search windows, 50-min lead before each strategy, each
            variant and the confirming run; an interruption is recorded
            `interrupted` (superseded) ⇒ rc=5 — also when another backtest
            process (unified_backtest / mc_param_variant / rebacktest_runner /
            refresh_backtests_resumable) keeps the box busy > 10 min before a
            variant or the confirm. Run as a capped transient unit. Budget:
            OPENCLAW_MC_PARAM_VARIANTS (16) per search,
            OPENCLAW_MC_PARAM_BUDGET_MINS (300) = ONE wall clock for the
            batch (passed as the search deadline): no further strategy starts
            once the remaining budget is under one estimated search
            ((variants + 1) × est minutes per run); a search the deadline cuts
            short (`budget_truncated` / `insufficient_budget`) is recorded and
            ends the batch with rc=0. Digest only when a strategy was searched
            or rc≠0. No usable stored critical
            p ⇒ no confirm (`no_critical_p`, superseded). --dry-run runs only
            eligible + plan (prints the variants and the estimate; no
            backtest, no row, no digest). Summary `mc_param_search: …`,
            digest `[MC param]` to #botjohn-log.

--exit-search / --exit-search-backlog (Stage 2): per strategy — eligible
            (registry approved, not a sleeve, enforced MC verdict pass; else
            counted `ineligible`, no row) → exit_search.search_strategy (stored
            trades in currently eligible cells replayed under every stop/target
            scale pair of exit_search.VARIANTS) → a `candidate`
            gets ONE deferred-commit confirming backtest
            (exit_search.confirm_and_apply) → applied ⇒ the new
            primary run's verdict through the single-strategy path → a
            strategy_mc_searches row (stage='exit'; older rows superseded).
            A gated optimum on the grid edge is `candidate_at_edge`: recorded,
            never confirmed and never applied by ANY command (explicit
            --exit-search included) — the operator must widen the grid or set
            the scale by hand (strategies.eligibility_manager set_params
            stop_scale/target_scale). No usable stored critical p ⇒ no confirm
            (`no_critical_p`). A confirm is accepted only when its Sharpe
            beats the baseline by ≥ exit_search.CONFIRM_MIN_DELTA (0.10) on
            ≥ 30 trades (chosen-tier: and the full-universe canonical run is
            not below the base run's stored total Sharpe). A new run whose
            verdict is computed but not `pass` stays applied (no auto-revert)
            as `applied_verdict_regressed` (`regressed=N`, named in the
            digest); a verdict failure after the commit ⇒ `applied_unjudged`.
            Windows (exit-search modes only): the weekday 19:45–21:30Z compute
            window AND the weekday 10:45–11:45Z options-aggregates refresh;
            leads: 30 min before each search, 60 before the first confirming
            run (80 for chosen-tier strategies, two runs), 45 before the
            chosen-tier canonical run; a hit ⇒ rc=5 (--force-window bypasses).
            The gate on the difference series is a White reality check
            (p_reality <= 0.05; recorded `dsr` = 1 − p_reality).
            Rows that must not stop the backlog from offering the strategy
            again are recorded superseded=TRUE: a window hit, no_critical_p,
            coupling_gate_off, a confirm `error`, any non-applied error row.
            --no-apply records without confirming: its `candidate` row is
            NEVER applied later by the backlog (which skips a run with a live
            row) — only an explicit `--exit-search SID`, which always
            re-searches (even when a live row exists for the run) and may
            apply. --dry-run writes nothing.
            Backlog = approved non-sleeve strategies whose current primary run
            has no live exit row (base_run_id or new_run_id). Same lock (rc=6)
            as --all. An error is recorded (decision='error') and never aborts
            the batch. The confirming backtest runs IN this process: it is
            bounded only by the cgroup the CLI runs in.

--all       self-proof preflight (rc=3 when not ok, nothing gated) → every
            strategy with a primary run that is registry approved /
            pending_approval or manifest candidate / staging, one at a time
            (an exception marks that strategy `unverifiable`) → finalize_fleet
            (BH family = registry-approved non-sleeve strategies) → persist +
            pipeline_config.mc_bh_critical_p → table → plan → apply → (only
            when the gate applied ≥ 1 action) activation_assigner --all +
            strategy_weights --rebuild (trigger=mc_verdict; rc=4 on failure)
            → digest to #botjohn-log.
            DEGENERATE run (empty BH family or zero rejections): verdict rows
            are kept as superseded evidence (judgeable rows `unverifiable`
            no_critical_p), the critical p is NOT stored, nothing is gated,
            rc=7. Mass-deprecation interlock: planned deprecations above
            pipeline_config.mc_max_deprecate_share (default 0.50) of the
            approved non-sleeve strategies judged pass/fail in this run ⇒
            nothing applied, verdicts persisted current but NOT enforced,
            critical p stored, rc=8 — unless --allow-mass-deprecate.
--strategy  no self-proof; finalize_single against the stored critical p. No
            usable stored critical p (missing / non-numeric / ≤ 0) ⇒ nothing
            to judge: exits 0 before computing (--dry-run still computes and
            prints p-values). An id not in strategy_registry ⇒ rc=2 (exit 0
            with one line when spawned by the primary-run hook, --from-hook).

Enforcement: every persisted row's config carries `enforced`. True only when
the run really applies the gate (--all reaching apply with the gate on, or a
gating --strategy run); --no-gate, OPENCLAW_MC_GATE=0, skip-selfproof without
override, the window stop before the gate and the rc=8 interlock persist
CURRENT rows with enforced=false (visible on the dashboard; activation and
promotion ignore them).
--dry-run   compute and print; writes NOTHING (no rows, no critical p, no
            checkpoint, no gate, no activation, no digest).
--no-gate   persist verdicts + critical p, plan and print actions, apply
            nothing; digest marked gate=off. OPENCLAW_MC_GATE=0 is the same
            for the gate. --skip-selfproof on --all implies the same unless
            --gate-without-selfproof.
--resume    reuse checkpointed per-strategy results (logs/mc_fleet_<date>.jsonl,
            newest file) whose run_id is still the strategy's primary run.
--limit N   compute at most N strategies this invocation (checkpointed); when
            strategies remain, stop before finalisation (rerun with --resume).

A compute error never overwrites a strategy's current verdict rows of the
same run (reported as `error (kept previous verdict)`).

Concurrency: a non-blocking flock on logs/.mc_validation.lock; --all exits
rc=6 when it is held, --strategy exits 0 (the primary-run hook fires dozens
of times during a fleet re-gate; no queueing).
Compute window (weekdays 19:45–21:30Z, --force-window bypasses): --all checks
before every strategy with a 20-minute lead and stops (rc=5, --resume
continues); it re-checks (no lead) before the gate and before the follow-ups
(rc=5, verdicts persisted, the rest not run). --strategy (incl. the hook
child) exits 0 without computing inside the window (20-minute lead).

Gate mode (operator ruling 2026-12-08): pipeline_config.mc_gate_mode, or
--gate-mode for one run (the flag wins). `cells_only` (DEFAULT — also for a
missing / unreadable / unknown value): failing strategies are NOT deprecated,
their failing regime cells are switched off instead (the rc=8 interlock can
then never trip). `full`: failing strategies are deprecated as before. The
mode applies to --all and --strategy (so to the primary-run hook child); it
is not part of the checkpoint fingerprint (--resume works across modes).

Exit codes: 0 ok · 1 error · 2 usage / unknown strategy · 3 self-proof failed ·
4 activation / weights follow-up failed · 5 compute window · 6 lock held
(--all) · 7 degenerate fleet run · 8 mass-deprecation interlock.
"""
from __future__ import annotations

import argparse
import fcntl
import gc
import json
import math
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT / "src"), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from montecarlo import exit_search, gate, param_search, selfproof, verdict  # noqa: E402

LOG_DIR = ROOT / "logs"
LOCK_PATH = LOG_DIR / ".mc_validation.lock"
CRITICAL_KEY = "mc_bh_critical_p"
TRIGGER = "mc_verdict"
REGIMES = ("LOW_VOL", "TRANSITIONING", "HIGH_VOL", "CRISIS", "ALL")
FP_KEYS = ("n_null", "n_bootstrap", "max_trades", "parity_tol", "block_floor")
TARGET_STATUSES = ("approved", "pending_approval")
TARGET_STATES = ("candidate", "staging")
RC_OK, RC_ERR, RC_USAGE, RC_SELFPROOF, RC_FOLLOWUP, RC_WINDOW, RC_LOCKED = 0, 1, 2, 3, 4, 5, 6
RC_DEGENERATE, RC_MASS_DEPRECATE = 7, 8
WINDOW_LEAD_MIN = 20
EXIT_SEARCH_LEAD_MIN = 30      # exit search: before each search (confirm leads live in exit_search)
EXIT_COUNT_KEYS = ("candidate", "at_edge", "applied", "unjudged", "regressed", "keep_baseline",
                   "insufficient", "unsupported",
                   "ineligible", "errors")
KEPT_LABEL = "error (kept previous verdict)"
PARAM_LOCK_NAME = ".mc_param_search.lock"
PARAM_LEAD_MIN = param_search.WINDOW_LEAD_MIN   # 50: before each strategy / variant / confirm
PARAM_COUNT_KEYS = ("candidate", "applied", "unjudged", "regressed", "keep_defaults",
                    "insufficient", "interrupted", "ineligible", "errors")
PARAM_VARIANTS_ENV, PARAM_BUDGET_ENV = "OPENCLAW_MC_PARAM_VARIANTS", "OPENCLAW_MC_PARAM_BUDGET_MINS"
PARAM_VARIANTS_DEFAULT, PARAM_BUDGET_DEFAULT = 16, 300
MAIN_LOCK_WAIT_S, MAIN_LOCK_POLL_S = 600.0, 10.0
PARAM_COOLDOWN_ENV, PARAM_COOLDOWN_DEFAULT = "OPENCLAW_MC_PARAM_COOLDOWN_DAYS", 90

_SQL_EXIT_SEARCHES = """
SELECT strategy_id, base_run_id::text, new_run_id::text
  FROM strategy_mc_searches
 WHERE stage = 'exit' AND NOT superseded
"""

_SQL_PARAM_SEARCHES = """
SELECT strategy_id, base_run_id::text, new_run_id::text
  FROM strategy_mc_searches
 WHERE stage = 'param' AND NOT superseded
"""

_SQL_PRIMARY = """
SELECT p.strategy_id, p.run_id, r.status,
       lower(coalesce(r.parameters ->> 'benchmark_sleeve', 'false')) = 'true' AS sleeve
  FROM (SELECT DISTINCT ON (strategy_id) strategy_id, run_id::text AS run_id
          FROM strategy_backtest_runs
         WHERE primary_window
         ORDER BY strategy_id, run_at DESC) p
  LEFT JOIN strategy_registry r ON r.id = p.strategy_id
"""


def _log(msg: str) -> None:
    print(f"[mc_validation] {msg}", flush=True)


# ── seams (monkeypatched in tests) ──────────────────────────────────────────
def _connect():
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except Exception:
        pass
    import psycopg2
    return psycopg2.connect(os.environ["POSTGRES_URI"])


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _manifest_states() -> dict:
    try:
        m = json.loads(Path(gate._manifest_path()).read_text())
        return {sid: str((e or {}).get("state") or "").lower()
                for sid, e in (m.get("strategies") or {}).items()}
    except Exception as e:
        _log(f"manifest unreadable ({e}); candidates/staging not added")
        return {}


def _primary_rows(conn) -> list:
    """[{'sid','run_id','status','sleeve'}] for every strategy with a primary run."""
    cur = conn.cursor()
    try:
        cur.execute(_SQL_PRIMARY)
        return [{"sid": s, "run_id": r, "status": st, "sleeve": bool(sl)}
                for s, r, st, sl in cur.fetchall()]
    finally:
        cur.close()


def _registered_ids(conn, sids: list) -> set:
    """Ids of `sids` present in strategy_registry (any status)."""
    cur = conn.cursor()
    try:
        cur.execute("SELECT id FROM strategy_registry WHERE id = ANY(%s)", (list(sids),))
        return {r[0] for r in cur.fetchall()}
    finally:
        cur.close()


def _current_verdict_run_ids(conn, sid: str) -> set:
    """run_ids of the strategy's CURRENT verdict rows (empty = none)."""
    cur = conn.cursor()
    try:
        cur.execute("SELECT DISTINCT run_id::text FROM strategy_mc_verdicts_current "
                    "WHERE strategy_id = %s", (sid,))
        return {r[0] for r in cur.fetchall() if r[0] is not None}
    finally:
        cur.close()


def _exit_search_rows(conn) -> list:
    """[(sid, base_run_id, new_run_id)] of every live (non-superseded) exit search."""
    cur = conn.cursor()
    try:
        cur.execute(_SQL_EXIT_SEARCHES)
        return [tuple(r) for r in cur.fetchall()]
    finally:
        cur.close()


def _param_search_rows(conn) -> list:
    """[(sid, base_run_id, new_run_id)] of every live (non-superseded) param search."""
    cur = conn.cursor()
    try:
        cur.execute(_SQL_PARAM_SEARCHES)
        return [tuple(r) for r in cur.fetchall()]
    finally:
        cur.close()


def _tuned_set_at(conn) -> dict:
    """{sid: set_at} of every tuned row (emptied rows included)."""
    cur = conn.cursor()
    try:
        cur.execute("SELECT strategy_id, set_at FROM strategy_tuned_params")
        return {r[0]: r[1] for r in cur.fetchall()}
    finally:
        cur.close()


def _cooldown_days() -> float:
    try:
        v = float(os.environ.get(PARAM_COOLDOWN_ENV) or PARAM_COOLDOWN_DEFAULT)
        return v if v >= 0 else float(PARAM_COOLDOWN_DEFAULT)
    except (TypeError, ValueError):
        return float(PARAM_COOLDOWN_DEFAULT)


def _sleep(s: float) -> None:
    time.sleep(s)


def _store_critical_p(conn, critical: float) -> None:
    cur = conn.cursor()
    try:
        cur.execute(
            """INSERT INTO pipeline_config (key, value, description, updated_at)
               VALUES (%s, %s, %s, NOW())
               ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()""",
            (CRITICAL_KEY, repr(float(critical)),
             "Monte Carlo BH critical p of the last fleet run (scripts/run_mc_validation.py "
             "--all); single-strategy verdicts are judged against it."))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


def _post_digest(summary: str, lines: list) -> None:
    """#botjohn-log via activation_assigner's webhook helper (never raises)."""
    try:
        from backtest.activation_assigner import _notify_botjohn_log
        _notify_botjohn_log(summary, [], False, extra_lines=list(lines))
    except Exception as e:
        _log(f"digest skipped ({e})")


def _run_followups(runner=subprocess.run) -> tuple:
    """activation_assigner --all then strategy_weights --rebuild, the daily
    cycle's own argv (execution.activation_apply) with trigger=mc_verdict.
    Weights are skipped when the assigner fails. -> (rc_assigner, rc_weights|None)."""
    from execution import activation_apply as aa

    def _retag(argv):
        return [f"--trigger={TRIGGER}" if a.startswith("--trigger=") else a for a in argv]

    env = dict(os.environ)
    pp = [str(ROOT), str(ROOT / "src")] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
    env["PYTHONPATH"] = os.pathsep.join(pp)
    rc_a = aa._run(_retag(aa.ASSIGNER_ARGV), env, "activation_assigner", runner=runner)
    if rc_a != 0:
        _log("activation_assigner failed — weights rebuild SKIPPED")
        return rc_a, None
    w_env = dict(env, OPENCLAW_AUTO_DEMOTE="0")
    rc_w = aa._run(_retag(aa.WEIGHTS_ARGV), w_env, "strategy_weights --rebuild", runner=runner)
    return rc_a, rc_w


# ── helpers ─────────────────────────────────────────────────────────────────
def in_compute_window(now: datetime, lead_minutes: int = 0) -> bool:
    """Weekdays 19:45–21:30Z (the live compute/execute window); lead_minutes
    starts it earlier (20 ⇒ from 19:25Z)."""
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return 19 * 60 + 45 - int(lead_minutes) <= hm < 21 * 60 + 30


def in_options_refresh_window(now: datetime, lead_minutes: int = 0) -> bool:
    """Weekdays 10:45–11:45Z (the 11:05Z options-aggregates refresh, OOM-prone
    with a co-tenant); lead_minutes starts it earlier. Exit-search modes only."""
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return 10 * 60 + 45 - int(lead_minutes) <= hm < 11 * 60 + 45


def in_exit_search_window(now: datetime, lead_minutes: int = 0) -> bool:
    return (in_compute_window(now, lead_minutes)
            or in_options_refresh_window(now, lead_minutes))


def acquire_lock(path: Path = None):
    """Open file handle holding an exclusive non-blocking flock, or None."""
    path = Path(path or LOCK_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        fh.close()
        return None
    return fh


def select_targets(rows: list, manifest_states: dict) -> list:
    """Ruling 4: primary run AND (registry approved/pending_approval OR
    manifest candidate/staging). Sorted by strategy id."""
    out = [r for r in rows if r.get("status") in TARGET_STATUSES
           or manifest_states.get(r["sid"]) in TARGET_STATES]
    return sorted(out, key=lambda r: r["sid"])


def approved_ids_of(rows: list) -> set:
    return {r["sid"] for r in rows if r.get("status") == "approved" and not r.get("sleeve")}


def normalise(result: dict) -> dict:
    """The checkpoint encoding (NaN → None, numpy → python, tuples → lists),
    applied to every fresh result so fresh and resumed results are identical."""
    return json.loads(json.dumps(verdict._jsonable(result)))


def error_result(sid: str, run_id, exc: BaseException, cfg: dict) -> dict:
    msg = f"{type(exc).__name__}: {exc}"[:500]
    rows = {}
    for rg in REGIMES:
        st = verdict._row_stats(rg, "unverifiable", 0)
        st["reasons"] = {"precedence": "compute_error", "error": msg}
        rows[rg] = st
    return {"strategy_id": sid, "run_id": run_id, "trade_set": None,
            "instrument_class": None, "rows": rows, "compute_error": msg,
            "config": verdict._config_blob(cfg, None)}


def cfg_fingerprint(cfg: dict) -> dict:
    return verdict._jsonable({k: cfg.get(k) for k in FP_KEYS})


def checkpoint_path(resume: bool, now: datetime) -> Path:
    if resume:
        existing = sorted(LOG_DIR.glob("mc_fleet_*.jsonl"))
        if existing:
            return existing[-1]
    return LOG_DIR / f"mc_fleet_{now.date().isoformat()}.jsonl"


def checkpoint_append(path: Path, result: dict, cfg: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:
        fh.write(json.dumps({"strategy_id": result["strategy_id"],
                             "run_id": result.get("run_id"),
                             "fp": cfg_fingerprint(cfg),
                             "result": result}) + "\n")


def checkpoint_load(path: Path, cfg: dict) -> dict:
    """{sid: result} — last entry per strategy, same cfg fingerprint only."""
    out = {}
    if not path or not Path(path).exists():
        return out
    fp = cfg_fingerprint(cfg)
    with open(path) as fh:
        for line in fh:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("fp") == fp and isinstance(e.get("result"), dict):
                out[e["strategy_id"]] = e["result"]
    return out


def compute_one(conn, sid: str, run_id, cfg: dict, bench) -> dict:
    try:
        res = verdict.compute_strategy(conn, sid, cfg=cfg, bench_series_for=bench)
    except Exception as e:  # noqa: BLE001 — a strategy error never aborts the fleet
        _log(f"{sid}: compute failed ({type(e).__name__}: {e}) → unverifiable")
        try:
            conn.rollback()
        except Exception:
            pass
        return error_result(sid, run_id, e, cfg), False
    return normalise(res), True


def split_kept_errors(conn, results: list) -> tuple:
    """F7: an error result is not persisted when the strategy already has
    current verdict rows of the same run_id. -> (to_persist, kept_sids)."""
    keep, kept = [], []
    for r in results:
        if r.get("compute_error") and r.get("run_id") is not None:
            try:
                cur_runs = _current_verdict_run_ids(conn, r["strategy_id"])
            except Exception as e:     # can't tell ⇒ keep what is there
                _log(f"{r['strategy_id']}: current verdict lookup failed ({e}); "
                     f"error result not persisted")
                try:
                    conn.rollback()
                except Exception:
                    pass
                cur_runs = {str(r["run_id"])}
            if str(r["run_id"]) in cur_runs:
                r["kept_previous"] = True
                kept.append(r["strategy_id"])
                continue
        keep.append(r)
    return keep, kept


def split_stale(conn, results: list) -> tuple:
    """Residual F6: results whose run_id is no longer the strategy's current
    primary run (gate._primary_run_id; a lookup error counts as stale) are
    persisted enforced=False. -> (fresh, stale)."""
    fresh, stale = [], []
    for r in results:
        try:
            cur_rid = gate._primary_run_id(conn, r["strategy_id"])
        except Exception as e:
            _log(f"{r['strategy_id']}: primary-run lookup failed ({e}); treated as stale")
            try:
                conn.rollback()
            except Exception:
                pass
            cur_rid = None
        ok = r.get("run_id") is not None and cur_rid is not None and str(r["run_id"]) == cur_rid
        (fresh if ok else stale).append(r)
    return fresh, stale


def persist_enforced(conn, results: list, enforced: bool) -> None:
    """Enforcement is per strategy: stale results are always non-enforced."""
    fresh, stale = split_stale(conn, results) if enforced else (results, [])
    verdict.persist(conn, fresh, dry_run=False, enforced=enforced)
    if stale:
        _log(f"stale results persisted NOT enforced: {', '.join(r['strategy_id'] for r in stale)}")
        verdict.persist(conn, stale, dry_run=False, enforced=False)


def deprecate_share(actions: list, results: list, approved: set) -> tuple:
    """(n_deprecate, denominator): the denominator is the approved non-sleeve
    strategies of this run whose strategy-level verdict is pass or fail."""
    n_dep = sum(1 for a in actions if a.get("action") == "deprecate")
    den = sum(1 for r in results if r["strategy_id"] in approved
              and r.get("verdict") in ("pass", "fail"))
    return n_dep, den


# ── output ──────────────────────────────────────────────────────────────────
def _f(x, fmt):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return "—"
    return format(v, fmt) if math.isfinite(v) else "—"


def _why(st: dict) -> str:
    rs = st.get("reasons") or {}
    bits = []
    if rs.get("error"):
        bits.append(rs["error"])
    elif rs.get("precedence") not in (None, "judged"):
        bits.append(str(rs["precedence"]))
    if rs.get("judge"):
        bits.append("; ".join(map(str, rs["judge"])))
    if rs.get("note"):
        bits.append(str(rs["note"]))
    return ("  (" + " | ".join(bits) + ")") if bits else ""


def format_table(results: list, labels: dict, finalised: bool) -> str:
    lines = []
    for r in results:
        sid = r["strategy_id"]
        sv = r.get("verdict") if finalised else "n/a (no critical p)"
        if r.get("kept_previous"):
            sv = KEPT_LABEL
        rid = str(r.get("run_id") or "—")[:8]
        lines.append(f"{sid} [{labels.get(sid, '?')}] run={rid} verdict={sv}")
        for rg in REGIMES:
            st = (r.get("rows") or {}).get(rg)
            if st is None:
                continue
            q = _f(st.get("q_luck"), ".4f") if finalised else "n/a"
            v = st.get("verdict") if finalised else "n/a"
            lines.append(
                f"    {rg:<13} n={int(st.get('n_trades') or 0):>6} "
                f"sharpe={_f(st.get('sharpe'), '>6.2f')} p_luck={_f(st.get('p_luck'), '.4f')} "
                f"q_luck={q} p_pos={_f(st.get('p_pos'), '.3f')} "
                f"p_beat={_f(st.get('p_beat_bench'), '.3f')} -> {v}{_why(st)}")
    return "\n".join(lines)


def format_actions(actions: list) -> str:
    if not actions:
        return "planned actions: none"
    out = [f"planned actions: {len(actions)}"]
    for a in actions:
        out.append(f"    {a['action']:<9} {a['strategy_id']} {a.get('regime') or ''}".rstrip())
    return "\n".join(out)


def summary_line(results: list, *, counts: dict, gate_on: bool, critical, elapsed: float,
                 gate_mode: str, stale: int = 0, kept: int = 0) -> str:
    n = {v: 0 for v in verdict.VERDICTS}
    for r in results:
        if r.get("verdict") in n:
            n[r["verdict"]] += 1
    cp = "none" if critical is None else f"{float(critical):.6g}"
    return (f"mc_validation: strategies={len(results)} pass={n['pass']} fail={n['fail']} "
            f"insufficient={n['insufficient']} unverifiable={n['unverifiable']} "
            f"unsupported={n['unsupported']} cells_off={int(counts.get('cell_off', 0))} "
            f"deprecated={int(counts.get('deprecate', 0))} "
            f"manifest_errors={len(counts.get('manifest_errors') or [])} "
            f"stale={int(stale)} errors_kept={int(kept)} gate={'on' if gate_on else 'off'} "
            f"gate_mode={gate_mode} critical_p={cp} elapsed_s={elapsed:.1f}")


def _selfproof_lines(sp: dict) -> list:
    fx = (sp.get("detail") or {}).get("fixture") or {}
    facts = ", ".join(f"{k}={fx[k]}" for k in sorted(fx))
    return [f"selfproof: ok={bool(sp.get('ok'))} null={_f(sp.get('null_pass_rate'), '.3f')} "
            f"clustered_null={_f(sp.get('clustered_null_pass_rate'), '.3f')} "
            f"planted={_f(sp.get('planted_pass_rate'), '.3f')} "
            f"seeds={(sp.get('detail') or {}).get('seeds')} "
            f"elapsed_s={(sp.get('detail') or {}).get('elapsed_s')}",
            f"selfproof fixture: {facts}"]


def _capped(names: list, cap: int) -> str:
    return ", ".join(names[:cap]) + (f" … +{len(names) - cap} more" if len(names) > cap else "")


def _gate_mode_line(gate_mode: str) -> str:
    if gate_mode == "full":
        return "gate_mode=full (failing strategies are deprecated)"
    return "gate_mode=cells_only (no deprecation: failing strategies lose their failing cells only)"


def _digest_lines(results, actions, sp_lines, extra, counts=None, gate_mode=None) -> list:
    """Most important first: the Discord helper clips the post at 1900 chars,
    so manifest errors, follow-up failures and deprecations lead; long name
    lists are capped."""
    counts = counts or {}
    lines = [f"MANIFEST ERROR {e['strategy_id']}: {e['error']}"
             for e in counts.get("manifest_errors") or []]
    lines += [f"AUDIT ERROR {e['strategy_id']}: {e['error']}"
              for e in counts.get("audit_errors") or []]
    lines += list(extra)
    if gate_mode:
        lines.append(_gate_mode_line(gate_mode))
    deps = [a["strategy_id"] for a in actions if a.get("action") == "deprecate"]
    offs = [f"{a['strategy_id']} {a.get('regime')}" for a in actions if a.get("action") == "cell_off"]
    if actions:
        lines.append(f"actions: deprecate={len(deps)} cell_off={len(offs)}")
    if deps:
        lines.append("deprecated: " + ", ".join(deps))
    n = {v: 0 for v in verdict.VERDICTS}
    for r in results:
        if r.get("verdict") in n:
            n[r["verdict"]] += 1
    if results:
        lines.append("verdicts: " + " ".join(f"{k}={v}" for k, v in n.items()))
    lines.extend(sp_lines[:1])
    if offs:
        lines.append("cells off: " + _capped(offs, 10))
    fails = [r["strategy_id"] for r in results if r.get("verdict") == "fail"]
    if fails:
        lines.append("fail: " + _capped(fails, 15))
    lines.extend(sp_lines[1:])
    return lines


# ── gate + follow-ups (shared by both modes) ────────────────────────────────
def resolve_gate_mode(conn, args) -> str:
    """--gate-mode wins; else pipeline_config.mc_gate_mode (gate.load_gate_mode,
    cells_only when missing / unreadable / unknown). Not in cfg, so never in
    cfg_fingerprint or the persisted verdict config."""
    if getattr(args, "gate_mode", None):
        mode, src = gate.normalise_gate_mode(args.gate_mode), "--gate-mode"
    else:
        mode, src = gate.load_gate_mode(conn), f"pipeline_config.{gate.GATE_MODE_KEY}"
    _log(f"gate_mode={mode} (from {src})")
    return mode


def gate_step(conn, results: list, *, dry_run: bool, no_gate: bool, gate_mode: str,
              stale: list = None, actions: list = None) -> tuple:
    if actions is None:
        actions = gate.plan_actions(conn, results, stale=stale, mode=gate_mode)
    print(format_actions(actions), flush=True)
    really = not dry_run and not no_gate and gate.gate_enabled()
    counts = gate.apply_actions(conn, actions, dry_run=not really)
    for e in counts.get("manifest_errors") or []:
        print(f"MANIFEST ERROR {e['strategy_id']}: {e['error']}", flush=True)
    for e in counts.get("audit_errors") or []:
        print(f"AUDIT ERROR {e['strategy_id']}: {e['error']}", flush=True)
    return actions, counts, really


def _applied(counts: dict) -> int:
    return int(counts.get("cell_off", 0)) + int(counts.get("deprecate", 0))


def _window_hit(args, lead: int = 0) -> bool:
    return not args.force_window and in_compute_window(_now_utc(), lead_minutes=lead)


def _exit_window_hit(args, lead: int = 0) -> bool:
    return not args.force_window and in_exit_search_window(_now_utc(), lead_minutes=lead)


EXIT_WINDOWS = "weekday 19:45–21:30Z compute / 10:45–11:45Z options-refresh windows"


# ── modes ───────────────────────────────────────────────────────────────────
def run_all(args) -> int:
    t0 = time.monotonic()
    now = _now_utc()
    if _window_hit(args, WINDOW_LEAD_MIN):
        _log("refusing to start inside the weekday 19:45–21:30Z compute window "
             f"({WINDOW_LEAD_MIN}-min lead; use --force-window to override)")
        return RC_WINDOW
    lock = acquire_lock()
    if lock is None:
        _log(f"another MC validation holds {LOCK_PATH}; refusing (rc={RC_LOCKED})")
        return RC_LOCKED
    conn = _connect()
    try:
        cfg = verdict.load_cfg(conn)
        gate_mode = resolve_gate_mode(conn, args)
        sp_lines = ["selfproof: skipped (--skip-selfproof)"]
        if not args.skip_selfproof:
            sp = selfproof.run_selfproof(seeds=int(args.selfproof_seeds), cfg=cfg)
            sp_lines = _selfproof_lines(sp)
            for ln in sp_lines:
                print(ln, flush=True)
            if not sp.get("ok"):
                _log("self-proof FAILED — no verdicts computed, nothing gated")
                line = summary_line([], counts={}, gate_on=False, critical=None,
                                    elapsed=time.monotonic() - t0, gate_mode=gate_mode)
                print(line, flush=True)
                if not args.dry_run:
                    _post_digest("[MC] ABORTED — self-proof failed. " + line, sp_lines)
                return RC_SELFPROOF
        else:
            print(sp_lines[0], flush=True)
        no_gate = bool(args.no_gate)
        gate_note = []
        if args.skip_selfproof and not args.gate_without_selfproof:
            no_gate = True
            gate_note = ["gate=off (selfproof skipped)"]
            _log("--skip-selfproof without --gate-without-selfproof: gate OFF")

        rows = _primary_rows(conn)
        targets = select_targets(rows, _manifest_states())
        approved = approved_ids_of(rows)
        labels = {r["sid"]: (r.get("status") or "unregistered") + (" sleeve" if r.get("sleeve") else "")
                  for r in rows}
        ck = checkpoint_path(args.resume, now)
        cached = checkpoint_load(ck, cfg) if args.resume else {}
        _log(f"targets={len(targets)} approved_family={len(approved)} "
             f"checkpoint={ck}{' (resume: %d cached)' % len(cached) if args.resume else ''}")

        bench = verdict.make_bench_series_for(conn)
        results, computed = [], 0
        for i, t in enumerate(targets):
            sid = t["sid"]
            hit = cached.get(sid)
            if hit is not None and hit.get("run_id") == t["run_id"]:
                results.append(hit)
                continue
            if args.limit is not None and computed >= int(args.limit):
                left = len(targets) - i
                _log(f"--limit {args.limit} reached: {left} strategies not computed; "
                     f"no finalisation — rerun with --resume")
                return RC_OK
            if _window_hit(args, WINDOW_LEAD_MIN):
                _log(f"compute window ({WINDOW_LEAD_MIN}-min lead) reached before {sid}: "
                     f"stopping cleanly; {len(targets) - i} strategies not computed, "
                     f"results so far are in {ck} — rerun with --resume to continue")
                return RC_WINDOW
            ts = time.monotonic()
            res, ok = compute_one(conn, sid, t["run_id"], cfg, bench)
            if ok and not args.dry_run:
                checkpoint_append(ck, res, cfg)
            results.append(res)
            computed += 1
            _log(f"{sid}: computed in {time.monotonic() - ts:.1f}s ({i + 1}/{len(targets)})")
            del res
            gc.collect()

        fam_n = verdict.bh_family_size(results, approved_ids=approved)
        critical = verdict.finalize_fleet(results, approved_ids=approved, cfg=cfg)
        to_persist, kept = split_kept_errors(conn, results) if not args.dry_run else (results, [])
        print(format_table(results, labels, finalised=True), flush=True)

        def _finish(rc, counts, really, actions, extra, stale_n, crit_shown, tag="[MC] "):
            line = summary_line(results, counts=counts, gate_on=really, critical=crit_shown,
                                elapsed=time.monotonic() - t0, gate_mode=gate_mode,
                                stale=stale_n, kept=len(kept))
            print(line, flush=True)
            if not args.dry_run:
                _post_digest(tag + line, _digest_lines(results, actions, sp_lines,
                                                       extra, counts, gate_mode=gate_mode))
            return rc

        # F1 — degenerate fleet run: nothing stored as current, nothing gated
        if not verdict.usable_critical_p(critical):
            msg = f"DEGENERATE: no rejections in a family of {fam_n}"
            _log(msg + " — critical p NOT stored, verdicts kept as superseded "
                 "evidence, gate NOT applied, no follow-ups")
            if not args.dry_run:
                verdict.persist(conn, to_persist, dry_run=False, superseded=True)
            print(msg, flush=True)
            return _finish(RC_DEGENERATE, {}, False, [], [msg] + gate_note, 0, critical,
                           tag="[MC] DEGENERATE — ")

        # F1 — mass-deprecation interlock (planned on the un-persisted results)
        stale: list = []
        planned = gate.plan_actions(conn, results, stale=stale, mode=gate_mode)
        n_dep, den = deprecate_share(planned, results, approved)
        share_max = float(cfg.get("max_deprecate_share", 0.50))
        if (n_dep and n_dep > share_max * den and not args.allow_mass_deprecate
                and not no_gate and gate.gate_enabled()):
            deps = [a["strategy_id"] for a in planned if a.get("action") == "deprecate"]
            msg = (f"MASS-DEPRECATION INTERLOCK: {n_dep} planned deprecations > "
                   f"{share_max:.2f} of {den} judged approved strategies — NOTHING applied, "
                   f"verdicts persisted NOT enforced (rerun with --allow-mass-deprecate to apply)")
            _log(msg)
            print(format_actions(planned), flush=True)
            if not args.dry_run:
                verdict.persist(conn, to_persist, dry_run=False, enforced=False)
                _store_critical_p(conn, critical)
            extra = [msg, "planned deprecations: " + ", ".join(deps)] + gate_note
            for ln in extra[1:]:
                print(ln, flush=True)
            return _finish(RC_MASS_DEPRECATE, {}, False, [], extra, len(stale), critical,
                           tag="[MC] INTERLOCK — ")

        # F2 — re-check the window before the gate (decided before persisting:
        # rows of a run that does not gate are written enforced=false)
        if _window_hit(args):
            msg = ("compute window reached before the gate: verdicts (NOT enforced) + critical p "
                   "persisted, gate and follow-ups NOT run — rerun with --resume to apply the gate")
            _log(msg)
            if not args.dry_run:
                verdict.persist(conn, to_persist, dry_run=False, enforced=False)
                _store_critical_p(conn, critical)
            print(format_actions(planned), flush=True)
            extra = [msg, f"planned (NOT applied): {len(planned)} actions"] + gate_note
            return _finish(RC_WINDOW, {}, False, [], extra, len(stale), critical)

        if not args.dry_run:
            persist_enforced(conn, to_persist, not no_gate and gate.gate_enabled())
            _store_critical_p(conn, critical)

        stale = []
        actions, counts, really = gate_step(conn, results, dry_run=args.dry_run,
                                            no_gate=no_gate, gate_mode=gate_mode, stale=stale)
        rc, extra = RC_OK, list(gate_note)
        if stale:
            extra.append(f"stale={len(stale)}: " + _capped(stale, 10))
        if really and _applied(counts) > 0:
            if _window_hit(args):
                msg = ("compute window reached before the follow-ups: gate applied, "
                       "activation_assigner + strategy_weights NOT run — the daily cycle's "
                       "activation and weights steps pick the changes up")
                _log(msg)
                extra.append(msg)
                rc = RC_WINDOW
            else:
                rc_a, rc_w = _run_followups()
                extra.append(f"activation_assigner rc={rc_a} strategy_weights rc="
                             f"{'skipped' if rc_w is None else rc_w}")
                if rc_a != 0 or (rc_w or 0) != 0:
                    extra.append("FOLLOW-UP FAILED — eligibility/weights may be stale")
                    rc = RC_FOLLOWUP
            for ln in extra:
                print(ln, flush=True)
        return _finish(rc, counts, really, actions, extra, len(stale), critical)
    finally:
        try:
            conn.close()
        except Exception:
            pass
        lock.close()


def single_verdicts(conn, sids: list, *, args, cfg: dict, gate_mode: str) -> dict:
    """The single-strategy verdict path (no lock taken here): compute →
    finalize_single against the stored critical p → persist → gate. Without
    a usable critical p the p-values are only printed (dry run)."""
    critical = cfg.get("bh_critical_p")
    usable = verdict.usable_critical_p(critical)
    rows = {r["sid"]: r for r in _primary_rows(conn)}
    labels = {sid: (r.get("status") or "unregistered") + (" sleeve" if r.get("sleeve") else "")
              for sid, r in rows.items()}
    bench = verdict.make_bench_series_for(conn)
    results = []
    for sid in sids:
        res, _ = compute_one(conn, sid, (rows.get(sid) or {}).get("run_id"), cfg, bench)
        results.append(res)
        gc.collect()
    counts, really, actions, kept, stale = {}, False, [], [], []
    if not usable:
        _log(f"no usable stored {CRITICAL_KEY}: printing p-values only (dry run)")
        print(format_table(results, labels, finalised=False), flush=True)
        critical = None
    else:
        for r in results:
            verdict.finalize_single(r, float(critical), cfg)
        if not args.dry_run:
            to_persist, kept = split_kept_errors(conn, results)
            persist_enforced(conn, to_persist, not args.no_gate and gate.gate_enabled())
        print(format_table(results, labels, finalised=True), flush=True)
        actions, counts, really = gate_step(conn, results, dry_run=args.dry_run,
                                            no_gate=args.no_gate, gate_mode=gate_mode,
                                            stale=stale)
    return {"results": results, "counts": counts, "really": really, "actions": actions,
            "kept": kept, "stale": stale, "critical": critical}


def run_strategies(args) -> int:
    t0 = time.monotonic()
    if _window_hit(args, WINDOW_LEAD_MIN):
        _log(f"inside the weekday 19:45–21:30Z compute window ({WINDOW_LEAD_MIN}-min lead): "
             f"not computing {', '.join(args.strategy)}; exiting 0")
        return RC_OK
    lock = acquire_lock()
    if lock is None:
        _log(f"another MC validation holds {LOCK_PATH}; exiting 0 (no queueing)")
        return RC_OK
    conn = _connect()
    try:
        sids = list(dict.fromkeys(args.strategy))
        known = _registered_ids(conn, sids)
        unknown = [s for s in sids if s not in known]
        if unknown:
            if args.from_hook:
                _log(f"not in strategy_registry: {', '.join(unknown)} (primary-run hook) — "
                     f"nothing computed; exiting 0")
                return RC_OK
            _log(f"not in strategy_registry: {', '.join(unknown)} — nothing computed (rc=2)")
            return RC_USAGE
        cfg = verdict.load_cfg(conn)
        gate_mode = resolve_gate_mode(conn, args)
        critical = cfg.get("bh_critical_p")
        usable = verdict.usable_critical_p(critical)
        if not usable and not args.dry_run:
            _log(f"no usable stored {CRITICAL_KEY} ({critical!r}: missing / non-numeric / <= 0) "
                 f"— refusing to judge/gate single strategies; run --all first")
            print(summary_line([], counts={}, gate_on=False, critical=None,
                               elapsed=time.monotonic() - t0, gate_mode=gate_mode), flush=True)
            return RC_OK
        v = single_verdicts(conn, sids, args=args, cfg=cfg, gate_mode=gate_mode)
        results, counts, really, actions = v["results"], v["counts"], v["really"], v["actions"]
        kept, stale, critical = v["kept"], v["stale"], v["critical"]
        line = summary_line(results, counts=counts, gate_on=really, critical=critical,
                            elapsed=time.monotonic() - t0, gate_mode=gate_mode,
                            stale=len(stale), kept=len(kept))
        print(line, flush=True)
        if really and (_applied(counts) > 0 or counts.get("manifest_errors")):
            _post_digest("[MC single] " + line,
                         _digest_lines(results, actions, [], [], counts, gate_mode=gate_mode))
        return RC_OK
    finally:
        try:
            conn.close()
        except Exception:
            pass
        lock.close()


def exit_backlog(primary_rows: list, search_rows: list) -> list:
    """Approved non-sleeve strategies whose CURRENT primary run has no live
    exit-search row (as base run, or as the run an applied search created).
    MC-verdict eligibility is checked per strategy afterwards."""
    done = {}
    for sid, base, new in search_rows:
        done.setdefault(sid, set()).update(x for x in (base, new) if x)
    return sorted(r["sid"] for r in primary_rows
                  if r.get("status") == "approved" and not r.get("sleeve") and r.get("run_id")
                  and str(r["run_id"]) not in done.get(r["sid"], set()))


def exit_summary_line(counts: dict, n: int, elapsed: float) -> str:
    return ("mc_exit_search: strategies=%d " % n
            + " ".join(f"{k}={int(counts.get(k, 0))}" for k in EXIT_COUNT_KEYS)
            + f" elapsed_s={elapsed:.1f}")


def _exit_line(res: dict) -> str:
    c = res.get("candidate") or {}
    bits = [f"{res['strategy_id']}: decision={res.get('decision')}",
            f"n={res.get('n_trades')}", f"pbo={_f(res.get('pbo'), '.3f')}",
            f"p_improve={_f(res.get('p_improve'), '.3f')}",
            f"p_reality={_f(res.get('p_reality'), '.4f')}",
            f"km={_f(res.get('kernel_match'), '.3f')}",
            f"sharpe {_f(res.get('baseline_sharpe'), '.3f')}->{_f(res.get('candidate_sharpe'), '.3f')}"]
    if c:
        bits.append(f"stop x{c.get('stop_scale')} target x{c.get('target_scale')}")
    if res.get("composed"):
        bits.append("composed=" + json.dumps(res["composed"], sort_keys=True))
    if res.get("confirm_sharpe") is not None or res.get("confirm_baseline") is not None:
        bits.append(f"confirm {_f(res.get('confirm_baseline'), '.3f')}->"
                    f"{_f(res.get('confirm_sharpe'), '.3f')}")
    if res.get("apply_reason"):
        bits.append(f"apply={res['apply_reason']}")
    if res.get("reasons"):
        bits.append("(" + "; ".join(map(str, res["reasons"])) + ")")
    return " ".join(bits)


def _judge_new_run(conn, res: dict, *, args, cfg: dict, gate_mode: str) -> None:
    """Verdict of the run an applied search committed, through the
    single-strategy path. A failure (raise, or a compute error result) after
    the commit leaves the change applied but unjudged: decision
    `applied_unjudged`. A verdict that is computed but not `pass` leaves it
    applied (no auto-revert) as `applied_verdict_regressed`."""
    try:
        v = single_verdicts(conn, [res["strategy_id"]], args=args, cfg=cfg, gate_mode=gate_mode)
        r0 = (v["results"] or [{}])[0]
        if r0.get("compute_error") or v["critical"] is None:
            raise RuntimeError(r0.get("compute_error") or "no usable critical p")
        res["new_run_verdict"] = r0.get("verdict")
        if res["new_run_verdict"] != "pass":
            res["decision"] = "applied_verdict_regressed"
    except Exception as e:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:
            pass
        res["new_run_verdict"] = f"error: {type(e).__name__}: {e}"[:300]
        res["decision"] = "applied_unjudged"
    res.setdefault("reasons", []).append(f"new_run_verdict={res['new_run_verdict']}")


def run_exit_search(args) -> int:
    """Stage 2 exit search: eligible → search → (candidate) confirm + apply →
    record → (applied) verdict of the new primary run. --no-apply records
    the search only; --dry-run writes nothing at all."""
    t0 = time.monotonic()
    counts = {k: 0 for k in EXIT_COUNT_KEYS}
    if _exit_window_hit(args, EXIT_SEARCH_LEAD_MIN):
        _log(f"refusing to start inside the {EXIT_WINDOWS} "
             f"({EXIT_SEARCH_LEAD_MIN}-min lead; use --force-window to override)")
        print(exit_summary_line(counts, 0, time.monotonic() - t0), flush=True)
        return RC_WINDOW
    lock = acquire_lock()
    if lock is None:
        _log(f"another MC validation holds {LOCK_PATH}; refusing (rc={RC_LOCKED})")
        return RC_LOCKED
    conn = _connect()
    rc, done, lines, hit_lead = RC_OK, 0, [], []
    try:
        cfg = verdict.load_cfg(conn)
        gate_mode = resolve_gate_mode(conn, args)
        if args.exit_search_backlog:
            sids = exit_backlog(_primary_rows(conn), _exit_search_rows(conn))
            _log(f"backlog: {len(sids)} approved strategies without an exit search "
                 f"for their current primary run")
        else:
            sids = list(dict.fromkeys(args.exit_search))
        searched = 0
        for sid in sids:
            try:
                ok, why = exit_search.eligible(conn, sid)
            except Exception as e:  # noqa: BLE001
                try:
                    conn.rollback()
                except Exception:
                    pass
                ok, why = False, f"eligibility lookup failed ({type(e).__name__}: {e})"
            if not ok:
                counts["ineligible"] += 1
                done += 1
                print(f"{sid}: ineligible ({why})", flush=True)
                continue
            if args.limit is not None and searched >= int(args.limit):
                _log(f"--limit {args.limit} reached; remaining strategies not searched")
                break
            if _exit_window_hit(args, EXIT_SEARCH_LEAD_MIN):
                _log(f"{EXIT_WINDOWS} ({EXIT_SEARCH_LEAD_MIN}-min lead) reached before "
                     f"{sid}: stopping")
                rc = RC_WINDOW
                break
            ts = time.monotonic()
            searched += 1
            res = None
            try:
                res = exit_search.search_strategy(conn, sid, cfg=cfg)
                dec = res.get("decision")
                if dec == "candidate":
                    counts["candidate"] += 1
                    if args.dry_run:
                        res = exit_search.confirm_and_apply(conn, res, dry_run=True)
                    elif not args.no_apply:
                        if not verdict.usable_critical_p(cfg.get("bh_critical_p")):
                            # no way to judge the run an apply would create
                            res.update(decision="confirm_rejected", apply_reason="no_critical_p",
                                       superseded=True, applied=False)
                        else:
                            def _confirm_hit(lead):
                                hit = _exit_window_hit(args, lead)
                                if hit:
                                    hit_lead.append(lead)
                                return hit
                            res = exit_search.confirm_and_apply(
                                conn, res, dry_run=False, window_hit=_confirm_hit)
                            if res.get("apply_reason") == "window":
                                res["superseded"] = True
                                rc = RC_WINDOW
                            elif (res.get("decision") == "error"
                                  or res.get("apply_reason") == "coupling_gate_off"):
                                res["superseded"] = True   # never blocks the backlog
                elif dec == "candidate_at_edge":
                    counts["at_edge"] += 1
                dec = res.get("decision")
                if dec == "applied":
                    _judge_new_run(conn, res, args=args, cfg=cfg, gate_mode=gate_mode)
                    dec = res["decision"]
                if dec == "applied":
                    counts["applied"] += 1
                elif dec == "applied_unjudged":
                    counts["unjudged"] += 1
                elif dec == "applied_verdict_regressed":
                    counts["regressed"] += 1
                elif dec == "error":
                    counts["errors"] += 1
                elif dec in counts and dec not in ("candidate",):
                    counts[dec] += 1
                if not args.dry_run:
                    exit_search.record(conn, res)
            except Exception as e:  # noqa: BLE001 — one strategy never aborts the batch
                msg = f"{type(e).__name__}: {e}"[:500]
                _log(f"{sid}: exit search failed ({msg})")
                try:
                    conn.rollback()
                except Exception:
                    pass
                counts["errors"] += 1
                err = {"strategy_id": sid, "decision": "error", "reasons": [msg]}
                if res:          # keep what is known (an apply may already be committed)
                    err.update({k: res.get(k) for k in ("base_run_id", "new_run_id", "applied",
                                                         "candidate", "regimes", "composed",
                                                         "superseded")})
                    err["reasons"] = list(res.get("reasons") or []) + [msg]
                if not err.get("applied"):
                    err["superseded"] = True      # a non-applied error never blocks the backlog
                res = err
                if not args.dry_run:
                    try:
                        exit_search.record(conn, res)
                    except Exception as e2:  # noqa: BLE001
                        _log(f"{sid}: error row not recorded ({e2})")
                        try:
                            conn.rollback()
                        except Exception:
                            pass
            done += 1
            ln = _exit_line(res)
            lines.append(ln)
            print(ln + f" [{time.monotonic() - ts:.1f}s]", flush=True)
            gc.collect()
            if rc == RC_WINDOW:
                lead_s = f"{hit_lead[-1]}-min lead" if hit_lead else "lead unknown"
                _log(f"{EXIT_WINDOWS} ({lead_s}) reached at the confirming "
                     f"backtest of {sid}: stopping (row recorded superseded)")
                break
        line = exit_summary_line(counts, done, time.monotonic() - t0)
        print(line, flush=True)
        if not args.dry_run and done:
            unjudged = [l.split(":", 1)[0] for l in lines if "decision=applied_unjudged" in l]
            regressed = [l.split(":", 1)[0] for l in lines
                         if "decision=applied_verdict_regressed" in l]
            head = ([f"UNJUDGED (applied, new run has no verdict): {', '.join(unjudged)}"]
                    if unjudged else [])
            head += ([f"REGRESSED (applied, new run's MC verdict is not pass): "
                      f"{', '.join(regressed)}"] if regressed else [])
            applied = [l for l in lines if "decision=applied" in l]
            others = [l for l in lines if "decision=applied" not in l]
            _post_digest("[MC exit] " + line, head + applied + others)
        return rc
    finally:
        try:
            conn.close()
        except Exception:
            pass
        lock.close()


def param_backlog(primary_rows: list, search_rows: list) -> list:
    """Approved / pending_approval non-sleeve strategies whose CURRENT primary
    run has no live param-search row (as base run, or as the run an applied
    search created). param_search.eligible is checked per strategy afterwards."""
    done = {}
    for sid, base, new in search_rows:
        done.setdefault(sid, set()).update(x for x in (base, new) if x)
    return sorted(r["sid"] for r in primary_rows
                  if r.get("status") in TARGET_STATUSES and not r.get("sleeve")
                  and r.get("run_id") and str(r["run_id"]) not in done.get(r["sid"], set()))


def param_summary_line(counts: dict, n: int, elapsed: float) -> str:
    return ("mc_param_search: strategies=%d " % n
            + " ".join(f"{k}={int(counts.get(k, 0))}" for k in PARAM_COUNT_KEYS)
            + f" elapsed_s={elapsed:.1f}")


def _canon_params(d) -> str:
    return json.dumps(d, sort_keys=True, default=str) if d is not None else "-"


def _param_sharpes(res: dict) -> str:
    """The engine Sharpes the accept test uses (defaults engine → confirm,
    winner variant engine), else the selection Sharpes."""
    inc = res.get("baseline") == "incumbent" and res.get("baseline_engine_sharpe") is not None
    de = res.get("baseline_engine_sharpe") if inc else res.get("defaults_engine_sharpe")
    if de is not None:
        s = f"sharpe[engine] {'incumbent' if inc else 'defaults'} {_f(de, '.3f')}"
        if res.get("confirm_sharpe") is not None:
            s += f"->confirm {_f(res.get('confirm_sharpe'), '.3f')}"
        return s + f" winner {_f(res.get('candidate_engine_sharpe'), '.3f')}"
    return (f"sharpe defaults {_f(res.get('defaults_sharpe'), '.3f')}->winner "
            f"{_f(res.get('candidate_sharpe'), '.3f')}")


def _param_line(res: dict) -> str:
    bits = [f"{res['strategy_id']}: decision={res.get('decision')}",
            f"variants={res.get('n_usable')}/{res.get('n_variants')}",
            f"pbo={_f(res.get('pbo'), '.3f')}",
            f"p_improve={_f(res.get('p_improve'), '.3f')}",
            f"p_reality={_f(res.get('p_reality'), '.4f')}",
            _param_sharpes(res)]
    if res.get("candidate"):
        old = res.get("params_before") or res.get("defaults")
        new = "defaults" if res.get("reverted_to_defaults") else _canon_params(res["candidate"])
        bits.append(f"params {_canon_params(old)} -> {new}")
    if res.get("confirm_sharpe") is not None:
        # the confirm re-runs the winning variant on the same data vintage: a
        # reproduction check, NOT an independent validation
        bits.append(f"confirm=reproduction confirm_n={res.get('confirm_n_trades')}")
    if res.get("apply_reason"):
        bits.append(f"apply={res['apply_reason']}")
    if res.get("reasons"):
        bits.append("(" + "; ".join(map(str, res["reasons"])) + ")")
    return " ".join(bits)


def _env_int(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name) or default)
        return v if v > 0 else default
    except (TypeError, ValueError):
        return default


def _acquire_main_lock_bounded(wait_s: float = None, poll_s: float = None):
    """The main validation lock, polled until wait_s elapses (None = timeout)."""
    wait_s = MAIN_LOCK_WAIT_S if wait_s is None else wait_s
    poll_s = MAIN_LOCK_POLL_S if poll_s is None else poll_s
    deadline = time.monotonic() + float(wait_s)
    while True:
        fh = acquire_lock(LOCK_PATH)
        if fh is not None:
            return fh
        if time.monotonic() >= deadline:
            return None
        _sleep(max(0.0, min(float(poll_s), deadline - time.monotonic())))


def _judge_param_run(conn, res: dict, *, args, cfg: dict, gate_mode: str) -> None:
    """Verdict of the applied run, under the MAIN validation lock (bounded
    wait, released right after). Lock timeout ⇒ `applied_unjudged`."""
    main_lock = _acquire_main_lock_bounded()
    if main_lock is None:
        res["new_run_verdict"] = (f"error: main validation lock {LOCK_PATH} busy "
                                  f"> {MAIN_LOCK_WAIT_S:.0f}s")
        res["decision"] = "applied_unjudged"
        res.setdefault("reasons", []).append(f"new_run_verdict={res['new_run_verdict']}")
        return
    try:
        _judge_new_run(conn, res, args=args, cfg=cfg, gate_mode=gate_mode)
    finally:
        main_lock.close()


def _count_param(counts: dict, dec) -> None:
    key = {"applied": "applied", "applied_unjudged": "unjudged",
           "applied_verdict_regressed": "regressed", "keep_defaults": "keep_defaults",
           "confirm_rejected": "keep_defaults", "insufficient": "insufficient",
           "insufficient_budget": "insufficient", "interrupted": "interrupted",
           "ineligible": "ineligible", "error": "errors"}.get(dec)
    if key:
        counts[key] += 1
    return key


def _param_dry_run(conn, sid: str, *, n_variants: int, budget_mins: int, counts: dict) -> str:
    p = param_search.plan(conn, sid, n_variants=n_variants, budget_mins=budget_mins)
    est_search = (len(p["variants"]) + 1) * float(p["est_minutes_per_run"])
    print(f"{sid}: plan base_run={p['base_run_id']} n_planned={p['n_planned']} "
          f"est_min_per_run={p['est_minutes_per_run']:g} est_search_min={est_search:g} "
          f"universe_cap={p['universe_cap']} end_date={p['end_date']} "
          f"decision={p['decision'] or 'search'}"
          + (" (" + "; ".join(map(str, p["reasons"])) + ")" if p["reasons"] else ""),
          flush=True)
    for i, v in enumerate(p["variants"]):
        print(f"  v{i:02d} {_canon_params(v)}", flush=True)
    if p["decision"] == "insufficient_budget":
        counts["insufficient"] += 1
    return p["decision"] or "planned"


def run_param_search(args) -> int:
    """Stage 3 signal-parameter search: eligible → search (variant backtests,
    capped workers) → (candidate) confirm + apply → record → (applied) verdict
    of the new primary run under the main lock. Own lock (rc=6), windows
    (rc=5), batch budget. --no-apply records the search only; --dry-run plans
    only (no backtest, no row, no digest)."""
    t0 = time.monotonic()
    counts = {k: 0 for k in PARAM_COUNT_KEYS}
    if _exit_window_hit(args, PARAM_LEAD_MIN):
        _log(f"refusing to start inside the {EXIT_WINDOWS} "
             f"({PARAM_LEAD_MIN}-min lead; use --force-window to override)")
        print(param_summary_line(counts, 0, time.monotonic() - t0), flush=True)
        return RC_WINDOW
    lock_path = LOG_DIR / PARAM_LOCK_NAME
    lock = acquire_lock(lock_path)
    if lock is None:
        _log(f"another param search holds {lock_path}; refusing (rc={RC_LOCKED})")
        return RC_LOCKED
    conn = _connect()
    rc, done, lines, hit_lead = RC_OK, 0, [], []
    try:
        n_variants = _env_int(PARAM_VARIANTS_ENV, PARAM_VARIANTS_DEFAULT)
        budget_mins = _env_int(PARAM_BUDGET_ENV, PARAM_BUDGET_DEFAULT)
        cfg = verdict.load_cfg(conn)
        gate_mode = resolve_gate_mode(conn, args)
        backlog = bool(args.param_search_backlog)
        if backlog:
            sids = param_backlog(_primary_rows(conn), _param_search_rows(conn))
            _log(f"backlog: {len(sids)} strategies without a param search for their "
                 f"current primary run")
        else:
            sids = list(dict.fromkeys(args.param_search))
        actor = None if backlog else args.actor
        allow_live = (not backlog) and bool(actor)
        cooling = {}
        if backlog:
            cd = _cooldown_days()
            try:
                now = _now_utc()
                for k, at in _tuned_set_at(conn).items():
                    if at is None:
                        continue
                    at = at if getattr(at, "tzinfo", None) else at.replace(tzinfo=timezone.utc)
                    age = (now - at).total_seconds() / 86400.0
                    if age < cd:
                        cooling[k] = age
            except Exception as e:  # noqa: BLE001
                try:
                    conn.rollback()
                except Exception:
                    pass
                _log(f"tuned-row cooldown lookup failed ({type(e).__name__}: {e}); "
                     f"refusing the backlog (rc={RC_ERR})")
                return RC_ERR
            if cooling:
                _log(f"cooldown {cd:g} d ({PARAM_COOLDOWN_ENV}): {len(cooling)} strategies "
                     f"with a tuned row set inside it are skipped")
        _log(f"budget {budget_mins} min, {n_variants} variants per search, "
             f"allow_live={allow_live}")
        scfg = {"n_variants": n_variants, "budget_mins": budget_mins,
                "deadline": t0 + budget_mins * 60.0}      # one wall clock for the batch

        def _hit(lead):
            h = _exit_window_hit(args, lead)
            if h:
                hit_lead.append(lead)
            return h

        searched = 0
        for sid in sids:
            if sid in cooling:
                counts["ineligible"] += 1
                done += 1
                print(f"{sid}: ineligible (cooldown: tuned row set {cooling[sid]:.1f} d ago "
                      f"< {_cooldown_days():g} d)", flush=True)
                continue
            try:
                ok, why = param_search.eligible(conn, sid)
            except Exception as e:  # noqa: BLE001
                try:
                    conn.rollback()
                except Exception:
                    pass
                ok, why = False, f"eligibility lookup failed ({type(e).__name__}: {e})"
            if not ok:
                counts["ineligible"] += 1
                done += 1
                print(f"{sid}: ineligible ({why})", flush=True)
                continue
            if args.limit is not None and searched >= int(args.limit):
                _log(f"--limit {args.limit} reached; remaining strategies not searched")
                break
            if args.dry_run:
                searched += 1
                done += 1
                try:
                    _param_dry_run(conn, sid, n_variants=n_variants, budget_mins=budget_mins,
                                   counts=counts)
                except Exception as e:  # noqa: BLE001
                    counts["errors"] += 1
                    print(f"{sid}: plan failed ({type(e).__name__}: {e})", flush=True)
                continue
            if _exit_window_hit(args, PARAM_LEAD_MIN):
                _log(f"{EXIT_WINDOWS} ({PARAM_LEAD_MIN}-min lead) reached before {sid}: "
                     f"stopping")
                rc = RC_WINDOW
                break
            try:
                p = param_search.plan(conn, sid, n_variants=n_variants, budget_mins=budget_mins)
                est_search = ((len(p["variants"]) + 1) * float(p["est_minutes_per_run"])
                              if p["variants"] else 0.0)
            except Exception as e:  # noqa: BLE001 — search_strategy reports it as an error
                est_search = 0.0
                _log(f"{sid}: budget estimate unavailable ({type(e).__name__}: {e})")
            remaining = budget_mins - (time.monotonic() - t0) / 60.0
            if searched and remaining < est_search:
                _log(f"budget: {remaining:.0f} min left < one estimated search "
                     f"({est_search:.0f} min) before {sid}: stopping")
                break
            ts = time.monotonic()
            searched += 1
            res, counted, budget_stop = None, None, False
            try:
                res = param_search.search_strategy(conn, sid, cfg=scfg, window_hit=_hit)
                if res.get("decision") == "candidate":
                    counts["candidate"] += 1
                    if not args.no_apply:
                        if not verdict.usable_critical_p(cfg.get("bh_critical_p")):
                            res.update(decision="confirm_rejected", apply_reason="no_critical_p",
                                       superseded=True, applied=False)
                        else:
                            res = param_search.confirm_and_apply(
                                conn, res, dry_run=False, allow_live=allow_live,
                                window_hit=_hit, actor=actor)
                dec = res.get("decision")
                if dec == "applied":
                    _judge_param_run(conn, res, args=args, cfg=cfg, gate_mode=gate_mode)
                    dec = res["decision"]
                    if dec == "applied_unjudged":
                        _spawn_unjudged(res)
                counted = _count_param(counts, dec)
                if dec == "interrupted":          # window hits only (budget stops never are)
                    res["superseded"] = True
                    rc = RC_WINDOW
                budget_stop = any("budget_truncated" in str(r) for r in res.get("reasons") or [])
                if dec != "ineligible":
                    param_search.record(conn, res)
            except Exception as e:  # noqa: BLE001 — one strategy never aborts the batch
                msg = f"{type(e).__name__}: {e}"[:500]
                _log(f"{sid}: param search failed ({msg})")
                try:
                    conn.rollback()
                except Exception:
                    pass
                if counted:                       # one outcome per strategy: the error replaces it
                    counts[counted] -= 1
                counts["errors"] += 1
                err = {"strategy_id": sid, "decision": "error", "reasons": [msg]}
                if res:          # keep what is known (an apply may already be committed)
                    err.update({k: res.get(k) for k in res if k not in ("decision", "reasons")})
                    err["decision"] = "error"
                    err["reasons"] = list(res.get("reasons") or []) + [msg]
                if not err.get("applied"):
                    err["superseded"] = True      # a non-applied error never blocks the backlog
                res = err
                try:
                    param_search.record(conn, res)
                except Exception as e2:  # noqa: BLE001
                    _log(f"{sid}: error row not recorded ({e2})")
                    try:
                        conn.rollback()
                    except Exception:
                        pass
            done += 1
            ln = _param_line(res)
            lines.append(ln)
            print(ln + f" [{time.monotonic() - ts:.1f}s]", flush=True)
            gc.collect()
            if rc == RC_WINDOW:
                if any("backtest_busy" in str(r) for r in (res.get("reasons") or [])) \
                        or res.get("apply_reason") == "backtest_busy":
                    _log(f"another backtest kept the box busy > {param_search.BUSY_WAIT_S}s "
                         f"during the param search of {sid}: stopping (row recorded superseded)")
                else:
                    lead_s = f"{hit_lead[-1]}-min lead" if hit_lead else "lead unknown"
                    _log(f"{EXIT_WINDOWS} ({lead_s}) reached during the param search of {sid}: "
                         f"stopping (row recorded superseded)")
                break
            if budget_stop:
                _log(f"budget: the batch wall clock ({budget_mins} min) ran out during {sid}: "
                     f"stopping")
                break
        line = param_summary_line(counts, done, time.monotonic() - t0)
        print(line, flush=True)
        if not args.dry_run and (searched or rc != RC_OK):
            def _names(dec):
                return [l.split(":", 1)[0] for l in lines if f"decision={dec} " in l + " "]
            head = []
            if _names("applied_unjudged"):
                head.append("UNJUDGED (applied, new run has no verdict): "
                            + ", ".join(_names("applied_unjudged")))
            if _names("applied_verdict_regressed"):
                head.append("REGRESSED (applied, new run's MC verdict is not pass): "
                            + ", ".join(_names("applied_verdict_regressed")))
            applied = [l for l in lines if "decision=applied" in l]
            others = [l for l in lines if "decision=applied" not in l]
            _post_digest("[MC param] " + line, head + applied + others)
        return rc
    finally:
        try:
            conn.close()
        except Exception:
            pass
        lock.close()


def run_param_revert(args) -> int:
    """Operator revert of a strategy's tuned parameters to the coded defaults:
    one deferred-commit backtest with strategy_params={}; the tuned row is
    emptied in the same transaction as the new primary run; then panel /
    reassign / verdict exactly as an apply; row stage='param' decision
    `reverted`. No tuned row ⇒ rc 0, nothing run. Same windows / own lock as
    --param-search."""
    sid = args.param_revert
    actor = args.actor or ""
    if not actor.startswith("operator:"):
        _log("--param-revert requires --actor operator:<name>")
        return RC_USAGE
    if args.dry_run:
        _log(f"dry-run: would revert the tuned parameters of {sid} as {actor}")
        return RC_OK
    if _exit_window_hit(args, PARAM_LEAD_MIN):
        _log(f"refusing to start inside the {EXIT_WINDOWS} "
             f"({PARAM_LEAD_MIN}-min lead; use --force-window to override)")
        return RC_WINDOW
    lock_path = LOG_DIR / PARAM_LOCK_NAME
    lock = acquire_lock(lock_path)
    if lock is None:
        _log(f"another param search holds {lock_path}; refusing (rc={RC_LOCKED})")
        return RC_LOCKED
    conn = _connect()
    rc = RC_OK
    try:
        cfg = verdict.load_cfg(conn)
        gate_mode = resolve_gate_mode(conn, args)

        def _hit(lead):
            return _exit_window_hit(args, lead)
        res = param_search.revert(conn, sid, actor=actor, window_hit=_hit)
        dec = res.get("decision")
        if dec == "no_tuned_row":
            _log(f"{sid}: no tuned parameters in force; nothing to revert")
            return RC_OK
        if dec == "reverted":
            _judge_param_run(conn, res, args=args, cfg=cfg, gate_mode=gate_mode)
            _spawn_unjudged(res)
            res["decision"] = "reverted"
        elif dec == "interrupted":
            rc = RC_WINDOW
        try:
            param_search.record(conn, res)
        except Exception as e:  # noqa: BLE001
            _log(f"{sid}: revert row not recorded ({type(e).__name__}: {e})")
            try:
                conn.rollback()
            except Exception:
                pass
        ln = (f"{sid}: decision={dec} params {_canon_params(res.get('params_before'))} -> "
              f"defaults new_run={res.get('new_run_id')} "
              f"verdict={res.get('new_run_verdict')} actor={actor}"
              + (" (" + "; ".join(map(str, res["reasons"])) + ")" if res.get("reasons") else ""))
        print(ln, flush=True)
        _post_digest(f"[MC param] revert {sid}: {dec}", [ln])
        return rc
    finally:
        try:
            conn.close()
        except Exception:
            pass
        lock.close()


def _spawn_unjudged(res: dict) -> None:
    """applied but the verdict could not run under the main lock: hand the new
    primary run to the detached primary-run hook (montecarlo.hook)."""
    if not str(res.get("new_run_verdict") or "").startswith("error"):
        return
    if not res.get("new_run_id"):
        return
    try:
        from montecarlo import hook
        res["hook_spawned"] = bool(hook.spawn_on_primary_run(res["strategy_id"],
                                                             res["new_run_id"]))
    except Exception as e:  # noqa: BLE001
        res["hook_spawned"] = False
        _log(f"{res['strategy_id']}: verdict hook not spawned ({e})")
    res.setdefault("reasons", []).append(f"hook_spawned={res['hook_spawned']}")


def run_resurrect(args) -> int:
    actor = args.actor or ""
    if not actor.startswith("operator:"):
        _log("--resurrect requires --actor operator:<name>")
        return RC_USAGE
    if args.dry_run:
        _log(f"dry-run: would resurrect {args.resurrect} as {actor}")
        return RC_OK
    conn = _connect()
    try:
        gate.resurrect(conn, args.resurrect, actor=actor)
        _log(f"resurrected {args.resurrect} (manifest → candidate, registry → "
             f"pending_approval, verdicts superseded) by {actor}")
        return RC_OK
    finally:
        try:
            conn.close()
        except Exception:
            pass


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Monte Carlo strategy validation (Stage 1)")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--all", action="store_true")
    mode.add_argument("--strategy", action="append", metavar="SID")
    mode.add_argument("--resurrect", metavar="SID")
    mode.add_argument("--exit-search", action="append", metavar="SID",
                      help="Stage 2 exit search for SID (repeatable); always re-searches, even "
                           "when a live exit row exists for its run, and may apply")
    mode.add_argument("--exit-search-backlog", action="store_true",
                      help="exit search every eligible strategy whose current primary run "
                           "has no live exit-search row")
    mode.add_argument("--param-search", action="append", metavar="SID",
                      help="Stage 3 signal-parameter search for SID (repeatable); always "
                           "re-searches and may apply, approved strategies included. Run it "
                           "as a capped transient unit (systemd-run -p MemoryMax=5G nice -n 19 …)")
    mode.add_argument("--param-search-backlog", action="store_true",
                      help="param search every eligible strategy whose current primary run "
                           "has no live param-search row; applies to non-approved only. Run it "
                           "as a capped transient unit (systemd-run -p MemoryMax=5G nice -n 19 …)")
    mode.add_argument("--param-revert", metavar="SID",
                      help="empty SID's tuned parameters (back to the coded defaults) with a "
                           "new primary run; requires --actor operator:<name>. Run it as a "
                           "capped transient unit (systemd-run -p MemoryMax=5G nice -n 19 …)")
    ap.add_argument("--actor", default=None,
                    help="operator:<name> (required by --resurrect, --param-revert and an "
                         "applying --param-search; written to the tuned row as "
                         "mc_param_search:<actor>)")
    ap.add_argument("--no-gate", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--skip-selfproof", action="store_true")
    ap.add_argument("--selfproof-seeds", type=int, default=120)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--force-window", action="store_true")
    ap.add_argument("--gate-without-selfproof", action="store_true",
                    help="with --skip-selfproof: gate anyway")
    ap.add_argument("--from-hook", action="store_true",
                    help="set by the primary-run hook (unknown id ⇒ exit 0, not rc=2)")
    ap.add_argument("--allow-mass-deprecate", action="store_true",
                    help="apply even when planned deprecations exceed mc_max_deprecate_share")
    ap.add_argument("--no-apply", action="store_true",
                    help="exit search: search and record only (no confirming backtest); a "
                         "recorded candidate is applied only by an explicit --exit-search SID; "
                         "a candidate_at_edge is never applied by any command")
    ap.add_argument("--gate-mode", choices=("cells_only", "full"), default=None,
                    help="override pipeline_config.mc_gate_mode for this run "
                         "(default cells_only: failing cells off, no deprecation)")
    return ap


def main(argv=None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if (args.param_search and not (args.dry_run or args.no_apply)
            and not str(args.actor or "").startswith("operator:")):
        ap.error("--param-search may apply (approved strategies included): "
                 "--actor operator:<name> is required (or --no-apply / --dry-run)")
    if args.resurrect:
        return run_resurrect(args)
    if args.all:
        return run_all(args)
    if args.exit_search or args.exit_search_backlog:
        return run_exit_search(args)
    if args.param_revert:
        return run_param_revert(args)
    if args.param_search or args.param_search_backlog:
        return run_param_search(args)
    return run_strategies(args)


if __name__ == "__main__":
    sys.exit(main())
