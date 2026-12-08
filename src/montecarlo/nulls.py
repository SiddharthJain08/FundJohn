"""Random-entry null models for the Monte Carlo validation engine ("is it luck").

For a row's real book of trades, builds N random books with the same
structure, replays every book through the kernel (`montecarlo.kernel.replay`)
and ranks the real book's Sharpe among the null Sharpes.

* Timing null: ONE circular shift k per book along the row's clock (the
  run window's trading days; for a regime cell only the days in that regime),
  k ~ U[h, L−h] with h = max(5, median holding_days) — the book's rhythm
  (spacing / clumping in clock time) is preserved exactly. A trade whose
  ticker has no bar on the shifted date is dropped (counted).
* Selection null: dates, directions and geometry fixed; each trade's ticker is
  drawn uniformly from the tickers the strategy traded within ±365 days of
  that signal date that have a bar on that date.
* Joint null (the gate, p_luck = p_joint): the shift AND the ticker redraw
  around the shifted date. Timing / selection alone are diagnostics.
* Every family stops sequentially (Besag–Clifford, h_stop = 30).

Both sides are built identically (controller ruling a): the real Sharpe is the
real (possibly subsampled) trades replayed through the kernel from their own
entries, and every Sharpe comes from `book_sharpe` — proven equal to
`unified_backtest.aggregate_metrics` by tests/montecarlo/test_nulls.py.
"""
from __future__ import annotations

import math
from datetime import date as _date
import zlib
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
H_STOP = 30                    # Besag–Clifford stop count
MAX_REDRAW = 50                # same-date duplicate redraw rounds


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


# ── full-row pass: kernel parity + engine-exact real series ────────────────
def _accumulate(replayed: list, acc: dict) -> None:
    """Add a replayed chunk to per-date [sum, count] exactly as
    aggregate_metrics → _portfolio_daily_returns books it: non-finite-pnl
    trades and holding_days <= 0 skipped, non-finite marks dropped, marks on
    their day (smear fallback for a mark-less trade). Sums are sequential in
    trade order, so the per-date mean is bit-identical to the engine's
    sum(list) / len(list)."""
    from backtest.unified_backtest import _is_finite_pnl
    for t in replayed:
        if not _is_finite_pnl(t):
            continue
        hold = int(t.get("holding_days") or 0)
        if hold <= 0:
            continue
        marks = t.get("daily_marks")
        if marks:
            pts = ((pd.Timestamp(d), float(r)) for d, r in marks)
        else:
            start = pd.Timestamp(t["entry_date"])
            per = float(t["pnl_pct"]) / hold
            pts = ((start + pd.Timedelta(days=i), per) for i in range(1, hold + 1))
        for d, r in pts:
            if not math.isfinite(r):
                continue
            c = acc.get(d)
            if c is None:
                acc[d] = [r, 1]
            else:
                c[0] += r
                c[1] += 1


def _full_row(ctx: _Ctx, chunk: int):
    """Replay the whole row in chunks of `chunk` trades, never holding more
    than one chunk's marks. Returns (kernel_match, mismatch_by_reason,
    real_dates, real_returns, replayed-if-single-chunk-else-None).

    kernel_match: share of non-hook trades whose replay reproduces the stored
    exit date AND reason; unreplayable non-hook trades are misses (keyed by
    their stored reason in mismatch_by_reason)."""
    chunk = max(1, int(chunk))
    hit = np.zeros(ctx.n_total, dtype=bool)
    acc: dict = {}
    single = None
    for a in range(0, ctx.n, chunk):
        sl = slice(a, a + chunk)
        keep = np.zeros(ctx.n, dtype=bool)
        keep[sl] = True
        rep = ctx.replay_at(keep, ctx.tid[sl], ctx.sig_loc[sl])
        for k, out in zip(ctx.idx[sl], rep):
            t = ctx.trades[k]
            hit[k] = (out["exit_reason"] == str(t.get("exit_reason"))
                      and _ts(out["exit_date"]) == _ts(t.get("exit_date")))
        _accumulate(rep, acc)
        single = rep if ctx.n <= chunk else None
        del rep
    non_hook = int((~ctx.hook).sum())
    km = float(hit[~ctx.hook].sum()) / non_hook if non_hook else None
    miss: dict = {}
    for k in np.flatnonzero(~hit & ~ctx.hook):
        r = str(ctx.trades[k].get("exit_reason"))
        miss[r] = miss.get(r, 0) + 1
    dates = sorted(acc)
    rets = np.array([acc[d][0] / acc[d][1] for d in dates], dtype=float)
    return km, miss, dates, rets, single


