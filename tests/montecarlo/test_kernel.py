"""Replay kernel vs the engine oracle `unified_backtest.simulate_trade`.

Every case builds its bars in memory (fake ZZT tickers) and never touches the
database: the kernel is pure numpy over a BarStore.
"""
import math

import numpy as np
import pandas as pd
import pytest

from backtest.unified_backtest import simulate_trade
from montecarlo.kernel import BarStore, geometry_of, replay

N_BARS = 300
TICKERS = ("ZZT1", "ZZT2", "ZZT3")
BPS = {"ZZT1": 10.0, "ZZT2": 3.5, "ZZT3": 25.0}


def _walk(seed: int, n: int = N_BARS) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 50.0 * np.exp(np.cumsum(rng.normal(0.0, 0.02, n)))
    prev = np.concatenate([[close[0]], close[:-1]])
    open_ = prev * np.exp(rng.normal(0.0, 0.01, n))       # overnight gaps
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.012, n)))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.012, n)))
    idx = pd.bdate_range("2020-01-02", periods=n, name="date")
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close}, index=idx)


@pytest.fixture
def bars():
    return {t: _walk(i + 1) for i, t in enumerate(TICKERS)}


def _cfg(gap="open", dt="stop"):
    return {"fill_model": "same_close", "gap_fill": gap, "double_touch": dt,
            "cost_bps_by_ticker": dict(BPS)}


def _levels(entry, d, sf, tf):
    stop = entry * (1.0 - d * sf) if math.isfinite(sf) else float("nan")
    tgt = entry * (1.0 + d * tf) if math.isfinite(tf) else float("nan")
    return stop, tgt


def _oracle(bars, tkr, i, d, sf, tf, hold, monkeypatch, gap="open", dt="stop"):
    monkeypatch.setenv("OPENCLAW_BT_GAP_FILL", gap)
    monkeypatch.setenv("OPENCLAW_BT_DOUBLE_TOUCH", dt)
    b = bars[tkr]
    entry = float(b["close"].iloc[i])
    stop, tgt = _levels(entry, d, sf, tf)
    return simulate_trade(b, b.index[i], d, entry, stop, tgt, int(hold),
                          include_entry_bar=False, slippage_bps=BPS[tkr])


def _assert_same(got, exp, label=""):
    assert pd.Timestamp(got["exit_date"]) == pd.Timestamp(exp["exit_date"]), label
    assert got["exit_reason"] == exp["exit_reason"], label
    assert got["holding_days"] == exp["holding_days"], label
    assert got["pnl_pct"] == pytest.approx(exp["pnl_pct"], abs=1e-9), label
    assert got["exit_price"] == pytest.approx(exp["exit_price"], rel=1e-12), label
    assert len(got["daily_marks"]) == len(exp["daily_marks"]), label
    for (gd, gr), (ed, er) in zip(got["daily_marks"], exp["daily_marks"]):
        assert pd.Timestamp(gd) == pd.Timestamp(ed), label
        assert gr == pytest.approx(er, abs=1e-12), label


def _run_one(store, bars, tkr, i, d, sf, tf, hold, cfg):
    out = replay(store, [tkr], np.array([i]), np.array([d]), np.array([sf]),
                 np.array([tf]), np.array([hold]), run_config=cfg)
    assert len(out) == 1
    return out[0]


@pytest.mark.parametrize("gap,dt", [("open", "stop"), ("level", "stop"), ("open", "target")])
def test_random_tuples_match_simulate_trade(bars, monkeypatch, gap, dt):
    rng = np.random.default_rng(42)
    n = 200
    tk = [TICKERS[k] for k in rng.integers(0, 3, n)]
    ei = rng.integers(0, N_BARS, n)
    di = rng.choice([-1, 1], n)
    sf = rng.uniform(0.005, 0.08, n)
    tf = rng.uniform(0.005, 0.15, n)
    sf[rng.random(n) < 0.1] = np.nan          # some stop-less trades
    tf[rng.random(n) < 0.1] = np.nan          # some target-less trades
    hd = rng.integers(1, 40, n)
    store = BarStore(bars)
    got = replay(store, tk, ei, di, sf, tf, hd, run_config=_cfg(gap, dt))
    assert len(got) == n
    reasons = set()
    for k in range(n):
        exp = _oracle(bars, tk[k], int(ei[k]), int(di[k]), float(sf[k]), float(tf[k]),
                      int(hd[k]), monkeypatch, gap, dt)
        _assert_same(got[k], exp, f"case {k}")
        assert got[k]["ticker"] == tk[k]
        assert got[k]["direction"] == ("long" if di[k] > 0 else "short")
        assert got[k]["entry_price"] == float(bars[tk[k]]["close"].iloc[ei[k]])
        assert pd.Timestamp(got[k]["entry_date"]) == bars[tk[k]].index[ei[k]]
        reasons.add(exp["exit_reason"])
    # the random sample exercises every daily exit path
    assert {"stop", "target", "max_hold"} <= reasons


