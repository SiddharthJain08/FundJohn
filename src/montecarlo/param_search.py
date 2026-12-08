"""Stage 3 signal-parameter search: pure core (no DB, no backtests).

A strategy declares `PARAM_SPACE` (free parameters with bounds). The caller
backtests <= 16 variants (variant 0 = the defaults) and hands one daily
return series per variant to `select`, which applies the Stage 2 overfitting
gates (CSCV PBO, paired bootstrap vs the defaults, White reality check on
the candidate - defaults differences) to a parameter-plateau winner.
"""
from __future__ import annotations

import hashlib
import json
import math

import numpy as np
import pandas as pd

from backtest.risk_free import rf_daily_for
from montecarlo import nulls, stats as mcstats
from montecarlo.bootstrap import paired_bootstrap, series_sharpe
from montecarlo.exit_search import PBO_MAX, P_IMPROVE_MIN, P_REALITY_MAX, reality_check

MIN_VARIANTS = 6
MIN_VARIANT_TRADES = 30
APPLY_MIN_DELTA = 0.10
N_NEIGHBOURS = 2
_REDRAW_ROUNDS = 60


def _is_num(x) -> bool:
    return isinstance(x, (int, float, np.integer, np.floating)) and not isinstance(x, (bool, np.bool_))


def _is_int(x) -> bool:
    return isinstance(x, (int, np.integer)) and not isinstance(x, (bool, np.bool_))


def parse_space(strategy_cls) -> tuple:
    raw = getattr(strategy_cls, "PARAM_SPACE", None)
    if raw is None:
        return {}, ["no_param_space"]
    if not isinstance(raw, dict):
        return {}, ["not_a_dict"]
    defaults = strategy_cls().default_parameters()
    space, problems = {}, []
    for k, spec in raw.items():
        if k not in defaults:
            problems.append(f"unknown_key:{k}")
            continue
        d = defaults[k]
        if isinstance(spec, tuple):
            if len(spec) != 2 or not all(_is_num(x) for x in spec) or not spec[0] < spec[1]:
                problems.append(f"bad_bounds:{k}")
                continue
            lo, hi = spec
            if not _is_num(d) or not lo <= d <= hi:
                problems.append(f"default_outside:{k}")
            elif _is_int(lo) and _is_int(hi) and _is_int(d):
                space[k] = ("int", int(lo), int(hi))
            else:
                space[k] = ("float", float(lo), float(hi))
        elif isinstance(spec, list):
            if not spec:
                problems.append(f"empty_choices:{k}")
            elif d not in spec:
                problems.append(f"default_outside:{k}")
            else:
                space[k] = ("choice", list(spec))
        else:
            problems.append(f"bad_bounds:{k}")
    return space, problems


