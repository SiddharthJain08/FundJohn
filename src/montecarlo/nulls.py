"""Random-entry null models for the Monte Carlo validation engine ("is it luck").

For a row's real book of trades, builds N random books with the same
structure, replays every book through the kernel (`montecarlo.kernel.replay`)
and ranks the real book's Sharpe among the null Sharpes.

* Timing null (spec §6.3, structure-preserving): every distinct real SIGNAL
  date moves with all its trades, as one block, to a date drawn without
  replacement from the window dates sharing the block's `entry_regime`.
  Tickers, directions, geometry and per-date counts are unchanged; a trade
  whose ticker has no bar on the new date is dropped (counted).
* Selection null: dates, directions and geometry fixed; each trade's ticker is
  drawn uniformly from the tickers the strategy traded within ±365 days of
  that signal date that have a bar on that date (so nothing is dropped).

Both sides are built identically (controller ruling a): the real Sharpe is the
real (possibly subsampled) trades replayed through the kernel from their own
entries, and every Sharpe comes from `book_sharpe` — proven equal to
`unified_backtest.aggregate_metrics` by tests/montecarlo/test_nulls.py.
"""
from __future__ import annotations

import math
from datetime import date as _date
import zlib
from collections import Counter
from typing import Optional

import numpy as np
import pandas as pd

from backtest.risk_free import rf_daily_for
from montecarlo.bootstrap import series_sharpe
from montecarlo.kernel import _direction, _setting, geometry_of, replay

HOOK_PREFIX = "strategy_exit"
HOOK_SKIP_FRAC = 0.01
MIN_SELECTION_TICKERS = 5
SELECTION_WINDOW_DAYS = 365
DEFAULT_MAX_HOLD = 21          # unified_backtest.DEFAULT_MAX_HOLD_DAYS
_SHIFT = {"same_close": 0, "close": 1, "open": 1}   # fill bar - signal bar
_NO_REGIME = "__none__"


def _subseed(seed: int, purpose: str) -> int:
    return zlib.crc32(f"{seed}:{purpose}".encode())


def _is_hook(t: dict) -> bool:
    return str(t.get("exit_reason") or "").startswith(HOOK_PREFIX)


def _ts(x) -> Optional[pd.Timestamp]:
    if x is None:
        return None
    try:
        v = pd.Timestamp(x)
    except (TypeError, ValueError):
        return None
    return None if pd.isna(v) else v.normalize()


# ── Sharpe of a replayed book ───────────────────────────────────────────────
def book_sharpe(replayed: list, u_ord: np.ndarray, rf_u: np.ndarray) -> float:
    """Engine Sharpe of a replayed book, unrounded (NaN when undefined).

    Mirrors aggregate_metrics → _portfolio_daily_returns on kernel output:
    trades with non-finite pnl_pct or holding_days <= 0 are skipped,
    non-finite marks dropped, each date's return is the equal-weight mean of
    the marks booked on it, then excess Sharpe with the per-date rf
    (`rf_u` = rf_daily_for over the store calendar `u_ord`, toordinal ints)."""
    ok = [t for t in replayed
          if (t.get("holding_days") or 0) > 0 and t.get("daily_marks")
          and math.isfinite(float(t.get("pnl_pct", float("nan"))))]
    if not ok:
        return float("nan")
    pairs = [m for t in ok for m in t["daily_marks"]]
    if not pairs:
        return float("nan")
    ds, rs = zip(*pairs)
    days = np.fromiter(map(_date.toordinal, ds), dtype=np.int64, count=len(ds))
    vals = np.array(rs, dtype=float)
    fin = np.isfinite(vals)
    days, vals = days[fin], vals[fin]
    if days.size == 0:
        return float("nan")
    uniq, inv = np.unique(days, return_inverse=True)
    rets = np.bincount(inv, weights=vals) / np.bincount(inv)
    if rets.size < 2:
        return float("nan")
    pos = np.searchsorted(u_ord, uniq)
    pos = np.clip(pos, 0, len(u_ord) - 1)
    if not np.array_equal(u_ord[pos], uniq):
        raise ValueError("book_sharpe: mark date outside the store calendar")
    return float(series_sharpe(rets[None, :], rf_u[pos][None, :])[0])


