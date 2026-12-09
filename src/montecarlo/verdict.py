"""Verdict assembly + persistence for the Monte Carlo validation engine.

compute_strategy wires series -> kernel nulls -> bootstrap into per-row stats
(p-values only); finalize_fleet / finalize_single add the multiple-testing
correction (q_luck) and the pass/fail verdict; persist writes append-only rows
to strategy_mc_verdicts. judge_row / judge_strategy are pure.

Row status precedence (first match wins): Row.status unsupported ->
unsupported; Row.status insufficient -> insufficient; (cells only) judged
trade count != the count activation scores -> unverifiable
(trade_set_mismatch); hook_frac > 0.01 -> unsupported; kernel_match < 0.99 ->
unverifiable; off_clock_frac > 0.05 -> unverifiable (regime_relabelled); nulls
reason / p_luck None -> insufficient; bootstrap p_pos None -> insufficient;
else judged.

No usable critical p (missing / non-finite / <= 0: an empty BH family or zero
rejections) never turns a judgeable row into `fail`: it stays un-finalised as
`unverifiable` with reason `no_critical_p`.
"""
from __future__ import annotations

import gc
import math
import os
import subprocess
import sys
import zlib
from typing import Callable, Optional

import numpy as np
import pandas as pd

from montecarlo import stats as mcstats
from montecarlo.bootstrap import paired_bootstrap, series_sharpe

VERDICTS = ("pass", "fail", "insufficient", "unverifiable", "unsupported")
HOOK_UNSUPPORTED_FRAC = 0.01
KERNEL_MATCH_MIN = 0.99
OFF_CLOCK_MAX_FRAC = 0.05
_EPS = 1e-12

DEFAULTS = {
    "q_luck_max": 0.10,
    "p_pos_min": 0.90,
    "n_bootstrap": 5000,
    "n_null": 1000,
    "max_trades": 20000,
    "parity_tol": 0.10,
    "bh_critical_p": None,
    "block_floor": 5,
    "max_deprecate_share": 0.50,
}
# cfg key -> (pipeline_config key, env override, caster)
_CFG_SOURCES = {
    "q_luck_max": ("mc_q_luck_max", "OPENCLAW_MC_Q_LUCK_MAX", float),
    "p_pos_min": ("mc_p_pos_min", "OPENCLAW_MC_P_POS_MIN", float),
    "n_bootstrap": ("mc_bootstrap_n", "OPENCLAW_MC_BOOTSTRAP_N", int),
    "n_null": ("mc_null_n", "OPENCLAW_MC_NULL_N", int),
    "bh_critical_p": ("mc_bh_critical_p", "OPENCLAW_MC_BH_CRITICAL_P", float),
    "max_deprecate_share": ("mc_max_deprecate_share", "OPENCLAW_MC_MAX_DEPRECATE_SHARE", float),
    "max_trades": (None, "OPENCLAW_MC_MAX_TRADES", int),
    "parity_tol": (None, "OPENCLAW_MC_PARITY_TOL", float),
}


def _log(msg: str) -> None:
    print(f"[mc.verdict] {msg}", file=sys.stderr, flush=True)


# ── config ──────────────────────────────────────────────────────────────────
def load_cfg(conn=None) -> dict:
    """Defaults < pipeline_config < env. conn None = defaults + env only."""
    cfg = dict(DEFAULTS)
    for key, (pc_key, env, cast) in _CFG_SOURCES.items():
        val = None
        if conn is not None and pc_key:
            try:
                cur = conn.cursor()
                cur.execute("SELECT value FROM pipeline_config WHERE key=%s", (pc_key,))
                row = cur.fetchone()
                cur.close()
                if row and row[0] not in (None, ""):
                    val = cast(row[0])
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
        ev = os.environ.get(env)
        if ev not in (None, ""):
            try:
                val = cast(ev)
            except (TypeError, ValueError):
                pass
        if val is not None:
            cfg[key] = val
    return cfg