def _flat(n=40, px=100.0):
    idx = pd.bdate_range("2021-03-01", periods=n, name="date")
    return pd.DataFrame({"open": px, "high": px * 1.001, "low": px * 0.999, "close": px},
                        index=idx)


@pytest.mark.parametrize("dt", ["stop", "target"])
def test_double_touch_bar(monkeypatch, dt):
    b = _flat()
    b.iloc[5, b.columns.get_loc("high")] = 110.0     # both legs inside bar 5
    b.iloc[5, b.columns.get_loc("low")] = 90.0
    bars = {"ZZT1": b}
    store = BarStore(bars)
    for d in (1, -1):
        got = _run_one(store, bars, "ZZT1", 2, d, 0.05, 0.05, 20, _cfg("open", dt))
        exp = _oracle(bars, "ZZT1", 2, d, 0.05, 0.05, 20, monkeypatch, "open", dt)
        _assert_same(got, exp)
        assert got["exit_reason"] == dt
        assert got["holding_days"] == 3


def test_gap_through_stop_fills_at_open(monkeypatch):
    b = _flat()
    b.iloc[4] = [80.0, 81.0, 79.0, 80.5]          # opens far below a 95 stop
    bars = {"ZZT1": b}
    store = BarStore(bars)
    got = _run_one(store, bars, "ZZT1", 1, 1, 0.05, 0.10, 20, _cfg("open"))
    exp = _oracle(bars, "ZZT1", 1, 1, 0.05, 0.10, 20, monkeypatch, "open")
    _assert_same(got, exp)
    assert got["exit_reason"] == "stop"
    assert got["exit_price"] == pytest.approx(80.0 * (1 - BPS["ZZT1"] / 1e4))
    # under gap_fill=level the same bar fills at the stop level instead
    got_l = _run_one(store, bars, "ZZT1", 1, 1, 0.05, 0.10, 20, _cfg("level"))
    exp_l = _oracle(bars, "ZZT1", 1, 1, 0.05, 0.10, 20, monkeypatch, "level")
    _assert_same(got_l, exp_l)
    assert got_l["exit_price"] == pytest.approx(95.0 * (1 - BPS["ZZT1"] / 1e4))


def test_max_hold_and_end_of_data(monkeypatch):
    bars = {"ZZT1": _flat()}
    store = BarStore(bars)
    got = _run_one(store, bars, "ZZT1", 3, -1, 0.05, 0.05, 7, _cfg())
    exp = _oracle(bars, "ZZT1", 3, -1, 0.05, 0.05, 7, monkeypatch)
    _assert_same(got, exp)
    assert (got["exit_reason"], got["holding_days"]) == ("max_hold", 7)
    got = _run_one(store, bars, "ZZT1", 35, 1, 0.05, 0.05, 20, _cfg())
    exp = _oracle(bars, "ZZT1", 35, 1, 0.05, 0.05, 20, monkeypatch)
    _assert_same(got, exp)
    assert (got["exit_reason"], got["holding_days"]) == ("end_of_data", 4)


def test_entry_on_last_bar(bars, monkeypatch):
    store = BarStore(bars)
    got = _run_one(store, bars, "ZZT2", N_BARS - 1, 1, 0.05, 0.05, 20, _cfg())
    exp = _oracle(bars, "ZZT2", N_BARS - 1, 1, 0.05, 0.05, 20, monkeypatch)
    _assert_same(got, exp)
    assert got["holding_days"] == 0 and got["pnl_pct"] == 0.0
    assert got["exit_price"] == exp["exit_price"]