# ── per-row context ────────────────────────────────────────────────────────
class _Ctx:
    """Everything a row's null books share, built once: the store's union
    calendar, per-ticker calendar→bar maps, the replayable real trades as
    arrays (signal date, ticker id, direction, geometry, regime)."""

    def __init__(self, trades: list, store, run_config: dict):
        cfg = run_config or {}
        self.cfg = cfg
        fm = _setting(cfg, "fill_model", "OPENCLAW_BT_FILL_MODEL", "same_close")
        self.shift = _SHIFT.get(fm, 0)
        mh_default = int(cfg.get("max_hold_days") or DEFAULT_MAX_HOLD)
        self.store = store

        self.trades = list(trades)
        self.n_total = len(self.trades)
        self.hook = np.array([_is_hook(t) for t in self.trades], dtype=bool)

        names = sorted({str(t.get("ticker")) for t in self.trades
                        if t.get("ticker") is not None and str(t.get("ticker")) in store})
        self.names = np.array(names, dtype=object)
        tid_of = {nm: i for i, nm in enumerate(names)}
        all_days = [store.dates(nm).astype("datetime64[D]") for nm in names]
        U = np.unique(np.concatenate(all_days)) if all_days else np.array([], "datetime64[D]")
        self.U = U
        self.u_ord = (U.astype(np.int64) + 719163).astype(np.int64)  # epoch → ordinal
        self.rf_u = (rf_daily_for(pd.DatetimeIndex(U)) if len(U)
                     else np.array([], dtype=float))
        # tick_pos[tid, upos] = the ticker's local bar index, -1 when absent
        self.tick_pos = np.full((len(names), len(U)), -1, dtype=np.int32)
        self.loc2u = []
        for i, ds in enumerate(all_days):
            up = np.searchsorted(U, ds)
            self.tick_pos[i, up] = np.arange(len(ds), dtype=np.int32)
            self.loc2u.append(up)

        tid, sig_u, sig_loc, dirs, sf, tf, mh, reg, idx = ([] for _ in range(9))
        for k, t in enumerate(self.trades):
            nm = str(t.get("ticker"))
            ed = _ts(t.get("entry_date"))
            if nm not in tid_of or ed is None:
                continue
            i = tid_of[nm]
            key = np.datetime64(ed.to_datetime64(), "D")
            up = int(np.searchsorted(U, key))
            if up >= len(U) or U[up] != key:
                continue
            fill_loc = int(self.tick_pos[i, up])
            s_loc = fill_loc - self.shift
            if fill_loc < 0 or s_loc < 0:
                continue
            g = geometry_of(t, mh_default)
            tid.append(i)
            sig_loc.append(s_loc)
            sig_u.append(int(self.loc2u[i][s_loc]))
            dirs.append(_direction(t.get("direction")))
            sf.append(g[0]); tf.append(g[1]); mh.append(g[2])
            r = t.get("entry_regime")
            reg.append(str(r) if r not in (None, "") else None)
            idx.append(k)
        self.idx = np.array(idx, dtype=np.int64)          # into self.trades
        self.tid = np.array(tid, dtype=np.int64)
        self.sig_u = np.array(sig_u, dtype=np.int64)
        self.sig_loc = np.array(sig_loc, dtype=np.int64)
        self.dir = np.array(dirs, dtype=np.int64)
        self.sf = np.array(sf, dtype=float)
        self.tf = np.array(tf, dtype=float)
        self.mh = np.array(mh, dtype=np.int64)
        self.reg = reg

    @property
    def n(self) -> int:
        return len(self.tid)

    def replay_at(self, keep: np.ndarray, tid: np.ndarray, loc: np.ndarray) -> list:
        """Replay the replayable trades selected by `keep` with ticker ids `tid`
        and signal bar indices `loc` (both already restricted to keep)."""
        if not len(tid):
            return []
        return replay(self.store, self.names[tid].tolist(), loc, self.dir[keep],
                      self.sf[keep], self.tf[keep], self.mh[keep], run_config=self.cfg)

    def sharpe(self, replayed: list) -> float:
        return book_sharpe(replayed, self.u_ord, self.rf_u)

    def window_mask(self) -> np.ndarray:
        m = np.ones(len(self.U), dtype=bool)
        lo, hi = _ts(self.cfg.get("start_date")), _ts(self.cfg.get("end_date"))
        if lo is not None:
            m &= self.U >= np.datetime64(lo.to_datetime64(), "D")
        if hi is not None:
            m &= self.U <= np.datetime64(hi.to_datetime64(), "D")
        return m