# ── pure judgement ──────────────────────────────────────────────────────────
def judge_row(stats: dict, *, q_max: float, p_pos_min: float) -> tuple:
    """-> (verdict, reasons). stats: status (None = judge it), q_luck, p_pos.
    Both thresholds are inclusive."""
    status = stats.get("status")
    if status in ("unsupported", "unverifiable", "insufficient"):
        return status, [f"status={status}"]
    q, pp = stats.get("q_luck"), stats.get("p_pos")
    if q is None or pp is None or not math.isfinite(float(q)) or not math.isfinite(float(pp)):
        return "insufficient", ["missing q_luck or p_pos"]
    luck_ok = float(q) <= q_max + _EPS
    pos_ok = float(pp) >= p_pos_min - _EPS
    if luck_ok and pos_ok:
        return "pass", []
    why = []
    if not luck_ok:
        why.append(f"q_luck {float(q):.4f} > {q_max}")
    if not pos_ok:
        why.append(f"p_pos {float(pp):.4f} < {p_pos_min}")
    return "fail", why


def judge_strategy(row_verdicts: dict) -> str:
    vals = list(row_verdicts.values())
    if "pass" in vals:
        return "pass"
    if "fail" in vals:
        return "fail"
    for v in ("unsupported", "unverifiable", "insufficient"):
        if v in vals:
            return v
    return "insufficient"


