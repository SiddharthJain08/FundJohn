"""Paired stationary block bootstrap of a strategy's Sharpe vs a benchmark.

Sharpe replicates backtest.risk_free.excess_sharpe (the function
unified_backtest.aggregate_metrics calls): mean(r_t - rf_t) / std(r, ddof=1)
* sqrt(252), with std of the RAW returns and a per-date rf. Resampling carries
the raw return and its rf together (same index draw), so a date-dependent rf
(OPENCLAW_RF_SOURCE=macro) is reproduced exactly.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from backtest.risk_free import rf_daily_for
from montecarlo.stats import politis_white_block

TRADING_DAYS = 252
MIN_DAYS = 20
_SD_FLOOR = 1e-9  # same floor as risk_free.excess_sharpe
_CHUNK_ELEMS = 1_000_000  # ~8 MB per working array; peak well under 300 MB


def series_sharpe(r: np.ndarray, rf: np.ndarray) -> np.ndarray:
    """Vectorised engine Sharpe, one value per row of (B, n) `r` / `rf`.

    NaN entries are ignored per row (rows are the valid draws of a series that
    may lack dates). Rows with < 2 valid points or sd < 1e-9 give NaN.
    """
    r = np.atleast_2d(np.asarray(r, dtype=float))
    rf = np.broadcast_to(np.asarray(rf, dtype=float), r.shape)
    ok = np.isfinite(r)
    cnt = ok.sum(axis=1)
    r0 = np.where(ok, r, 0.0)
    n = np.maximum(cnt, 1)
    mean_r = r0.sum(axis=1) / n
    ss = (np.where(ok, r - mean_r[:, None], 0.0) ** 2).sum(axis=1)
    sd = np.sqrt(ss / np.maximum(cnt - 1, 1))
    mean_ex = np.where(ok, r - rf, 0.0).sum(axis=1) / n
    with np.errstate(invalid="ignore", divide="ignore"):
        out = mean_ex / sd * math.sqrt(TRADING_DAYS)
    out[(cnt < 2) | ~np.isfinite(sd) | (sd < _SD_FLOOR)] = np.nan
    return out


def _stationary_indices(rng: np.random.Generator, rows: int, n: int, block: int) -> np.ndarray:
    p = 1.0 / max(block, 1)
    starts = rng.integers(0, n, size=(rows, n))
    new = rng.random((rows, n)) < p
    new[:, 0] = True
    t = np.arange(n)[None, :]
    seg = np.maximum.accumulate(np.where(new, t, 0), axis=1)
    base = np.take_along_axis(starts, seg, axis=1)
    return (base + (t - seg)) % n


def _none() -> dict:
    return {"ci05": None, "ci95": None, "p_pos": None, "p_beat_bench": None,
            "block": None, "n_eff": None}


def paired_bootstrap(dates, returns, bench_dates, bench_returns, *,
                     n: int = 5000, block_floor: int = 5, seed: int) -> dict:
    r = np.asarray(returns, dtype=float)
    d = pd.DatetimeIndex(pd.to_datetime(list(dates))).normalize()
    if len(d) != len(r):
        raise ValueError("dates and returns differ in length")
    finite = np.isfinite(r)
    r, d = r[finite], d[finite]
    T = len(r)
    if T < MIN_DAYS or float(r.std(ddof=1)) < _SD_FLOOR:
        return _none()
    rf = rf_daily_for(d)

    bench = None
    if bench_dates is not None and bench_returns is not None and len(bench_returns):
        bd = pd.DatetimeIndex(pd.to_datetime(list(bench_dates))).normalize()
        bs = pd.Series(np.asarray(bench_returns, dtype=float), index=bd)
        bs = bs[~bs.index.duplicated(keep="first")]
        b = bs.reindex(d).to_numpy(dtype=float)
        if int(np.isfinite(b).sum()) >= MIN_DAYS:
            bench = b

    block = politis_white_block(r, floor=block_floor)
    rng = np.random.default_rng(seed)
    rows_per = max(1, _CHUNK_ELEMS // T)
    sh = np.empty(n)
    beat = np.full(n, np.nan)
    done = 0
    while done < n:
        m = min(rows_per, n - done)
        idx = _stationary_indices(rng, m, T, block)
        sh[done:done + m] = series_sharpe(r[idx], rf[idx])
        if bench is not None:
            bsh = series_sharpe(bench[idx], rf[idx])
            ok = np.isfinite(sh[done:done + m]) & np.isfinite(bsh)
            beat[done:done + m] = np.where(ok, (sh[done:done + m] > bsh).astype(float), np.nan)
        done += m

    valid = sh[np.isfinite(sh)]
    if valid.size == 0:
        return _none()
    p_beat = None
    if bench is not None:
        bv = beat[np.isfinite(beat)]
        if bv.size:
            p_beat = float(bv.mean())
    return {
        "ci05": float(np.percentile(valid, 5)),
        "ci95": float(np.percentile(valid, 95)),
        "p_pos": float((valid > 0).mean()),
        "p_beat_bench": p_beat,
        "block": int(block),
        "n_eff": int(T),
    }