def _replay_real(ctx: _Ctx) -> list:
    keep = np.ones(ctx.n, dtype=bool)
    return ctx.replay_at(keep, ctx.tid, ctx.sig_loc)


def _kernel_match(ctx: _Ctx, replayed: list) -> Optional[float]:
    """Share of non-hook trades whose replay reproduces the stored exit date
    and reason. Unreplayable non-hook trades count as misses."""
    non_hook = int((~ctx.hook).sum())
    if non_hook == 0:
        return None
    hits = 0
    for k, out in zip(ctx.idx, replayed):
        t = ctx.trades[k]
        if ctx.hook[k]:
            continue
        if (out["exit_reason"] == str(t.get("exit_reason"))
                and _ts(out["exit_date"]) == _ts(t.get("exit_date"))):
            hits += 1
    return hits / non_hook


# ── timing null ─────────────────────────────────────────────────────────────
def _timing_plan(ctx: _Ctx, regimes: pd.Series):
    """(block_of_trade, groups) where groups = [(block ids, candidate upos)]."""
    blocks, block_of = np.unique(ctx.sig_u, return_inverse=True)
    reg_u = pd.Series(regimes).copy() if regimes is not None else pd.Series(dtype=object)
    if len(reg_u):
        reg_u.index = pd.DatetimeIndex(pd.to_datetime(reg_u.index)).normalize()
        reg_u = reg_u[~reg_u.index.duplicated(keep="last")]
    lab_u = reg_u.reindex(pd.DatetimeIndex(ctx.U)).to_numpy(dtype=object) \
        if len(ctx.U) else np.array([], dtype=object)
    lab_u = np.array([_NO_REGIME if (x is None or (isinstance(x, float) and math.isnan(x)))
                      else str(x) for x in lab_u], dtype=object)
    # a block's regime = its trades' stored entry_regime (mode); the regime
    # series fills in a trade that has none
    votes: dict = {}
    for j, b in enumerate(block_of):
        r = ctx.reg[j] if ctx.reg[j] is not None else lab_u[ctx.sig_u[j]]
        votes.setdefault(int(b), Counter())[r] += 1
    block_reg = np.array([votes[b].most_common(1)[0][0] for b in range(len(blocks))],
                         dtype=object)
    win = ctx.window_mask()
    groups = []
    for r in sorted(set(block_reg.tolist())):
        bids = np.flatnonzero(block_reg == r)
        cand = np.flatnonzero(win & (lab_u == r))
        cand = np.union1d(cand, blocks[bids])     # real dates are always candidates
        groups.append((bids, cand))
    return block_of, len(blocks), groups