def test_flat_cost_fallback_from_cost_model(bars, monkeypatch):
    """No per-ticker map ⇒ flat bps parsed from the run's cost_model."""
    store = BarStore(bars)
    cfg = {"fill_model": "same_close", "gap_fill": "open", "double_touch": "stop",
           "cost_model": "flat_25.0bps"}
    got = _run_one(store, bars, "ZZT3", 10, 1, 0.03, 0.06, 15, cfg)
    exp = _oracle(bars, "ZZT3", 10, 1, 0.03, 0.06, 15, monkeypatch)   # BPS[ZZT3] = 25
    _assert_same(got, exp)


def test_barstore_index_and_dates(bars):
    store = BarStore(bars)
    idx = bars["ZZT1"].index
    assert store.index_of("ZZT1", idx[17]) == 17
    assert store.index_of("ZZT1", idx[17].date()) == 17
    assert store.index_of("ZZT1", pd.Timestamp("2020-01-04")) is None   # a Saturday
    assert store.index_of("NOPE", idx[0]) is None
    assert len(store.dates("ZZT3")) == N_BARS
    assert pd.Timestamp(store.dates("ZZT3")[0]) == idx[0]


@pytest.mark.parametrize("direction", ["long", "short"])
def test_geometry_round_trip(bars, monkeypatch, direction):
    d = 1 if direction == "long" else -1
    b = bars["ZZT1"]
    entry = float(b["close"].iloc[50])
    stop, tgt = _levels(entry, d, 0.04, 0.09)
    trade = {"ticker": "ZZT1", "direction": direction, "entry_price": entry,
             "signal_stop": stop, "signal_target": tgt, "exit_reason": "stop",
             "holding_days": 3}
    sf, tf, mh = geometry_of(trade, 21)
    assert sf == pytest.approx(0.04, abs=1e-12)
    assert tf == pytest.approx(0.09, abs=1e-12)
    assert mh == 21
    # replaying from the trade's own entry reproduces the levels' trade
    store = BarStore(bars)
    got = _run_one(store, bars, "ZZT1", 50, d, sf, tf, mh, _cfg())
    exp = _oracle(bars, "ZZT1", 50, d, 0.04, 0.09, 21, monkeypatch)
    _assert_same(got, exp)


def test_geometry_absent_legs_and_outcome_independent():
    t = {"direction": "long", "entry_price": 100.0, "signal_stop": None,
         "signal_target": 0.0, "exit_reason": "max_hold", "holding_days": 9}
    sf, tf, mh = geometry_of(t, 21)
    assert math.isnan(sf) and math.isnan(tf)
    # geometry never reads the trade's outcome: the cap is the run default
    assert mh == 21


@pytest.mark.parametrize("fill_model", ["close", "open"])
def test_legacy_t_plus_1_fill_models(bars, monkeypatch, fill_model):
    """close: fill at close[t+1], walk from t+2; open: fill at open[t+1] and
    the fill bar's own H/L are in the walk (include_entry_bar=True)."""
    monkeypatch.setenv("OPENCLAW_BT_GAP_FILL", "open")
    monkeypatch.setenv("OPENCLAW_BT_DOUBLE_TOUCH", "stop")
    rng = np.random.default_rng(7)
    n = 120
    tk = [TICKERS[k] for k in rng.integers(0, 3, n)]
    ei = rng.integers(0, N_BARS - 1, n)          # t+1 must exist (engine skips otherwise)
    di = rng.choice([-1, 1], n)
    sf = rng.uniform(0.005, 0.06, n)
    tf = rng.uniform(0.005, 0.12, n)
    hd = rng.integers(1, 30, n)
    cfg = {**_cfg(), "fill_model": fill_model}
    got = replay(BarStore(bars), tk, ei, di, sf, tf, hd, run_config=cfg)
    col = "open" if fill_model == "open" else "close"
    for k in range(n):
        b = bars[tk[k]]
        fi = int(ei[k]) + 1
        entry = float(b[col].iloc[fi])
        stop, tgt = _levels(entry, int(di[k]), float(sf[k]), float(tf[k]))
        exp = simulate_trade(b, b.index[fi], int(di[k]), entry, stop, tgt, int(hd[k]),
                             include_entry_bar=(fill_model == "open"),
                             slippage_bps=BPS[tk[k]])
        _assert_same(got[k], exp, f"case {k}")
        assert got[k]["entry_price"] == entry
        assert pd.Timestamp(got[k]["entry_date"]) == b.index[fi]
