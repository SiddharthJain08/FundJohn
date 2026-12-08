"""Self-proof (spec §9) on the in-process synthetic market (no DB, no parquet)."""
import os

import numpy as np
import pytest

from backtest import risk_free
from montecarlo import nulls, selfproof as sp
from montecarlo.kernel import BarStore

# Fixture-size reduction for the < 120 s budget (thresholds untouched): the
# joint null is capped at 60 books (min p = 1/61, still far below every BH
# rank threshold of a 40-book batch); the diagnostic families keep their
# floor of 100 books inside run_nulls.
SMALL = {"n_null": 60, "n_bootstrap": 500}


def test_fixture_plant_month_ends_and_round_trip(monkeypatch):
    monkeypatch.setenv(risk_free.SOURCE_ENV, "macro")
    reg = sp.regimes()
    assert set(reg.unique()) == set(sp.REGIMES)
    # planted market = base market + exactly `edge` on the held (name, bar) cells
    base = sp.log_returns(7)
    specs = sp.uniform_specs(np.random.default_rng(1), reg)
    lr = sp.plant(base, specs, 0.001)
    d = lr - base
    held = np.zeros_like(base, dtype=bool)
    for t, i, _ in specs:
        held[sp.TICKERS.index(t), i + 1:i + 1 + sp.HOLD] = True
    assert np.allclose(d[held], 0.001) and np.all(d[~held] == 0)
    assert all(reg.iloc[i] == sp.ROW_REGIME for _, i, _ in specs)
    # clustered: long-only, month-end signal bars in the regime, distinct names per date
    me = sp.month_end_specs(np.random.default_rng(2), reg)
    assert len(me) == sp.N_TRADES and all(dr == 1 for _, _, dr in me)
    for _, i, _ in me:
        assert sp.DATES[i].month != sp.DATES[i + 1].month and reg.iloc[i] == sp.ROW_REGIME
    pairs = [(t, i) for t, i, _ in me]
    assert len(set(pairs)) == len(pairs)
    # stored books round-trip through the kernel; rf pinned during, restored after
    with sp._const_rf():
        assert os.environ[risk_free.SOURCE_ENV] == "const"
        row, store, rg, cfg, (bd, br) = sp.make_strategy("planted", 0)
        out = nulls.run_nulls(row, store, rg, cfg, n=5, max_trades=20000, seed=1)
    assert os.environ[risk_free.SOURCE_ENV] == "macro"
    assert isinstance(store, BarStore) and len(row.trades) == sp.N_TRADES
    assert out["kernel_match"] == 1.0 and out["reason"] is None
    assert len(bd) == len(br) == sp.N_DAYS - 1


def test_selfproof_ok():
    r = sp.run_selfproof(seeds=40, cfg=SMALL)
    print(f"\nselfproof seeds=40: null={r['null_pass_rate']:.3f} "
          f"clustered={r['clustered_null_pass_rate']:.3f} planted={r['planted_pass_rate']:.3f} "
          f"mixed={r['detail']['mixed_pass_rate']} elapsed={r['detail']['elapsed_s']}s")
    assert r["null_pass_rate"] <= sp.NULL_MAX
    assert r["clustered_null_pass_rate"] <= sp.CLUSTERED_MAX
    assert r["planted_pass_rate"] >= sp.PLANTED_MIN
    assert r["ok"] is True
    assert set(r["detail"]["batches"]) == set(sp.KINDS)


def test_selfproof_broken_judge_fails(monkeypatch):
    # A broken luck judge (every Monte Carlo p = 0, the "luck_p returns 0.0"
    # break: run_nulls takes p from _sequential) must make the proof fail.
    monkeypatch.setattr(nulls, "_sequential",
                        lambda *a, **k: (0.0, np.array([]), np.array([])))
    b = sp.run_selfproof(seeds=40, cfg=SMALL)
    assert b["ok"] is False
    assert max(b["null_pass_rate"], b["clustered_null_pass_rate"]) > sp.NULL_MAX