def _timing(ctx: _Ctx, regimes, n: int, seed: int):
    sh = np.full(n, np.nan)
    drop = np.zeros(n)
    if ctx.n == 0:
        return sh, drop, False
    block_of, n_blocks, groups = _timing_plan(ctx, regimes)
    rng = np.random.default_rng(seed)
    fallback = False
    new_block_u = np.empty(n_blocks, dtype=np.int64)
    for i in range(n):
        for bids, cand in groups:
            rep = len(bids) > len(cand)
            fallback |= rep
            new_block_u[bids] = rng.choice(cand, size=len(bids), replace=rep)
        nu = new_block_u[block_of]
        loc = ctx.tick_pos[ctx.tid, nu].astype(np.int64)
        keep = loc >= 0
        drop[i] = 1.0 - keep.mean()
        sh[i] = ctx.sharpe(ctx.replay_at(keep, ctx.tid[keep], loc[keep]))
    return sh, drop, fallback


# ── selection null ──────────────────────────────────────────────────────────
def _selection_plan(ctx: _Ctx):
    """Flat candidate ticker ids with per-trade (offset, length): tickers the
    strategy traded within ±365 calendar days of the trade's signal date that
    have a bar on that date."""
    dates, date_of = np.unique(ctx.sig_u, return_inverse=True)
    t_ord = ctx.u_ord[ctx.sig_u]
    order = np.argsort(t_ord, kind="stable")
    so, stid = t_ord[order], ctx.tid[order]
    flat, offs, lens = [], np.zeros(len(dates), np.int64), np.zeros(len(dates), np.int64)
    pos = 0
    for k, u in enumerate(dates):
        o = ctx.u_ord[u]
        a = np.searchsorted(so, o - SELECTION_WINDOW_DAYS, side="left")
        b = np.searchsorted(so, o + SELECTION_WINDOW_DAYS, side="right")
        cand = np.unique(stid[a:b])
        cand = cand[ctx.tick_pos[cand, u] >= 0]
        flat.append(cand)
        offs[k], lens[k] = pos, len(cand)
        pos += len(cand)
    flat = np.concatenate(flat) if flat else np.array([], np.int64)
    return flat, offs[date_of], lens[date_of]


def _selection(ctx: _Ctx, n: int, seed: int) -> np.ndarray:
    sh = np.full(n, np.nan)
    flat, off, ln = _selection_plan(ctx)
    rng = np.random.default_rng(seed)
    has = ln > 0                 # always true for replayable trades (own ticker)
    for i in range(n):
        u = rng.random(ctx.n)
        pick = np.minimum((u * ln).astype(np.int64), np.maximum(ln - 1, 0))
        tid = np.where(has, flat[np.minimum(off + pick, max(len(flat) - 1, 0))], -1)
        loc = np.where(has, ctx.tick_pos[np.maximum(tid, 0), ctx.sig_u], -1).astype(np.int64)
        keep = loc >= 0
        sh[i] = ctx.sharpe(ctx.replay_at(keep, tid[keep], loc[keep]))
    return sh


def _n_distinct(ctx: _Ctx) -> int:
    return len(np.unique(ctx.tid)) if ctx.n else 0


# ── public API ──────────────────────────────────────────────────────────────
def timing_null(row_trades, store, regimes: pd.Series, run_config, *, n: int,
                seed: int) -> np.ndarray:
    """n timing-null Sharpes (NaN = undefined book)."""
    ctx = _Ctx(row_trades, store, run_config)
    return _timing(ctx, regimes, n, seed)[0]


def selection_null(row_trades, store, run_config, *, n: int, seed: int
                   ) -> Optional[np.ndarray]:
    """n selection-null Sharpes; None when the book has < 5 distinct tickers."""
    ctx = _Ctx(row_trades, store, run_config)
    if _n_distinct(ctx) < MIN_SELECTION_TICKERS:
        return None
    return _selection(ctx, n, seed)


def luck_p(real_sharpe, null_sharpes) -> Optional[float]:
    """(1 + #{null >= real}) / (1 + n_valid); None when undefined."""
    if real_sharpe is None or not math.isfinite(float(real_sharpe)):
        return None
    v = np.asarray(null_sharpes, dtype=float)
    v = v[np.isfinite(v)]
    if v.size == 0:
        return None
    return float((1 + int((v >= float(real_sharpe)).sum())) / (1 + v.size))