# ── clock (timing) ──────────────────────────────────────────────────────────
def _labels(ctx: _Ctx, regimes) -> np.ndarray:
    if regimes is None or not len(regimes) or not len(ctx.U):
        return np.full(len(ctx.U), _NO_REGIME, dtype=object)
    r = pd.Series(regimes).copy()
    r.index = pd.DatetimeIndex(pd.to_datetime(r.index)).normalize()
    r = r[~r.index.duplicated(keep="last")]
    lab = r.reindex(pd.DatetimeIndex(ctx.U)).to_numpy(dtype=object)
    return np.array([_NO_REGIME if (x is None or (isinstance(x, float) and math.isnan(x)))
                     else str(x) for x in lab], dtype=object)


class _Clock:
    """Ordered calendar positions the timing null shifts along: the run
    window's trading days (ALL row) or only those in the row's regime."""

    def __init__(self, ctx: _Ctx, regimes, regime: Optional[str]):
        win = ctx.window_mask()
        if regime and regime != "ALL":
            win &= _labels(ctx, regimes) == str(regime)
        self.pos = np.flatnonzero(win)                 # U positions, ascending
        self.L = len(self.pos)
        hd = [float(ctx.trades[k].get("holding_days") or 0) for k in ctx.idx]
        self.h = int(max(5, math.ceil(float(np.median(hd))) if hd else 5))
        # a real signal date maps to its clock slot; one that is off the clock
        # (outside the window / regime) takes the next slot (wrapping)
        c = np.searchsorted(self.pos, ctx.sig_u) if self.L else np.zeros(ctx.n, np.int64)
        self.n_off = int(np.sum((c >= self.L) | (self.pos[np.minimum(c, max(self.L - 1, 0))]
                                                 != ctx.sig_u))) if self.L else ctx.n
        self.cpos = c % self.L if self.L else c
        self.reason = (None if self.L >= 4 * self.h else
                       f"clock too short for timing null (L={self.L} < 4h={4 * self.h})")

    def draw(self, rng) -> int:
        return int(rng.integers(self.h, self.L - self.h + 1))

    def shifted(self, k: int) -> np.ndarray:
        return self.pos[(self.cpos + k) % self.L]


