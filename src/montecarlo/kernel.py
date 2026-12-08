"""Replay kernel for the Monte Carlo validation engine.

Re-simulates daily bracket trades (stop / target / time cap) from arbitrary
entry points so null books can be built thousands of times. The oracle is
`unified_backtest.simulate_trade` as `_per_bar_simulate` calls it; this module
reproduces it exactly (same fill, same `_bar_exit` priority incl. gap fill and
double touch, same adverse slippage, same `daily_marks`), but vectorised over
trades: every trade's walk window is gathered into one (n_trades × K) matrix
and the first exit bar is found with one argmax — no pandas in the hot path.

Exit-hook (`strategy_exit:*`) and intraday (`session_close`) exits are
strategy-state dependent and are NOT produced here; callers exclude them.
"""
from __future__ import annotations

import math
import os
import re
from typing import Optional

import numpy as np
import pandas as pd

from backtest.unified_backtest import (
    load_ticker_cost_bps, resolve_cost_model_bps,
)

CHUNK = 4096
_FILL_MODELS = ("same_close", "close", "open")
_COST_CACHE: dict = {}

REASON_NONE, REASON_STOP, REASON_TARGET = 0, 1, 2


class BarStore:
    """All tickers' OHLC packed into flat float64 arrays (built once per
    strategy). Bars are used exactly as given — load them the way the engine
    does (see `engine_prices_loader`) for parity with a run of record."""

    def __init__(self, bars: dict):
        self._pos: dict = {}
        o, h, l, c, d = [], [], [], [], []
        off = 0
        for tkr, df in (bars or {}).items():
            if df is None or not len(df):
                continue
            df = df.sort_index()
            n = len(df)
            idx = pd.DatetimeIndex(df.index)
            d.append(idx.values.astype("datetime64[ns]"))
            o.append(df["open"].to_numpy(dtype=float) if "open" in df.columns
                     else np.full(n, np.nan))
            h.append(df["high"].to_numpy(dtype=float))
            l.append(df["low"].to_numpy(dtype=float))
            c.append(df["close"].to_numpy(dtype=float))
            self._pos[str(tkr)] = (off, n)
            off += n
        cat = (lambda xs, dt: np.concatenate(xs) if xs else np.array([], dtype=dt))
        self.open = cat(o, float)
        self.high = cat(h, float)
        self.low = cat(l, float)
        self.close = cat(c, float)
        self._dates = cat(d, "datetime64[ns]")
        self._days = self._dates.astype("datetime64[D]")

    def __contains__(self, ticker) -> bool:
        return str(ticker) in self._pos

    def span(self, ticker: str) -> Optional[tuple]:
        """(offset, n_bars) in the flat arrays, None when unknown."""
        return self._pos.get(str(ticker))

    def dates(self, ticker: str) -> np.ndarray:
        p = self._pos.get(str(ticker))
        if p is None:
            return np.array([], dtype="datetime64[ns]")
        return self._dates[p[0]:p[0] + p[1]]

    def index_of(self, ticker: str, date) -> Optional[int]:
        p = self._pos.get(str(ticker))
        if p is None:
            return None
        key = np.datetime64(pd.Timestamp(date).normalize().to_datetime64(), "ns")
        ds = self._dates[p[0]:p[0] + p[1]]
        i = int(np.searchsorted(ds, key))
        if i < len(ds) and ds[i] == key:
            return i
        return None


# ── configuration resolution ────────────────────────────────────────────────
def _setting(cfg: dict, key: str, env: str, default: str) -> str:
    v = cfg.get(key)
    return str(v) if v else os.environ.get(env, default)


def _flat_bps(cfg: dict) -> float:
    if cfg.get("slippage_bps") is not None:
        return float(cfg["slippage_bps"])
    m = re.fullmatch(r"flat_([0-9.]+)bps", str(cfg.get("cost_model") or ""))
    if m:
        return float(m.group(1))
    return float(resolve_cost_model_bps(cfg.get("instrument_class") or "equity"))


def _cost_map(cfg: dict) -> Optional[dict]:
    """Per-ticker one-way bps: an injected map wins; a spread_v1 run reads the
    engine's artifact (cached per process) exactly as the engine did."""
    if cfg.get("cost_bps_by_ticker") is not None:
        return cfg["cost_bps_by_ticker"]
    if str(cfg.get("cost_model") or "") == "spread_v1":
        if "spread_v1" not in _COST_CACHE:
            _COST_CACHE["spread_v1"] = load_ticker_cost_bps()
        return _COST_CACHE["spread_v1"]
    return None


def cost_bps_for(tickers, run_config: dict) -> np.ndarray:
    cfg = run_config or {}
    flat = _flat_bps(cfg)
    m = _cost_map(cfg)
    if not m:
        return np.full(len(tickers), flat, dtype=float)
    uniq = {t: float(m.get(t, flat)) for t in set(tickers)}
    return np.array([uniq[t] for t in tickers], dtype=float)