def subsample(trades, max_trades: int, seed: int) -> list:
    """Stratified (entry_regime × entry year) sample of at most max_trades,
    proportional allocation with every stratum kept non-empty (when there are
    no more strata than max_trades). Original order preserved; seed-stable."""
    trades = list(trades)
    N = len(trades)
    if N <= max_trades:
        return trades
    keys = []
    for t in trades:
        d = _ts(t.get("entry_date"))
        keys.append((str(t.get("entry_regime") or ""), d.year if d is not None else 0))
    strata: dict = {}
    for i, k in enumerate(keys):
        strata.setdefault(k, []).append(i)
    order = sorted(strata)
    sizes = np.array([len(strata[k]) for k in order], dtype=np.int64)
    rng = np.random.default_rng(seed)
    if len(order) > max_trades:
        chosen = set(rng.choice(len(order), size=max_trades, replace=False).tolist())
        quota = np.array([1 if j in chosen else 0 for j in range(len(order))])
    else:
        exact = sizes * max_trades / N
        quota = np.maximum(1, np.floor(exact).astype(np.int64))
        quota = np.minimum(quota, sizes)
        rem = exact - np.floor(exact)
        while quota.sum() > max_trades:          # trim largest quotas (keep >= 1)
            j = int(np.argmax(np.where(quota > 1, quota, -1)))
            quota[j] -= 1
        for j in np.argsort(-rem, kind="stable"):
            if quota.sum() >= max_trades:
                break
            if quota[j] < sizes[j]:
                quota[j] += 1
        while quota.sum() < max_trades:          # rounding residue
            j = int(np.argmax(sizes - quota))
            quota[j] += 1
    pick = []
    for j, k in enumerate(order):
        if quota[j]:
            pick.extend(rng.choice(strata[k], size=int(quota[j]), replace=False).tolist())
    return [trades[i] for i in sorted(pick)]


def _fin(x) -> Optional[float]:
    return float(x) if x is not None and math.isfinite(float(x)) else None


def run_nulls(row, store, regimes, run_config, *, n: int, max_trades: int,
              seed: int) -> dict:
    """Null verdict inputs for one Row (verdicts are decided downstream)."""
    trades = list(row.trades or [])
    hook_frac = (sum(_is_hook(t) for t in trades) / len(trades)) if trades else 0.0
    sub = len(trades) > max_trades
    if sub:
        trades = subsample(trades, max_trades, _subseed(seed, "subsample"))
    ctx = _Ctx(trades, store, run_config)
    real = _replay_real(ctx)
    real_sh = _fin(ctx.sharpe(real)) if real else None
    out = {"p_timing": None, "p_selection": None, "p_luck": None, "n_nulls_run": 0,
           "dropped_frac": None, "subsampled": sub,
           "kernel_match": _kernel_match(ctx, real), "hook_frac": hook_frac,
           "real_sharpe_kernel": real_sh, "null_mean": None, "null_sd": None}
    if hook_frac > HOOK_SKIP_FRAC or ctx.n == 0:
        return out
    t_sh, t_drop, _ = _timing(ctx, regimes, n, _subseed(seed, "timing"))
    ps = [luck_p(real_sh, t_sh)]
    out["p_timing"] = ps[0]
    out["n_nulls_run"] = 1
    out["dropped_frac"] = float(t_drop.mean())
    fin = t_sh[np.isfinite(t_sh)]
    if fin.size:
        out["null_mean"] = float(fin.mean())
        out["null_sd"] = float(fin.std(ddof=1)) if fin.size > 1 else None
    if _n_distinct(ctx) >= MIN_SELECTION_TICKERS:
        s_sh = _selection(ctx, n, _subseed(seed, "selection"))
        out["p_selection"] = luck_p(real_sh, s_sh)
        out["n_nulls_run"] = 2
        ps.append(out["p_selection"])
    valid = [p for p in ps if p is not None]
    if valid:
        out["p_luck"] = min(1.0, min(valid) * out["n_nulls_run"])
    return out