# ── selection pools ─────────────────────────────────────────────────────────
class _Pools:
    """For a calendar position u: tickers the strategy traded within ±365
    calendar days of U[u] that have a bar on U[u] (flat int32 + off/len)."""

    def __init__(self, ctx: _Ctx, positions: np.ndarray):
        t_ord = ctx.u_ord[ctx.sig_u]
        order = np.argsort(t_ord, kind="stable")
        so, stid = t_ord[order], ctx.tid[order]
        self.off = np.zeros(len(ctx.U), np.int64)
        self.len = np.zeros(len(ctx.U), np.int64)
        flat, p = [], 0
        for u in np.unique(positions):
            o = ctx.u_ord[u]
            a = np.searchsorted(so, o - SELECTION_WINDOW_DAYS, side="left")
            b = np.searchsorted(so, o + SELECTION_WINDOW_DAYS, side="right")
            cand = np.unique(stid[a:b])
            cand = cand[ctx.tick_pos[cand, u] >= 0].astype(np.int32)
            flat.append(cand)
            self.off[u], self.len[u] = p, len(cand)
            p += len(cand)
        self.flat = np.concatenate(flat) if flat else np.array([], np.int32)

    def draw(self, rng, upos: np.ndarray) -> np.ndarray:
        """One ticker id per trade (-1 when the pool is empty)."""
        u = rng.random(len(upos))
        ln, off = self.len[upos], self.off[upos]
        pick = off + np.minimum((u * ln).astype(np.int64), np.maximum(ln - 1, 0))
        if not len(self.flat):
            return np.full(len(upos), -1, np.int64)
        tid = np.where(ln > 0, self.flat[np.minimum(pick, len(self.flat) - 1)], -1
                       ).astype(np.int64)
        # A book holds a ticker at most once per signal date (as real books
        # do): redraw same-date duplicates while the pool has room.
        nt = int(self.flat.max()) + 2
        inv = np.unique(upos, return_inverse=True)[1]
        room = (np.bincount(inv)[inv] <= ln) & (ln > 0)
        for _ in range(MAX_REDRAW):
            key = upos * nt + (tid + 1)
            order = np.argsort(key, kind="stable")
            dup = np.zeros(len(key), dtype=bool)
            dup[order[1:]] = key[order[1:]] == key[order[:-1]]
            dup &= room
            if not dup.any():
                break
            j = np.flatnonzero(dup)
            u = rng.random(len(j))
            tid[j] = self.flat[off[j] + np.minimum((u * ln[j]).astype(np.int64), ln[j] - 1)]
        return tid


# ── one null book ───────────────────────────────────────────────────────────
def _null_book(ctx: _Ctx, rng, clock: Optional[_Clock], pools: Optional[_Pools]):
    """(sharpe, dropped share). Draw order per book: shift k, then tickers."""
    upos = ctx.sig_u if clock is None else clock.shifted(clock.draw(rng))
    tid = ctx.tid if pools is None else pools.draw(rng, upos)
    loc = np.where(tid >= 0, ctx.tick_pos[np.maximum(tid, 0), upos], -1).astype(np.int64)
    keep = loc >= 0
    return ctx.sharpe(ctx.replay_at(keep, tid[keep], loc[keep])), 1.0 - keep.mean()


def _sequential(ctx: _Ctx, real: Optional[float], n: int, seed: int, clock, pools,
                h_stop: int = H_STOP):
    """Besag–Clifford sequential Monte Carlo p. Books are simulated one at a
    time in a fixed draw order; stop when h_stop null Sharpes >= real
    (p = h_stop / n_valid), else at n (p = (1 + count) / (1 + n_valid)).
    real None ⇒ the cap is simulated, p None. Returns (p, sharpes, drops)."""
    rng = np.random.default_rng(seed)
    sh, dr = [], []
    count = valid = 0
    for _ in range(n):
        s, d = _null_book(ctx, rng, clock, pools)
        sh.append(s); dr.append(d)
        if real is not None and math.isfinite(s):
            valid += 1
            if s >= real:
                count += 1
                if count >= h_stop:
                    return h_stop / valid, np.array(sh), np.array(dr)
    p = None if real is None or valid == 0 else (1 + count) / (1 + valid)
    return p, np.array(sh), np.array(dr)


def _n_distinct(ctx: _Ctx) -> int:
    return len(np.unique(ctx.tid)) if ctx.n else 0


# ── public API ──────────────────────────────────────────────────────────────
def timing_null(row_trades, store, regimes: pd.Series, run_config, *, n: int,
                seed: int, regime: Optional[str] = None) -> Optional[np.ndarray]:
    """n circular-shift timing-null Sharpes (NaN = undefined book); None when
    the clock is too short. regime None/'ALL' = full window calendar."""
    ctx = _Ctx(row_trades, store, run_config)
    clock = _Clock(ctx, regimes, regime)
    if ctx.n == 0 or clock.reason:
        return None
    return _sequential(ctx, None, n, seed, clock, None)[1]