# ── helpers ─────────────────────────────────────────────────────────────────
def _fin(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _seed(run_id, regime: str, purpose: str) -> int:
    return zlib.crc32(f"{run_id}:{regime}:{purpose}".encode())


_SHA: list = []


def _git_sha() -> Optional[str]:
    if not _SHA:
        try:
            root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            out = subprocess.run(["git", "-C", root, "rev-parse", "--short", "HEAD"],
                                 capture_output=True, text=True, timeout=5)
            _SHA.append(out.stdout.strip() or None)
        except Exception:
            _SHA.append(None)
    return _SHA[0]


def _bench_class(instrument_class: Optional[str]) -> str:
    return "crypto" if str(instrument_class or "").lower() == "crypto" else "equity"


def make_bench_series_for(conn, prices_loader=None) -> Callable:
    """bench_series_for(instrument_class, regime) -> (dates, returns) | None.
    Built from the class's bench sleeve's own series rows; cached per class."""
    from backtest.activation_assigner import resolve_bench_sleeve_id
    from montecarlo.series import load_strategy_series
    cache: dict = {}

    def _for(instrument_class, regime):
        cls = _bench_class(instrument_class)
        if cls not in cache:
            table = {}
            try:
                sid, _ = resolve_bench_sleeve_id(conn, instrument_class=cls)
                ss = load_strategy_series(conn, sid, prices_loader=prices_loader)
                if ss is not None:
                    table = {rg: (list(r.dates), np.asarray(r.returns, dtype=float))
                             for rg, r in ss.rows.items() if len(r.dates)}
                del ss
            except Exception as e:
                _log(f"bench series for {cls} unavailable: {e}")
                try:
                    conn.rollback()
                except Exception:
                    pass
            cache[cls] = table
            gc.collect()
        return cache[cls].get(regime)
    return _for


def _dsr_context(conn, cfg: dict, cls: str) -> tuple:
    """(n_trials, std of approved total_sharpe) for an instrument class."""
    cache = cfg.setdefault("_dsr_cache", {})
    if cls in cache:
        return cache[cls]
    from backtest import backtest_panel
    n_trials, sd = 1, 0.0
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, status FROM strategy_registry")
        reg = cur.fetchall()
        ids = [i for i, _ in reg if _bench_class(backtest_panel.instrument_class_for(i)) == cls]
        n_trials = max(1, len(ids))
        approved = [i for i, s in reg if s == "approved" and i in set(ids)]
        if approved:
            cur.execute("""SELECT DISTINCT ON (strategy_id) total_sharpe
                             FROM strategy_backtest_runs
                            WHERE primary_window AND strategy_id = ANY(%s)
                            ORDER BY strategy_id, run_at DESC""", (approved,))
            vals = [float(r[0]) for r in cur.fetchall() if r[0] is not None
                    and math.isfinite(float(r[0]))]
            if len(vals) > 1:
                sd = float(np.std(vals, ddof=1))
        cur.close()
    except Exception as e:
        _log(f"dsr context unavailable ({e})")
        try:
            conn.rollback()
        except Exception:
            pass
    cache[cls] = (n_trials, sd)
    return cache[cls]


def _dsr(sharpe, returns, n_trials, sd) -> Optional[float]:
    r = np.asarray(returns, dtype=float)
    r = r[np.isfinite(r)]
    if sharpe is None or r.size < 20:
        return None
    from scipy import stats as sps
    return _fin(mcstats.deflated_sharpe(
        float(sharpe), int(r.size), float(sps.skew(r)),
        float(sps.kurtosis(r, fisher=False)), int(n_trials), float(sd)))


TRIAL_SOURCES = ("tuned", "explicit")
PARAM_VARIANTS_ENV, PARAM_VARIANTS_DEFAULT = "OPENCLAW_MC_PARAM_VARIANTS", 16
_SQL_SEARCH_TRIALS = """SELECT (chosen ->> 'n_variants')::int FROM strategy_mc_searches
                         WHERE stage = 'param' AND new_run_id::text = %s
                         ORDER BY computed_at DESC, id DESC LIMIT 1"""


def _param_trials(conn, strategy_id: str, run_id) -> tuple:
    """(n_trials, source) for a primary run whose signal parameters came from
    a search (config_json.strategy_params_source tuned/explicit): the tuned
    row's cumulative n_trials, else the variant count of the param search that
    created the run, else OPENCLAW_MC_PARAM_VARIANTS (16). Never below 1;
    a lookup failure falls through to the next (more conservative) source."""
    n, src = None, None
    try:
        from strategies import tuned_params
        cur = conn.cursor()
        try:
            row = tuned_params.load_row(cur, strategy_id)
        finally:
            cur.close()
        if row and row.get("n_trials") is not None:
            n, src = int(row["n_trials"]), "tuned_row"
    except Exception as e:
        _log(f"{strategy_id}: tuned row n_trials unavailable ({e})")
        try:
            conn.rollback()
        except Exception:
            pass
    if n is None and run_id is not None:
        try:
            cur = conn.cursor()
            try:
                cur.execute(_SQL_SEARCH_TRIALS, (str(run_id),))
                r = cur.fetchone()
            finally:
                cur.close()
            if r and r[0] is not None:
                n, src = int(r[0]), "param_search"
        except Exception as e:
            _log(f"{strategy_id}: param search variant count unavailable ({e})")
            try:
                conn.rollback()
            except Exception:
                pass
    if n is None:
        try:
            n = int(os.environ.get(PARAM_VARIANTS_ENV) or PARAM_VARIANTS_DEFAULT)
        except (TypeError, ValueError):
            n = PARAM_VARIANTS_DEFAULT
        if n <= 0:
            n = PARAM_VARIANTS_DEFAULT
        src = "env_default"
    return max(1, int(n)), src


def _row_stats(regime: str, status, n_trades: int) -> dict:
    return {"regime": regime, "n_trades": n_trades, "status": status,
            "sharpe": None, "ci05": None, "ci95": None, "p_pos": None,
            "p_beat_bench": None, "p_timing": None, "p_selection": None,
            "p_luck": None, "q_luck": None, "dsr": None, "verdict": None,
            "reasons": {}}


def _run_window(conn, run_id: str) -> tuple:
    cur = conn.cursor()
    cur.execute("SELECT start_date, end_date FROM strategy_backtest_runs WHERE run_id=%s",
                (run_id,))
    r = cur.fetchone()
    cur.close()
    return (r[0], r[1]) if r else (None, None)


def _iso(d) -> Optional[str]:
    return None if d is None else str(pd.Timestamp(d).date())


def _trim(bars: dict, end) -> dict:
    if end is None:
        return bars
    e = pd.Timestamp(end).normalize()
    return {t: df.loc[df.index <= e] for t, df in bars.items()}


def _classify(row_status, nl: dict, bs: Optional[dict]) -> tuple:
    """Ruling-3 precedence -> (status, tag). status None = judge it.
    bs None = bootstrap not run yet: if nothing earlier decides, returns
    (None, 'needs_bootstrap')."""
    if row_status in ("unsupported", "insufficient"):
        return row_status, f"row_status:{row_status}"
    if (nl.get("hook_frac") or 0.0) > HOOK_UNSUPPORTED_FRAC:
        return "unsupported", "hook_exits"
    km = nl.get("kernel_match")
    if km is not None and km < KERNEL_MATCH_MIN:
        return "unverifiable", "kernel_parity"
    oc = nl.get("off_clock_frac")
    if oc is not None and oc > OFF_CLOCK_MAX_FRAC:
        return "unverifiable", "regime_relabelled"
    if nl.get("reason") or nl.get("p_luck") is None:
        return "insufficient", "nulls"
    if bs is None:
        return None, "needs_bootstrap"
    if bs.get("p_pos") is None:
        return "insufficient", "bootstrap_undefined"
    return None, "judged"


# ── per-strategy computation ────────────────────────────────────────────────
def compute_strategy(conn, strategy_id: str, *, cfg: dict, bench_series_for) -> dict:
    """p-values filled, q_luck NOT yet, verdict NOT yet."""
    from backtest.unified_backtest import load_regimes
    from montecarlo import kernel, nulls
    from montecarlo.series import load_strategy_series

    ss = load_strategy_series(conn, strategy_id,
                              parity_tol=cfg.get("parity_tol"),
                              prices_loader=kernel.engine_prices_loader())
    if ss is None:
        rows = {}
        for rg in ("LOW_VOL", "TRANSITIONING", "HIGH_VOL", "CRISIS", "ALL"):
            s = _row_stats(rg, "insufficient", 0)
            s["reasons"] = {"note": "no primary run"}
            rows[rg] = s
        return {"strategy_id": strategy_id, "run_id": None, "trade_set": None,
                "instrument_class": None, "rows": rows, "config": _config_blob(cfg, None)}

    run_id, cls = ss.run_id, ss.instrument_class
    run_cfg = dict(ss.run_config or {})
    s_date, e_date = _run_window(conn, run_id)
    if not run_cfg.get("start_date"):
        run_cfg["start_date"] = _iso(s_date)
    if not run_cfg.get("end_date"):
        run_cfg["end_date"] = _iso(e_date)
    blocked = None            # (precedence tag) -> every non-skipped row unverifiable
    if not run_cfg.get("end_date") or not run_cfg.get("start_date"):
        blocked = "no_run_window"      # untrimmed bars would leak look-ahead
    store = None
    if blocked is None:
        store = kernel.BarStore(_trim(ss.bars, run_cfg.get("end_date")))
    ss.bars = {}
    regimes = None
    if blocked is None:
        try:
            regimes = load_regimes('crypto' if _bench_class(cls) == 'crypto' else 'equity')
        except Exception as e:
            _log(f"{strategy_id}: regime series unavailable ({e})")
        if regimes is None or not len(regimes):
            blocked = "regimes_unavailable"
    n_trials, trials_sd = _dsr_context(conn, cfg, _bench_class(cls))
    # Stage 3: a run on searched signal parameters is a best-of-N ⇒ every luck
    # p is multiplied by the trial count before the BH / critical-p comparison
    # (Bonferroni over the parameter family). No tuned/explicit source ⇒ no read.
    param_trials, param_trials_src = None, None
    if blocked is None and run_cfg.get("strategy_params_source") in TRIAL_SOURCES:
        param_trials, param_trials_src = _param_trials(conn, strategy_id, run_id)
    scored = {}
    if blocked is None:
        from montecarlo import series as mseries
        try:
            scored = mseries.scored_trade_counts(conn, run_id)
        except Exception as e:
            _log(f"{strategy_id}: scored trade counts unavailable ({e}); no trade-set check")
            try:
                conn.rollback()
            except Exception:
                pass

    out_rows = {}
    for regime, row in ss.rows.items():
        st = _row_stats(regime, row.status, len(row.trades))
        rs = st["reasons"]
        rs["series_parity_ok"] = row.parity_ok
        rs["stored_sharpe"] = _fin(row.stored_sharpe)
        st["sharpe"] = _fin(row.sharpe)
        if row.status in ("unsupported", "insufficient"):
            rs["precedence"] = f"row_status:{row.status}"
            out_rows[regime] = st
            continue
        if blocked:
            st["status"] = "unverifiable"
            rs["precedence"] = blocked
            out_rows[regime] = st
            continue
        n_scored = scored.get(regime) if regime != "ALL" else None
        if n_scored is not None and int(n_scored) != len(row.trades):
            st["status"] = "unverifiable"
            rs["precedence"] = "trade_set_mismatch"
            rs["trade_set_mismatch"] = (f"trade_set_mismatch(judged={len(row.trades)},"
                                        f"scored={int(n_scored)})")
            out_rows[regime] = st
            continue

        nl = nulls.run_nulls(row, store, regimes, run_cfg, n=int(cfg["n_null"]),
                             max_trades=int(cfg["max_trades"]),
                             seed=_seed(run_id, regime, "nulls"))
        rs.update({k: nl.get(k) for k in (
            "p_joint", "null_mean", "null_sd", "kernel_match", "hook_frac",
            "n_nulls_run", "subsampled", "dropped_frac", "real_sharpe_kernel",
            "off_clock_frac")})
        st["row_config"] = {"off_clock_frac": nl.get("off_clock_frac")}
        st["p_timing"], st["p_selection"] = nl.get("p_timing"), nl.get("p_selection")
        st["p_luck"] = nl.get("p_luck")
        if param_trials is not None:
            rs["n_trials"], rs["n_trials_source"] = param_trials, param_trials_src
            rs["p_luck_raw"] = st["p_luck"]
            if st["p_luck"] is not None:
                st["p_luck"] = min(1.0, float(st["p_luck"]) * param_trials)
        rdates, rrets = nl.get("real_dates"), nl.get("real_returns")
        # reported Sharpe: the kernel-replayed real book
        if nl.get("real_sharpe_kernel") is not None and not nl.get("subsampled"):
            st["sharpe"] = _fin(nl["real_sharpe_kernel"])
        elif rdates is not None and len(rdates) > 1:
            from backtest.risk_free import rf_daily_for
            st["sharpe"] = _fin(series_sharpe(np.asarray(rrets, dtype=float)[None, :],
                                              rf_daily_for(rdates))[0])

        st["status"], tag = _classify(row.status, nl, None)
        rs["precedence"] = tag
        if st["status"] == "unverifiable" and tag == "kernel_parity":
            rs["mismatch_by_reason"] = nl.get("mismatch_by_reason")
        elif st["status"] == "insufficient":
            rs["nulls_reason"] = nl.get("reason")
        elif tag == "needs_bootstrap":
            bench = bench_series_for(cls, regime) if bench_series_for else None
            bd, br = (bench if bench else (None, None))
            bs = paired_bootstrap(rdates, rrets, bd, br, n=int(cfg["n_bootstrap"]),
                                  block_floor=int(cfg.get("block_floor") or 5),
                                  seed=_seed(run_id, regime, "bootstrap"))
            for k in ("ci05", "ci95", "p_pos", "p_beat_bench"):
                st[k] = bs.get(k)
            rs["block"], rs["n_eff"] = bs.get("block"), bs.get("n_eff")
            st["status"], rs["precedence"] = _classify(row.status, nl, bs)
            if regime == "ALL":
                st["dsr"] = _dsr(st["sharpe"], rrets, n_trials, trials_sd)
        out_rows[regime] = st
        del nl
        gc.collect()

    result = {"strategy_id": strategy_id, "run_id": run_id, "trade_set": ss.trade_set,
              "instrument_class": cls, "rows": out_rows,
              "config": _config_blob(cfg, ss.trade_set)}
    if param_trials is not None:
        result["param_trials"] = param_trials
    del ss, store
    gc.collect()
    return result


def _config_blob(cfg: dict, trade_set) -> dict:
    blob = {k: v for k, v in cfg.items() if not str(k).startswith("_")}
    blob.update({"trade_set": trade_set, "code_sha": _git_sha(),
                 "kernel_match_min": KERNEL_MATCH_MIN,
                 "hook_unsupported_frac": HOOK_UNSUPPORTED_FRAC})
    return blob


# ── fleet / single finalisation ─────────────────────────────────────────────
def _judgeable(st: dict) -> bool:
    return st.get("status") is None and st.get("p_luck") is not None


def usable_critical_p(x) -> bool:
    """A stored / computed BH critical p is usable only when finite and > 0
    (0.0 = empty family or zero rejections)."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return False
    return math.isfinite(v) and v > 0


def bh_family_size(results: list, *, approved_ids: set) -> int:
    return sum(1 for r in results if r["strategy_id"] in approved_ids
               for st in r["rows"].values() if _judgeable(st))


def _set_verdicts(result: dict, cfg: dict, *, critical_ok: bool = True) -> None:
    verdicts = {}
    for rg, st in result["rows"].items():
        if not critical_ok and _judgeable(st):
            v, why = "unverifiable", ["no_critical_p"]
            st["q_luck"] = None
        else:
            v, why = judge_row(st, q_max=float(cfg["q_luck_max"]),
                               p_pos_min=float(cfg["p_pos_min"]))
        st["verdict"] = v
        if why:
            st["reasons"]["judge"] = why
        verdicts[rg] = v
    result["verdict"] = judge_strategy(verdicts)


def finalize_fleet(results: list, *, approved_ids: set, cfg: dict) -> float:
    """BH over judgeable rows of approved strategies (cells and ALL alike).
    Non-approved strategies get q against the resulting critical p. A
    non-approved result never enters the family. Returns the critical p.
    An empty family or zero rejections (critical 0.0) is degenerate: every
    judgeable row is left `unverifiable` (no_critical_p), never `fail`."""
    q = float(cfg["q_luck_max"])
    fam = [(r, st) for r in results if r["strategy_id"] in approved_ids
           for st in r["rows"].values() if _judgeable(st)]
    critical = 0.0
    if fam:
        qv, critical = mcstats.benjamini_hochberg(
            np.array([st["p_luck"] for _, st in fam], dtype=float), q)
        for (_, st), qq in zip(fam, qv):
            st["q_luck"] = float(qq)
    ok = usable_critical_p(critical)
    if ok:
        for r in results:
            if r["strategy_id"] in approved_ids:
                continue
            for st in r["rows"].values():
                if _judgeable(st):
                    st["q_luck"] = mcstats.q_against_critical(st["p_luck"], critical, q)
    for r in results:
        _set_verdicts(r, cfg, critical_ok=ok)
    return float(critical)


def finalize_single(result: dict, critical_p, cfg: dict) -> None:
    """q against a stored critical p; an unusable one (missing / non-finite /
    <= 0) leaves judgeable rows `unverifiable` (no_critical_p)."""
    q = float(cfg["q_luck_max"])
    ok = usable_critical_p(critical_p)
    if ok:
        for st in result["rows"].values():
            if _judgeable(st):
                st["q_luck"] = mcstats.q_against_critical(st["p_luck"], float(critical_p), q)
    _set_verdicts(result, cfg, critical_ok=ok)


# ── persistence ─────────────────────────────────────────────────────────────
def _jsonable(x):
    if isinstance(x, dict):
        return {str(k): _jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple, set)):
        return [_jsonable(v) for v in x]
    if isinstance(x, (np.bool_,)):
        return bool(x)
    if isinstance(x, (np.integer,)):
        return int(x)
    if isinstance(x, (float, np.floating)):
        return float(x) if math.isfinite(float(x)) else None
    if isinstance(x, (str, int, bool)) or x is None:
        return x
    return str(x)


_INSERT = """INSERT INTO strategy_mc_verdicts
    (strategy_id, run_id, regime, trade_set, n_trades, sharpe, ci05, ci95, p_pos,
     p_beat_bench, p_timing, p_selection, p_luck, q_luck, dsr, verdict, reasons, config,
     superseded)
    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    RETURNING id"""


def persist(conn, results: list, *, dry_run: bool, superseded: bool = False,
            enforced: bool = False) -> list:
    """Append one row per (strategy, regime); never supersedes or deletes
    existing rows. dry_run executes nothing and returns []. superseded=True
    writes the rows as evidence only (not current: activation / promotion /
    the gate never read them). A row's `row_config` is merged over the
    result-level config. Every row's config is stamped `enforced`: True only
    when the run really applies the gate; enforcing readers (activation
    hard-off, promotion checks) honour enforced rows only, display readers
    read every current row."""
    if dry_run:
        return []
    import psycopg2.extras
    ids = []
    cur = conn.cursor()
    try:
        for r in results:
            if "verdict" not in r:
                raise ValueError(f"{r.get('strategy_id')}: finalize before persist")
            for rg, st in r["rows"].items():
                cur.execute(_INSERT, (
                    r["strategy_id"], r.get("run_id"), rg, r.get("trade_set") or "full",
                    st.get("n_trades"), _fin(st.get("sharpe")), _fin(st.get("ci05")),
                    _fin(st.get("ci95")), _fin(st.get("p_pos")), _fin(st.get("p_beat_bench")),
                    _fin(st.get("p_timing")), _fin(st.get("p_selection")),
                    _fin(st.get("p_luck")), _fin(st.get("q_luck")), _fin(st.get("dsr")),
                    st["verdict"],
                    psycopg2.extras.Json(_jsonable(st.get("reasons") or {})),
                    psycopg2.extras.Json(_jsonable(
                        dict(r.get("config") or {}, **(st.get("row_config") or {}),
                             enforced=bool(enforced)))),
                    bool(superseded)))
                ids.append(int(cur.fetchone()[0]))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
    return ids
