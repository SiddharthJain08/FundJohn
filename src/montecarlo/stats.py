"""Statistics primitives for the Monte Carlo strategy-validation engine."""
from __future__ import annotations

import math

import numpy as np
from scipy.stats import norm, rankdata

TRADING_DAYS = 252.0
_EULER_GAMMA = 0.5772156649015329


def benjamini_hochberg(p: np.ndarray, q: float) -> tuple[np.ndarray, float]:
    """BH step-up. Returns (q-values aligned to input, critical p).

    critical p = largest p whose q-value <= q (0.0 when none). NaNs are ignored
    and yield NaN q-values.
    """
    p = np.asarray(p, dtype=float)
    qv = np.full(p.shape, np.nan)
    ok = ~np.isnan(p)
    m = int(ok.sum())
    if m == 0:
        return qv, 0.0
    pv = p[ok]
    order = np.argsort(pv, kind="mergesort")
    ranked = pv[order] * m / np.arange(1, m + 1)
    ranked = np.minimum.accumulate(ranked[::-1])[::-1]
    ranked = np.minimum(ranked, 1.0)
    out = np.empty(m)
    out[order] = ranked
    qv[ok] = out
    sig = pv[out <= q]
    return qv, float(sig.max()) if sig.size else 0.0


def q_against_critical(p: float, critical_p: float, q: float) -> float:
    """q if p is at or below the critical p, else 1.0 (spec 6.4)."""
    return float(q) if p <= critical_p else 1.0


def deflated_sharpe(
    sharpe_ann: float,
    n_days: int,
    skew: float,
    kurt: float,
    n_trials: int,
    trials_sharpe_std: float,
) -> float:
    """Bailey-Lopez de Prado deflated Sharpe ratio, probability in [0, 1].

    Sharpe and trials_sharpe_std are annualised (252 d); kurt is raw (normal=3).
    """
    if n_days < 2 or not np.isfinite(sharpe_ann):
        return float("nan")
    scale = math.sqrt(TRADING_DAYS)
    sr = sharpe_ann / scale
    n = max(int(n_trials), 1)
    if n > 1 and trials_sharpe_std > 0:
        sd = trials_sharpe_std / scale
        sr0 = sd * (
            (1.0 - _EULER_GAMMA) * norm.ppf(1.0 - 1.0 / n)
            + _EULER_GAMMA * norm.ppf(1.0 - 1.0 / (n * math.e))
        )
    else:
        sr0 = 0.0
    denom = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if denom <= 0:
        return float("nan")
    z = (sr - sr0) * math.sqrt(n_days - 1) / math.sqrt(denom)
    return float(norm.cdf(z))


def politis_white_block(x: np.ndarray, floor: int = 5) -> int:
    """Politis-White (2004) optimal mean block length for the stationary
    bootstrap (Patton-Politis-White 2009 correction), floored at `floor`."""
    x = np.asarray(x, dtype=float)
    x = x[np.isfinite(x)]
    n = x.size
    if n < 20 or np.std(x) == 0:
        return int(floor)
    xc = x - x.mean()
    kn = max(5, int(math.ceil(math.sqrt(math.log10(n)))))
    mmax = int(math.ceil(math.sqrt(n))) + kn
    mmax = min(mmax, n // 2)
    r = np.array([np.dot(xc[: n - k], xc[k:]) / n for k in range(mmax + 1)])
    rho = r / r[0]
    crit = 2.0 * math.sqrt(math.log10(n) / n)
    m = mmax - kn
    for cand in range(0, mmax - kn + 1):
        if np.all(np.abs(rho[cand + 1 : cand + kn + 1]) < crit):
            m = cand
            break
    big_m = min(max(2 * m, 1), mmax)
    k = np.arange(-big_m, big_m + 1)
    ak = np.abs(k) / big_m
    lam = np.where(ak <= 0.5, 1.0, 2.0 * (1.0 - ak))
    rk = r[np.abs(k)]
    g = float(np.sum(lam * np.abs(k) * rk))
    g0 = float(np.sum(lam * rk))
    d = 2.0 * g0 * g0
    if d <= 0 or not np.isfinite(d):
        return int(floor)
    b = (2.0 * g * g / d) ** (1.0 / 3.0) * n ** (1.0 / 3.0)
    if not np.isfinite(b):
        return int(floor)
    return int(max(floor, min(int(round(b)), n // 3)))


def cscv_pbo(M: np.ndarray, rf: np.ndarray, *, n_blocks: int = 10) -> dict:
    """Combinatorially symmetric CV: probability of backtest overfitting.

    M (n_days, n_variants) daily returns (NaN = no position); rf (n_days,).
    Each split takes n_blocks/2 blocks as in-sample, the rest out-of-sample.
    """
    from itertools import combinations

    from montecarlo.bootstrap import MIN_DAYS, series_sharpe

    M = np.asarray(M, dtype=float)
    rf = np.asarray(rf, dtype=float)
    n_var = M.shape[1]
    blocks = np.array_split(np.arange(M.shape[0]), n_blocks)

    def half_sharpe(idx: np.ndarray) -> np.ndarray:
        sub = M[idx].T
        s = series_sharpe(sub, np.broadcast_to(rf[idx], sub.shape))
        s = np.where(np.isfinite(s), s, -np.inf)
        s[np.isfinite(sub).sum(axis=1) < MIN_DAYS] = -np.inf
        return s

    ranks, best, logits = [], [], []
    for comb in combinations(range(n_blocks), n_blocks // 2):
        chosen = set(comb)
        is_idx = np.concatenate([blocks[i] for i in comb])
        oos_idx = np.concatenate([blocks[i] for i in range(n_blocks) if i not in chosen])
        s_is = half_sharpe(is_idx)
        if not np.any(np.isfinite(s_is)):
            continue
        s_oos = half_sharpe(oos_idx)
        if not np.any(np.isfinite(s_oos)):
            continue          # nothing rankable out of sample: no evidence either way
        n_star = int(np.argmax(s_is))
        # rank 1 = worst; -inf variants tie at the bottom (average rank)
        rel = rankdata(s_oos, method="average") / (n_var + 1)
        ranks.append(rel)
        best.append(n_star)
        w = rel[n_star]
        logits.append(math.log(w / (1.0 - w)))
    n_splits = len(best)
    oos_rank = np.array(ranks).reshape(n_splits, n_var)
    is_best = np.array(best, dtype=int)
    lg = np.array(logits, dtype=float)
    pbo = float(np.mean(oos_rank[np.arange(n_splits), is_best] <= 0.5)) if n_splits else float("nan")
    return {"pbo": pbo, "oos_rank": oos_rank, "is_best": is_best,
            "n_splits": n_splits, "logits": lg}


def plateau_scores(median_rank: np.ndarray, shape: tuple) -> np.ndarray:
    """Mean of each cell's median rank and its existing 4-neighbours' (row-major grid)."""
    g = np.asarray(median_rank, dtype=float).reshape(shape)
    tot = g.copy()
    cnt = np.ones(shape)
    for ax in (0, 1):
        for sh in (1, -1):
            nb = np.full(shape, np.nan)
            src = [slice(None), slice(None)]
            dst = [slice(None), slice(None)]
            if sh == 1:
                src[ax], dst[ax] = slice(0, -1), slice(1, None)
            else:
                src[ax], dst[ax] = slice(1, None), slice(0, -1)
            nb[tuple(dst)] = g[tuple(src)]
            ok = np.isfinite(nb)
            tot += np.where(ok, nb, 0.0)
            cnt += ok
    return (tot / cnt).ravel()