def _direction(x) -> int:
    if isinstance(x, (int, np.integer, float)) and not isinstance(x, bool):
        return 1 if x > 0 else -1
    return 1 if str(x).strip().lower() in ("long", "buy", "1", "+1") else -1


# ── geometry ────────────────────────────────────────────────────────────────
def _level(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v > 0 else None


def geometry_of(trade: dict, max_hold_default: int) -> tuple:
    """(stop_frac, target_frac, max_hold) of a stored trade.

    Stored `signal_stop`/`signal_target` are the levels simulate_trade walked
    (already re-anchored to the fill and override-adjusted), so the fractions
    are their distances from the stored `entry_price`. NaN = that leg absent.
    max_hold: a 'max_hold' exit reveals the trade's own time cap (the open-book
    per-signal hold_cap may sit below the run's max_hold_days); any other exit
    gets `max_hold_default`."""
    d = _direction(trade.get("direction"))
    e = _level(trade.get("entry_price"))
    s = _level(trade.get("signal_stop"))
    t = _level(trade.get("signal_target"))
    sf = tf = float("nan")
    if e is not None:
        if s is not None:
            sf = (e - s) / e if d > 0 else (s - e) / e
        if t is not None:
            tf = (t - e) / e if d > 0 else (e - t) / e
    mh = int(max_hold_default)
    try:
        hd = int(trade.get("holding_days") or 0)
    except (TypeError, ValueError):
        hd = 0
    if trade.get("exit_reason") == "max_hold" and hd > 0:
        mh = hd
    return sf, tf, mh


# ── replay ──────────────────────────────────────────────────────────────────
def replay(store: BarStore, ticker, entry_idx, direction, stop_frac, target_frac,
           max_hold, *, run_config: dict) -> list:
    """Replay n trades. `entry_idx[k]` is the SIGNAL bar's index in
    `store.dates(ticker[k])`; the fill follows the run's fill model
    (same_close: that bar's close, walk from the next bar). Returns one dict
    per trade with simulate_trade's keys plus ticker/direction/entry_*.
    Dates are datetime.date (the engine's stored-trade form)."""
    cfg = run_config or {}
    fill_model = _setting(cfg, "fill_model", "OPENCLAW_BT_FILL_MODEL", "same_close")
    if fill_model not in _FILL_MODELS:
        raise ValueError(f"fill_model must be one of {_FILL_MODELS}, got {fill_model!r}")
    gap_open = _setting(cfg, "gap_fill", "OPENCLAW_BT_GAP_FILL", "level") == "open"
    dt_target = _setting(cfg, "double_touch", "OPENCLAW_BT_DOUBLE_TOUCH", "stop") == "target"

    tickers = [str(t) for t in ticker]
    n = len(tickers)
    if n == 0:
        return []
    ei = np.asarray(entry_idx, dtype=np.int64)
    di = np.where(np.asarray(direction, dtype=float) > 0, 1, -1).astype(np.int64)
    sf = np.asarray(stop_frac, dtype=float)
    tf = np.asarray(target_frac, dtype=float)
    mh = np.maximum(np.asarray(max_hold, dtype=np.int64), 1)
    if not (len(ei) == len(di) == len(sf) == len(tf) == len(mh) == n):
        raise ValueError("replay: input arrays must all have len(ticker)")
    spans = []
    for t in tickers:
        p = store.span(t)
        if p is None:
            raise KeyError(f"replay: no bars for {t!r}")
        spans.append(p)
    off = np.array([p[0] for p in spans], dtype=np.int64)
    ln = np.array([p[1] for p in spans], dtype=np.int64)
    if np.any(ei < 0) or np.any(ei >= ln):
        raise IndexError("replay: entry_idx outside the ticker's bars")
    bps = cost_bps_for(tickers, cfg)

    out: list = []
    for a in range(0, n, CHUNK):
        b = min(n, a + CHUNK)
        out.extend(_replay_chunk(store, tickers[a:b], ei[a:b], di[a:b], sf[a:b], tf[a:b],
                                 mh[a:b], off[a:b], ln[a:b], bps[a:b],
                                 fill_model, gap_open, dt_target))
    return out


def _replay_chunk(store, tickers, ei, d, sf, tf, mh, off, ln, bps,
                  fill_model, gap_open, dt_target) -> list:
    n = len(tickers)
    if fill_model == "same_close":
        fill, w0, px = ei, ei + 1, store.close
    elif fill_model == "close":
        fill, w0, px = ei + 1, ei + 2, store.close
    else:  # open: fill at the next open, the fill bar's own H/L are in the walk
        fill, w0, px = ei + 1, ei + 1, store.open
    no_fill = fill >= ln
    fill_c = np.where(no_fill, ei, fill)
    entry = np.where(no_fill, store.close[off + ei], px[off + fill_c])
    s = bps / 10000.0
    entry_fill = entry * (1.0 + d * s)
    stop = entry * (1.0 - d * sf)
    tgt = entry * (1.0 + d * tf)

    m = np.where(no_fill, 0, np.minimum(mh, np.maximum(ln - w0, 0)))
    K = int(m.max()) if n else 0
    rows = np.arange(n)
    if K > 0:
        k = np.arange(K)
        valid = k[None, :] < m[:, None]
        gi = np.where(valid, off[:, None] + w0[:, None] + k[None, :], 0)
        H, L, O, C = store.high[gi], store.low[gi], store.open[gi], store.close[gi]
        lng = (d > 0)[:, None]
        st, tg = stop[:, None], tgt[:, None]
        t_hit = np.where(lng, H >= tg, L <= tg)
        s_hit = np.where(lng, L <= st, H >= st)
        reason = np.zeros((n, K), dtype=np.int8)
        level = np.full((n, K), np.nan)
        # lowest priority first; later assignments override (= _bar_exit order)
        reason[s_hit] = REASON_STOP
        level = np.where(s_hit, st, level)
        reason[t_hit] = REASON_TARGET
        level = np.where(t_hit, tg, level)
        both = t_hit & s_hit
        dt_r, dt_l = (REASON_TARGET, tg) if dt_target else (REASON_STOP, st)
        reason[both] = dt_r
        level = np.where(both, dt_l, level)
        if gap_open:
            of = np.isfinite(O)
            g_t = of & np.where(lng, O >= tg, O <= tg)
            g_s = of & np.where(lng, O <= st, O >= st)
            reason[g_t] = REASON_TARGET
            level = np.where(g_t, O, level)
            reason[g_s] = REASON_STOP
            level = np.where(g_s, O, level)
        hit = (reason != REASON_NONE) & valid
        has = hit.any(axis=1)
        first = np.argmax(hit, axis=1)
        e = np.where(has, first, np.maximum(m - 1, 0))
        exit_level = np.where(has, level[rows, e], C[rows, e])
        prev = np.concatenate([entry_fill[:, None], C[:, :-1]], axis=1)
        marks = d[:, None] * (C / prev - 1.0)
        exit_fill = exit_level * (1.0 - d * s)
        marks[rows, e] = d * (exit_fill / prev[rows, e] - 1.0)
        pnl = d * (exit_fill - entry_fill) / entry_fill
        keep = np.arange(K)[None, :] <= e[:, None]      # ragged: bars up to the exit
        keep[m == 0] = False
        mdays = store._days[gi[keep]].tolist()
        mvals = marks[keep].tolist()
        starts = np.concatenate([[0], np.cumsum(keep.sum(axis=1))]).tolist()
        rcode = np.where(has, reason[rows, e], REASON_NONE)
    else:
        e = np.zeros(n, dtype=np.int64)
        has = np.zeros(n, dtype=bool)

    fill_days = store._days[off + fill_c].tolist()
    out = []
    for j in range(n):
        dirs = "long" if d[j] > 0 else "short"
        if m[j] == 0:  # simulate_trade's bars_future.empty stub
            out.append({"ticker": tickers[j], "direction": dirs,
                        "entry_date": fill_days[j], "entry_price": float(entry[j]),
                        "exit_date": fill_days[j], "exit_price": float(entry[j]),
                        "exit_reason": "end_of_data", "holding_days": 0,
                        "pnl_pct": 0.0, "daily_marks": []})
            continue
        ej = int(e[j])
        if has[j]:
            why = "stop" if rcode[j] == REASON_STOP else "target"
        else:
            why = "max_hold" if m[j] == mh[j] else "end_of_data"
        out.append({"ticker": tickers[j], "direction": dirs,
                    "entry_date": fill_days[j], "entry_price": float(entry[j]),
                    "exit_date": mdays[starts[j + 1] - 1], "exit_price": float(exit_fill[j]),
                    "exit_reason": why, "holding_days": ej + 1,
                    "pnl_pct": float(pnl[j]),
                    "daily_marks": list(zip(mdays[starts[j]:starts[j + 1]],
                                            mvals[starts[j]:starts[j + 1]]))})
    return out


def engine_prices_loader(path=None):
    """prices loader for `series.load_strategy_series(prices_loader=...)` that
    mirrors `unified_backtest.load_prices_panels`: quarantined (ticker, date)
    rows dropped and OHLC rounded through float32, as the engine's bracket
    walk saw them. Reads the data_quarantine table (DB) on first use."""
    from montecarlo.series import default_prices_loader
    base = default_prices_loader(path)

    def _load(tickers):
        p = base(tickers)
        if p is None or not len(p):
            return p
        from pipeline.quarantine_filter import filter_quarantined
        p = filter_quarantined(p, "prices.parquet")
        for col in ("open", "high", "low", "close"):
            p[col] = p[col].astype(np.float32).astype(np.float64)
        return p
    return _load