def _py(x):
    if isinstance(x, (np.bool_, bool)):
        return bool(x)
    if isinstance(x, (np.integer,)):
        return int(x)
    if isinstance(x, (np.floating, float)):
        return float(f"{float(x):.12g}")
    if isinstance(x, dict):
        return {str(k): _py(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_py(v) for v in x]
    return x


def _canon(obj) -> str:
    return json.dumps(_py(obj), sort_keys=True, separators=(",", ":"))


def space_fingerprint(space: dict, defaults: dict) -> str:
    payload = {k: {"spec": list(space[k]), "default": defaults.get(k)} for k in sorted(space)}
    return hashlib.sha1(_canon(payload).encode()).hexdigest()


def variant_key(params: dict) -> str:
    return hashlib.sha1(_canon(params).encode()).hexdigest()


def _lhs(rng, n: int, d: int) -> np.ndarray:
    """(n, d) Latin hypercube on [0, 1): one point per stratum per dimension."""
    u = np.empty((n, d))
    for j in range(d):
        u[:, j] = (rng.permutation(n) + rng.random(n)) / n
    return u


def draw_variants(space: dict, defaults: dict, n: int, seed: int) -> list:
    keys = sorted(space)
    base = {k: defaults[k] for k in keys}
    out, seen = [base], {variant_key(base)}
    if n <= 1 or not keys:
        return out[:max(n, 0)] if n < 1 else out
    num = [k for k in keys if space[k][0] != "choice"]
    m = n - 1
    for rnd in range(_REDRAW_ROUNDS):
        rng = np.random.default_rng(seed + 1_000_003 * rnd)
        u = _lhs(rng, m, len(num)) if num else np.empty((m, 0))
        cols = {}
        for j, k in enumerate(num):
            kind, lo, hi = space[k]
            v = lo + u[:, j] * (hi - lo)
            if kind == "int":
                v = np.clip(np.rint(v), lo, hi)
                cols[k] = [int(x) for x in v]
            else:
                cols[k] = [float(min(max(x, lo), hi)) for x in v]
        for k in keys:
            if space[k][0] == "choice":
                ch = space[k][1]
                idx = np.tile(np.arange(len(ch)), m // len(ch) + 1)[:m]
                cols[k] = [ch[i] for i in rng.permutation(idx)]
        for i in range(m):
            p = {k: cols[k][i] for k in keys}
            kk = variant_key(p)
            if kk not in seen:
                seen.add(kk)
                out.append(p)
                if len(out) >= n:
                    return out
    return out


def build_matrix(series: list) -> dict:
    cols, usable = [], []
    for s in series:
        ok = (s is not None and int(s.get("n_trades") or 0) >= MIN_VARIANT_TRADES
              and len(s.get("dates") if s.get("dates") is not None else []) > 0)
        usable.append(ok)
        if ok:
            d = np.array([np.datetime64(pd.Timestamp(x).date(), "D") for x in s["dates"]],
                         dtype="datetime64[D]")
            cols.append((d, np.asarray(s["returns"], dtype=float)))
        else:
            cols.append(None)
    parts = [c[0] for c in cols if c is not None]
    U = np.unique(np.concatenate(parts)) if parts else np.array([], dtype="datetime64[D]")
    M = np.full((len(U), len(series)), np.nan)
    for j, c in enumerate(cols):
        if c is not None:
            M[np.searchsorted(U, c[0]), j] = c[1]
    return {"dates": U, "M": M}


def _fin(x):
    return float(x) if x is not None and math.isfinite(float(x)) else None


def _dist(a: dict, b: dict, space: dict) -> float:
    s = 0.0
    for k, spec in space.items():
        if spec[0] == "choice":
            s += 0.0 if a.get(k) == b.get(k) else 1.0
        else:
            span = float(spec[2] - spec[1])
            s += ((float(a[k]) - float(b[k])) / span) ** 2
    return math.sqrt(s)


def _space_from(variants: list) -> dict:
    """Infer per-key spec from the variants themselves (select gets no space):
    numeric -> bounds over the drawn values, otherwise choice."""
    space = {}
    for k in sorted(variants[0]):
        vals = [v[k] for v in variants]
        if all(_is_num(x) for x in vals):
            lo, hi = min(vals), max(vals)
            space[k] = ("float", float(lo), float(hi)) if hi > lo else ("choice", [lo])
        else:
            space[k] = ("choice", list(vals))
    return space


def select(variants: list, series: list, *, seed: int, n_bootstrap: int = 5000,
           n_reality: int = 2000, space: dict | None = None) -> dict:
    n = len(variants)
    out = {"decision": None, "reasons": [], "pbo": None, "p_improve": None, "p_reality": None,
           "candidate_idx": None, "candidate": None, "defaults_sharpe": None,
           "candidate_sharpe": None, "grid": []}
    built = build_matrix(series)
    dates, M = built["dates"], built["M"]
    usable = np.array([bool(np.isfinite(M[:, j]).any()) for j in range(n)]) if n else np.array([], bool)
    ntr = [int((s or {}).get("n_trades") or 0) for s in series]
    sh = np.full(n, np.nan)
    rf = np.zeros(len(dates))
    if len(dates) and usable.any():
        rf = rf_daily_for(pd.DatetimeIndex(dates))
        sh = series_sharpe(M.T, np.broadcast_to(rf, M.T.shape))
    med = np.full(n, np.nan)
    score = np.full(n, np.nan)
    out["grid"] = [{"params": variants[i], "sharpe": _fin(sh[i]) if usable[i] else None,
                    "n_trades": ntr[i], "median_oos_rank": None, "score": None,
                    "usable": bool(usable[i])} for i in range(n)]

    def _fill_grid():
        for i in range(n):
            out["grid"][i]["median_oos_rank"] = _fin(med[i])
            out["grid"][i]["score"] = _fin(score[i])

    if n == 0 or not usable[0]:
        out["decision"] = "insufficient"
        out["reasons"].append("defaults_unusable")
        return out
    out["defaults_sharpe"] = _fin(sh[0])
    if int(usable.sum()) < MIN_VARIANTS:
        out["decision"] = "insufficient"
        out["reasons"].append("too_few_variants")
        return out

    uidx = np.flatnonzero(usable)
    cv = mcstats.cscv_pbo(M[:, uidx], rf)
    out["pbo"] = _fin(cv["pbo"])
    if cv["n_splits"]:
        med[uidx] = np.median(cv["oos_rank"], axis=0)
    ok_rank = [i for i in uidx if np.isfinite(med[i])]
    if 0 not in ok_rank:
        out["decision"] = "keep_defaults"
        out["reasons"].append("no_rankable_variant")
        return out

    sp = space or _space_from(variants)
    for i in ok_rank:
        others = sorted((_dist(variants[i], variants[j], sp), j) for j in ok_rank if j != i)
        nb = [j for _, j in others[:N_NEIGHBOURS]]
        score[i] = float(np.mean([med[i]] + [med[j] for j in nb]))
    _fill_grid()

    cands = [i for i in ok_rank if i != 0]
    if not cands:
        out["decision"] = "insufficient"
        out["reasons"].append("too_few_variants")
        return out
    d0 = {i: _dist(variants[i], variants[0], sp) for i in cands}
    c = min(cands, key=lambda i: (-round(score[i], 12), d0[i], i))
    if round(score[0], 12) >= round(score[c], 12):
        out["decision"] = "keep_defaults"
        out["reasons"].append("defaults_are_best")
        return out

    out["candidate_idx"], out["candidate"] = int(c), variants[c]
    out["candidate_sharpe"] = _fin(sh[c])
    bs = paired_bootstrap(dates, M[:, c], dates, M[:, 0], n=n_bootstrap,
                          seed=nulls._subseed(seed, "param_improve"))
    out["p_improve"] = pi = _fin(bs.get("p_beat_bench"))
    rest = [j for j in uidx if j != 0]
    rc = reality_check(M[:, rest] - M[:, [0]], rest.index(c), n=n_reality,
                       seed=nulls._subseed(seed, "param_reality"))
    out["p_reality"] = pr = _fin(rc["p_reality"])

    pbo = out["pbo"]
    if pbo is None or pbo >= PBO_MAX:
        out["reasons"].append(f"pbo={pbo}>={PBO_MAX}")
    if pi is None or pi < P_IMPROVE_MIN:
        out["reasons"].append(f"p_improve={pi}<{P_IMPROVE_MIN}")
    if pr is None or pr > P_REALITY_MAX:
        out["reasons"].append(f"reality_check p_reality={pr}>{P_REALITY_MAX}")
    out["decision"] = "keep_defaults" if out["reasons"] else "candidate"
    return out
