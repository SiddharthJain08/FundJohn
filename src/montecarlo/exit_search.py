"""Stage 2 exit search: replay a strategy's real entries under a grid of
stop / target scales and choose a variant under overfitting controls.

Each variant rescales every non-hook trade's stored stop and target
fractions (a NaN leg stays absent) and replays the whole book through the
kernel (`nulls._full_row`), giving one daily return column per variant on
the union calendar (NaN = no open position that day). Selection:

* CSCV (`stats.cscv_pbo`) → per-variant median out-of-sample rank,
  smoothed over its grid neighbours (`stats.plateau_scores`);
* candidate = argmax plateau (a tie with the baseline keeps the baseline);
* gates on the candidate: PBO < 0.30, paired-bootstrap P(candidate beats
  baseline) >= 0.90, deflated Sharpe (36 trials) >= 0.95.

No DB access and no backtests here: the caller confirms and persists.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from backtest.risk_free import rf_daily_for
from montecarlo import nulls, stats as mcstats
from montecarlo.bootstrap import paired_bootstrap, series_sharpe

STOP_SCALES = (0.5, 0.75, 1.0, 1.5, 2.0, 3.0)
TARGET_SCALES = (0.5, 1.0, 1.5, 2.0, 3.0, 4.0)
MIN_TRADES = 300
MIN_KERNEL_MATCH = 0.99
PBO_MAX = 0.30
P_IMPROVE_MIN = 0.90
DSR_MIN = 0.95
GRID_SHAPE = (len(STOP_SCALES), len(TARGET_SCALES))
VARIANTS = [(ks, kt) for ks in STOP_SCALES for kt in TARGET_SCALES]
BASELINE_IDX = VARIANTS.index((1.0, 1.0))


def _non_hook(trades) -> list:
    return [t for t in (trades or []) if not nulls._is_hook(t)]


def variant_matrix(trades: list, store, run_config: dict, *, chunk: int = 20000) -> dict:
    """(n_days, 36) daily return matrix of the book's real entries replayed
    under every (stop_scale, target_scale); hook-exit trades excluded."""
    book = _non_hook(trades)
    ctx = nulls._Ctx(book, store, run_config)
    base_sf, base_tf = ctx.sf.copy(), ctx.tf.copy()
    cols, km = [], None
    for j, (ks, kt) in enumerate(VARIANTS):
        ctx.sf, ctx.tf = base_sf * ks, base_tf * kt
        m, _, dates, rets, _ = nulls._full_row(ctx, chunk)
        if j == BASELINE_IDX:
            km = m
        d = np.array([np.datetime64(pd.Timestamp(x).date(), "D") for x in dates],
                     dtype="datetime64[D]")
        cols.append((d, rets))
    ctx.sf, ctx.tf = base_sf, base_tf
    U = (np.unique(np.concatenate([d for d, _ in cols])) if cols
         else np.array([], dtype="datetime64[D]"))
    M = np.full((len(U), len(VARIANTS)), np.nan)
    for j, (d, r) in enumerate(cols):
        if len(d):
            M[np.searchsorted(U, d), j] = r
    return {"dates": U, "M": M, "variants": list(VARIANTS), "baseline_idx": BASELINE_IDX,
            "n_trades": len(book), "kernel_match": km}


def _fin(x):
    return float(x) if x is not None and math.isfinite(float(x)) else None


def _dsr(sharpe, returns, n_trials, sd):
    from montecarlo import verdict   # Stage 1's DSR conventions (raw kurtosis, ddof=1 sd)
    return verdict._dsr(sharpe, returns, n_trials, sd)


def search(trades: list, store, run_config: dict, *, seed: int, n_bootstrap: int = 5000,
           block_floor: int = 5) -> dict:
    out = {"decision": None, "reasons": [], "n_trades": len(_non_hook(trades)), "pbo": None,
           "candidate": None, "baseline_sharpe": None, "candidate_sharpe": None,
           "p_improve": None, "dsr": None, "kernel_match": None, "grid": []}
    if out["n_trades"] < MIN_TRADES:
        out["decision"] = "insufficient"
        out["reasons"].append(f"n_trades={out['n_trades']}<{MIN_TRADES}")
        return out
    vm = variant_matrix(trades, store, run_config)
    out["kernel_match"] = km = vm["kernel_match"]
    if km is None or km < MIN_KERNEL_MATCH:
        out["decision"] = "unsupported"
        out["reasons"].append(f"kernel_match={km}<{MIN_KERNEL_MATCH}")
        return out

    dates, M, b = vm["dates"], vm["M"], vm["baseline_idx"]
    rf = rf_daily_for(pd.DatetimeIndex(dates))
    sh = series_sharpe(M.T, np.broadcast_to(rf, M.T.shape))
    cv = mcstats.cscv_pbo(M, rf)
    med = (np.median(cv["oos_rank"], axis=0) if cv["n_splits"]
           else np.full(len(VARIANTS), np.nan))
    plat = mcstats.plateau_scores(med, GRID_SHAPE)
    out["pbo"] = _fin(cv["pbo"])
    out["baseline_sharpe"] = _fin(sh[b])
    out["grid"] = [{"stop_scale": ks, "target_scale": kt, "sharpe": _fin(sh[j]),
                    "median_oos_rank": _fin(med[j]), "plateau": _fin(plat[j])}
                   for j, (ks, kt) in enumerate(VARIANTS)]

    if not np.isfinite(plat).any():
        out["decision"] = "keep_baseline"
        out["reasons"].append("no_rankable_variant")
        return out
    best = np.nanmax(plat)
    c = b if plat[b] == best else int(np.nanargmax(plat))
    if c == b:
        out["decision"] = "keep_baseline"
        out["reasons"].append("baseline_is_best")
        return out

    ks, kt = VARIANTS[c]
    out["candidate"] = {"stop_scale": ks, "target_scale": kt}
    out["candidate_sharpe"] = _fin(sh[c])
    bs = paired_bootstrap(dates, M[:, c], dates, M[:, b], n=n_bootstrap,
                          block_floor=block_floor, seed=nulls._subseed(seed, "exit_improve"))
    out["p_improve"] = _fin(bs.get("p_beat_bench"))
    fin_sh = sh[np.isfinite(sh)]
    sd = float(np.std(fin_sh, ddof=1)) if fin_sh.size > 1 else 0.0
    out["dsr"] = _fin(_dsr(out["candidate_sharpe"], M[:, c], len(VARIANTS), sd))

    pbo, pi, dsr = out["pbo"], out["p_improve"], out["dsr"]
    if pbo is None or pbo >= PBO_MAX:
        out["reasons"].append(f"pbo={pbo}>={PBO_MAX}")
    if pi is None or pi < P_IMPROVE_MIN:
        out["reasons"].append(f"p_improve={pi}<{P_IMPROVE_MIN}")
    if dsr is None or dsr < DSR_MIN:
        out["reasons"].append(f"dsr={dsr}<{DSR_MIN}")
    out["decision"] = "keep_baseline" if out["reasons"] else "candidate"
    return out
