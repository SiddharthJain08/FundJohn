import math
import warnings

import numpy as np
import pandas as pd
import pytest

from backtest.unified_backtest import aggregate_metrics
from montecarlo import bootstrap as bs


def _dates(n, start="2020-01-02"):
    return pd.bdate_range(start, periods=n)


def _iid(n, mu, sd, seed):
    return np.random.default_rng(seed).normal(mu, sd, n)


def test_ci_covers_true_sharpe_and_p_pos_high():
    n = 1500
    r = _iid(n, 0.001, 0.01, 11)
    d = _dates(n)
    out = bs.paired_bootstrap(d, r, d, r * 0, n=1000, seed=1)
    true = (0.001 - 0.05 / 252) / 0.01 * math.sqrt(252)
    assert out["ci05"] < true < out["ci95"]
    assert out["p_pos"] > 0.95
    assert out["n_eff"] == n and out["block"] >= 5


def test_zero_mean_noise_p_pos_mid():
    # excess return subtracts rf, so use mean = rf/day for a zero-excess series
    n = 1500
    r = _iid(n, 0.05 / 252, 0.01, 12)
    d = _dates(n)
    out = bs.paired_bootstrap(d, r, d, r, n=1000, seed=2)
    assert 0.2 < out["p_pos"] < 0.8


def test_identical_bench_never_beaten_and_lower_bench_always_beaten():
    n = 800
    r = _iid(n, 0.001, 0.01, 13)
    d = _dates(n)
    same = bs.paired_bootstrap(d, r, d, r.copy(), n=500, seed=3)
    assert same["p_beat_bench"] == 0.0
    lower = bs.paired_bootstrap(d, r, d, r - 0.0005, n=500, seed=3)
    assert lower["p_beat_bench"] > 0.95


def test_bench_with_few_overlap_days_gives_none():
    n = 300
    r = _iid(n, 0.001, 0.01, 14)
    d = _dates(n)
    out = bs.paired_bootstrap(d, r, d[:10], r[:10], n=200, seed=4)
    assert out["p_beat_bench"] is None and out["ci05"] is not None


def test_bench_missing_dates_handled():
    n = 400
    r = _iid(n, 0.001, 0.01, 15)
    d = _dates(n)
    keep = np.arange(n) % 3 != 0
    out = bs.paired_bootstrap(d, r, d[keep], (r - 0.0005)[keep], n=300, seed=4)
    assert out["p_beat_bench"] is not None


def test_undefined_cases_return_none():
    d = _dates(100)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        out = bs.paired_bootstrap(d, np.zeros(100), d, np.zeros(100), n=100, seed=5)
        short = bs.paired_bootstrap(d[:10], np.arange(10) * 1e-3, d, np.zeros(100), n=100, seed=5)
    assert all(v is None for v in out.values())
    assert all(v is None for v in short.values())


def test_same_seed_identical():
    n = 300
    r = _iid(n, 0.001, 0.01, 16)
    d = _dates(n)
    a = bs.paired_bootstrap(d, r, d, r - 0.0003, n=300, seed=7)
    b = bs.paired_bootstrap(d, r, d, r - 0.0003, n=300, seed=7)
    c = bs.paired_bootstrap(d, r, d, r - 0.0003, n=300, seed=8)
    assert a == b and a != c


def _marks_trades(n_days, seed):
    rng = np.random.default_rng(seed)
    days = pd.bdate_range("2023-01-03", periods=n_days)
    out = []
    for i in range(0, n_days - 5, 3):
        seg = days[i:i + 5]
        marks = [(x, float(rng.normal(0.002, 0.01))) for x in seg]
        out.append({"ticker": f"ZZT{i % 3 + 1}", "direction": "long",
                    "entry_date": seg[0].date(), "exit_date": seg[-1].date(),
                    "pnl_pct": float(np.prod([1 + m for _, m in marks]) - 1),
                    "holding_days": 5, "entry_regime": "LOW_VOL", "daily_marks": marks})
    return out


@pytest.mark.parametrize("source", ["const", "macro"])
def test_series_sharpe_equals_engine(source, monkeypatch, tmp_path):
    from backtest import risk_free
    monkeypatch.setenv("OPENCLAW_RF_SOURCE", source)
    if source == "macro":
        days = pd.bdate_range("2022-12-01", periods=400)
        vals = np.linspace(1.0, 5.5, len(days))  # percent, varies by date
        pd.DataFrame({"date": days, "series": "DGS3MO", "value": vals}).to_parquet(tmp_path / "m.parquet")
        monkeypatch.setenv("OPENCLAW_MACRO_PARQUET", str(tmp_path / "m.parquet"))
    risk_free.clear_cache()
    trades = _marks_trades(300, 21)
    eng = aggregate_metrics(trades)["sharpe"]
    from backtest.unified_backtest import _portfolio_daily_returns
    rets, dts = _portfolio_daily_returns(trades)
    rf = risk_free.rf_daily_for(dts)
    got = bs.series_sharpe(np.asarray(rets)[None, :], rf[None, :])[0]
    risk_free.clear_cache()
    # aggregate_metrics rounds sharpe to 4dp; the unrounded primitive is exact
    assert abs(round(got, 4) - eng) < 1e-9
    assert abs(got - risk_free.excess_sharpe(rets, dts)) < 1e-9


def test_series_sharpe_nan_masking_matches_subset():
    r = _iid(100, 0.001, 0.01, 31)
    rf = np.full(100, 0.0002)
    m = r.copy()
    m[::4] = np.nan
    got = bs.series_sharpe(m[None], rf[None])[0]
    sub = r[np.isfinite(m)]
    want = (sub - 0.0002).mean() / sub.std(ddof=1) * math.sqrt(252)
    assert abs(got - want) < 1e-12


def test_memory_chunking_large():
    import tracemalloc
    n = 3000
    r = _iid(n, 0.001, 0.01, 41)
    d = _dates(n)
    tracemalloc.start()
    bs.paired_bootstrap(d, r, d, r, n=300, seed=1)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert peak < 300e6