def selection_null(row_trades, store, run_config, *, n: int, seed: int
                   ) -> Optional[np.ndarray]:
    """n selection-null Sharpes; None when the book has < 5 distinct tickers."""
    ctx = _Ctx(row_trades, store, run_config)
    if _n_distinct(ctx) < MIN_SELECTION_TICKERS:
        return None
    return _sequential(ctx, None, n, seed, None, _Pools(ctx, ctx.sig_u))[1]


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
    """Null verdict inputs for one Row (verdicts are decided downstream).

    p_luck = p_joint (circular shift on the row's clock + ticker redraw around
    the shifted date; shift only when < 5 distinct tickers). p_timing and
    p_selection are diagnostics on n_diag = max(100, n // 5) books."""
    trades = list(row.trades or [])
    hook_frac = (sum(_is_hook(t) for t in trades) / len(trades)) if trades else 0.0
    full = _Ctx(trades, store, run_config)
    km, miss, real_dates, real_returns, full_rep = _full_row(full, max_trades)
    out = {"p_luck": None, "p_joint": None, "p_timing": None, "p_selection": None,
           "n_nulls_run": 0, "dropped_frac": None, "subsampled": False,
           "kernel_match": km, "hook_frac": hook_frac, "mismatch_by_reason": miss,
           "real_sharpe_kernel": None, "null_mean": None, "null_sd": None,
           "real_dates": real_dates, "real_returns": real_returns, "reason": None,
           "off_clock_frac": None}
    if len(trades) > max_trades:
        out["subsampled"] = True
        del full
        ctx = _Ctx(subsample(trades, max_trades, _subseed(seed, "subsample")),
                   store, run_config)
        rep = _replay_real(ctx)
    else:                                   # one chunk = the whole row
        ctx, rep = full, full_rep
    real_sh = _fin(ctx.sharpe(rep)) if rep else None
    del rep
    out["real_sharpe_kernel"] = real_sh
    if hook_frac > HOOK_SKIP_FRAC:
        out["reason"] = f"hook exits {hook_frac:.3f} > {HOOK_SKIP_FRAC}"
        return out
    if ctx.n == 0:
        out["reason"] = "no replayable trades"
        return out
    if real_sh is None:
        out["reason"] = "real kernel Sharpe undefined"
        return out

    clock = _Clock(ctx, regimes, getattr(row, "regime", None))
    # share of real signal dates that are not on the row's clock (outside the
    # window / the row's regime label) — the timing null remaps them silently
    out["off_clock_frac"] = float(clock.n_off) / ctx.n if ctx.n else None
    sel_ok = _n_distinct(ctx) >= MIN_SELECTION_TICKERS
    n_diag = max(100, n // 5)
    if sel_ok:
        need = ctx.sig_u if clock.reason else np.union1d(ctx.sig_u, clock.pos)
        pools = _Pools(ctx, need)
        out["p_selection"] = _sequential(ctx, real_sh, n_diag, _subseed(seed, "selection"),
                                         None, pools)[0]
    else:
        pools = None
    if clock.reason:
        out["reason"] = clock.reason
        return out
    out["p_timing"] = _sequential(ctx, real_sh, n_diag, _subseed(seed, "timing"),
                                  clock, None)[0]
    p, sh, dr = _sequential(ctx, real_sh, n, _subseed(seed, "joint"), clock, pools)
    out["p_joint"] = out["p_luck"] = p
    out["n_nulls_run"] = int(len(sh))
    out["dropped_frac"] = float(dr.mean()) if len(dr) else None
    fin = sh[np.isfinite(sh)]
    if fin.size:
        out["null_mean"] = float(fin.mean())
        out["null_sd"] = float(fin.std(ddof=1)) if fin.size > 1 else None
    return out
