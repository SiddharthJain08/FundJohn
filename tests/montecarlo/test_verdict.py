import copy
from unittest import mock

import pytest

from montecarlo import verdict as V

Q, P = 0.10, 0.90


def j(**kw):
    s = {"status": None, "q_luck": 0.05, "p_pos": 0.95}
    s.update(kw)
    return V.judge_row(s, q_max=Q, p_pos_min=P)[0]


def test_judge_row_truth_table():
    assert j(q_luck=0.10, p_pos=0.90) == "pass"          # inclusive
    assert j(q_luck=0.11) == "fail"
    assert j(p_pos=0.89) == "fail"
    assert j(status="unverifiable", q_luck=0.0001, p_pos=1.0) == "unverifiable"
    assert j(status="unverifiable", q_luck=1.0, p_pos=0.0) == "unverifiable"
    assert j(status="unsupported") == "unsupported"
    assert j(status="insufficient") == "insufficient"
    assert j(q_luck=None) == "insufficient"
    assert j(p_pos=None) == "insufficient"


def test_judge_strategy():
    assert V.judge_strategy({"LOW_VOL": "fail", "ALL": "pass"}) == "pass"
    assert V.judge_strategy({"ALL": "pass", "HIGH_VOL": "insufficient"}) == "pass"
    assert V.judge_strategy({"LOW_VOL": "fail", "HIGH_VOL": "fail", "ALL": "fail"}) == "fail"
    assert V.judge_strategy({"LOW_VOL": "insufficient", "ALL": "insufficient"}) == "insufficient"
    assert V.judge_strategy({"LOW_VOL": "unverifiable", "ALL": "insufficient"}) == "unverifiable"
    assert V.judge_strategy({"LOW_VOL": "unsupported", "ALL": "unverifiable"}) == "unsupported"
    assert V.judge_strategy({"LOW_VOL": "fail", "ALL": "unverifiable"}) == "fail"
    assert V.judge_strategy({}) == "insufficient"


def _row(p, status=None, p_pos=0.95):
    return {"status": status, "p_luck": p, "p_pos": p_pos, "q_luck": None,
            "reasons": {}, "verdict": None}


def _res(sid, ps):
    return {"strategy_id": sid, "rows": {f"R{i}": _row(p) for i, p in enumerate(ps)}}


CFG = {"q_luck_max": 0.10, "p_pos_min": 0.90}


def test_fleet_candidate_does_not_move_approved_q():
    a = [_res("A", [0.001, 0.02]), _res("B", [0.04, 0.5, 0.9])]
    base = copy.deepcopy(a)
    crit0 = V.finalize_fleet(base, approved_ids={"A", "B"}, cfg=CFG)
    withc = copy.deepcopy(a) + [_res("C", [1e-9, 0.0001])]
    crit1 = V.finalize_fleet(withc, approved_ids={"A", "B"}, cfg=CFG)
    assert crit0 == crit1
    for x, y in zip(base, withc[:2]):
        for k in x["rows"]:
            assert x["rows"][k]["q_luck"] == y["rows"][k]["q_luck"]
    # candidate judged against the critical p: q is 0.10 (pass) or 1.0
    assert withc[2]["rows"]["R0"]["q_luck"] == 0.10
    assert withc[2]["rows"]["R0"]["verdict"] == "pass"


def test_fleet_family_excludes_unjudgeable_rows():
    r = _res("A", [0.001])
    r["rows"]["X"] = _row(None, status="insufficient")
    r["rows"]["Y"] = _row(0.0001, status="unverifiable")
    V.finalize_fleet([r], approved_ids={"A"}, cfg=CFG)
    assert r["rows"]["X"]["q_luck"] is None and r["rows"]["Y"]["q_luck"] is None
    assert r["rows"]["Y"]["verdict"] == "unverifiable"
    assert r["rows"]["R0"]["q_luck"] == pytest.approx(0.001)
    assert r["verdict"] == "pass"


def test_finalize_single_leaves_others():
    a, b = _res("A", [0.01]), _res("B", [0.01])
    snap = copy.deepcopy(b)
    V.finalize_single(a, 0.05, CFG)
    assert a["rows"]["R0"]["verdict"] == "pass" and b == snap
    V.finalize_single(a, 0.001, CFG)
    assert a["rows"]["R0"]["q_luck"] == 1.0 and a["verdict"] == "fail"


def test_persist_dry_run_executes_nothing():
    conn = mock.MagicMock()
    r = _res("A", [0.01]); V.finalize_single(r, 0.05, CFG)
    assert V.persist(conn, [r], dry_run=True) == []
    conn.cursor.assert_not_called()


def test_persist_inserts_one_row_per_regime():
    conn = mock.MagicMock()
    cur = conn.cursor.return_value
    cur.fetchone.side_effect = [(7,), (8,)]
    r = _res("A", [0.01, 0.5]); r["run_id"] = None; r["trade_set"] = "full"
    V.finalize_single(r, 0.05, CFG)
    r["rows"]["R0"]["reasons"]["x"] = float("nan")
    assert V.persist(conn, [r], dry_run=False) == [7, 8]
    assert cur.execute.call_count == 2
    sql = cur.execute.call_args[0][0]
    assert "INSERT" in sql and "UPDATE" not in sql and "DELETE" not in sql
    conn.commit.assert_called_once()


def test_load_cfg_defaults_and_env(monkeypatch):
    monkeypatch.setenv("OPENCLAW_MC_NULL_N", "77")
    c = V.load_cfg(None)
    assert c["n_null"] == 77 and c["q_luck_max"] == 0.10 and c["n_bootstrap"] == 5000


# ── _classify precedence (ruling 3) ─────────────────────────────────────────
def _nl(**kw):
    d = {"hook_frac": 0.0, "kernel_match": 1.0, "reason": None, "p_luck": 0.05,
         "mismatch_by_reason": {"x": 1}}
    d.update(kw)
    return d


BS_OK = {"p_pos": 0.95}


@pytest.mark.parametrize("row_status,nl,bs,want", [
    ("unsupported", _nl(), BS_OK, "unsupported"),
    ("insufficient", _nl(hook_frac=0.5), BS_OK, "insufficient"),
    (None, _nl(hook_frac=0.02, kernel_match=0.5), BS_OK, "unsupported"),
    (None, _nl(hook_frac=0.01), BS_OK, None),                 # not strictly greater
    (None, _nl(kernel_match=0.98), BS_OK, "unverifiable"),
    (None, _nl(kernel_match=0.99), BS_OK, None),
    (None, _nl(kernel_match=0.5, reason="x", p_luck=None), BS_OK, "unverifiable"),
    (None, _nl(reason="clock too short"), BS_OK, "insufficient"),
    (None, _nl(p_luck=None), BS_OK, "insufficient"),
    (None, _nl(), {"p_pos": None}, "insufficient"),
    (None, _nl(), BS_OK, None),
])
def test_classify_table(row_status, nl, bs, want):
    assert V._classify(row_status, nl, bs)[0] == want


def test_classify_bootstrap_pending():
    assert V._classify(None, _nl(), None) == (None, "needs_bootstrap")


# ── compute_strategy with stubs ─────────────────────────────────────────────
import numpy as np
import pandas as pd
from montecarlo import series as mseries, nulls as mnulls, kernel as mkernel
from backtest import unified_backtest as ub

REGS = ("LOW_VOL", "TRANSITIONING", "HIGH_VOL", "CRISIS", "ALL")


class _Cur:
    def __init__(self, window):
        self.window = window

    def execute(self, *a, **k):
        if "FROM strategy_backtest_runs WHERE run_id" in a[0]:
            self._r = self.window
        else:
            raise RuntimeError("no db")

    def fetchone(self):
        return self._r

    def close(self):
        pass


class _Conn:
    def __init__(self, window):
        self.window = window

    def cursor(self, *a, **k):
        return _Cur(self.window)

    def rollback(self):
        pass


def _ss(run_config):
    idx = pd.date_range("2024-01-01", periods=30, freq="B")
    bars = {"ZZT1": pd.DataFrame({c: np.linspace(10, 11, 30) for c in
                                  ("open", "high", "low", "close")}, index=idx)}
    rows = {rg: mseries.Row(regime=rg, trades=[{"ticker": "ZZT1"}] * 3,
                            status=None if rg == "ALL" else "insufficient")
            for rg in REGS}
    return mseries.StrategySeries("ZZS", "run1", "equity", "full", rows, bars, run_config)


def _setup(monkeypatch, run_config, regimes_ok=True):
    calls = {"nulls": 0, "store": None}
    monkeypatch.setattr(mseries, "load_strategy_series", lambda *a, **k: _ss(run_config))
    monkeypatch.setattr(mkernel, "engine_prices_loader", lambda *a, **k: None)
    real_store = mkernel.BarStore

    def store(bars):
        calls["store"] = {t: df.copy() for t, df in bars.items()}
        return real_store(bars)
    monkeypatch.setattr(mkernel, "BarStore", store)

    def fake_nulls(*a, **k):
        calls["nulls"] += 1
        d = pd.date_range("2024-01-01", periods=30, freq="B")
        return {"p_luck": 0.01, "p_joint": 0.01, "p_timing": 0.02, "p_selection": 0.02,
                "n_nulls_run": 10, "dropped_frac": 0.0, "subsampled": False,
                "kernel_match": 1.0, "hook_frac": 0.0, "mismatch_by_reason": {},
                "real_sharpe_kernel": 1.2, "null_mean": 0.0, "null_sd": 1.0,
                "real_dates": list(d), "real_returns": np.random.default_rng(1).normal(.001, .01, 30),
                "reason": None}
    monkeypatch.setattr(mnulls, "run_nulls", fake_nulls)

    def regs(cls):
        if not regimes_ok:
            raise RuntimeError("regimes down")
        return pd.Series(["LOW_VOL"], index=pd.DatetimeIndex(["2024-01-01"]))
    monkeypatch.setattr(ub, "load_regimes", regs)
    return calls


CFGX = dict(V.DEFAULTS, n_bootstrap=50, n_null=10)


def test_compute_strategy_trims_bars_and_judges(monkeypatch):
    calls = _setup(monkeypatch, {"start_date": "2024-01-01", "end_date": "2024-01-31"})
    r = V.compute_strategy(_Conn((None, None)), "ZZS", cfg=dict(CFGX), bench_series_for=None)
    assert calls["nulls"] == 1                                 # only ALL is not row-skipped
    assert calls["store"]["ZZT1"].index.max() <= pd.Timestamp("2024-01-31")
    assert len(calls["store"]["ZZT1"]) < 30
    assert r["rows"]["ALL"]["status"] is None and r["rows"]["ALL"]["p_pos"] is not None
    assert r["rows"]["LOW_VOL"]["status"] == "insufficient"


def test_compute_strategy_fills_window_from_run_row(monkeypatch):
    calls = _setup(monkeypatch, {})
    V.compute_strategy(_Conn((pd.Timestamp("2024-01-01"), pd.Timestamp("2024-01-31"))),
                       "ZZS", cfg=dict(CFGX), bench_series_for=None)
    assert calls["nulls"] == 1
    assert calls["store"]["ZZT1"].index.max() <= pd.Timestamp("2024-01-31")


def test_compute_strategy_no_run_window_skips_nulls(monkeypatch):
    calls = _setup(monkeypatch, {})
    r = V.compute_strategy(_Conn((None, None)), "ZZS", cfg=dict(CFGX), bench_series_for=None)
    assert calls["nulls"] == 0
    assert r["rows"]["ALL"]["status"] == "unverifiable"
    assert r["rows"]["ALL"]["reasons"]["precedence"] == "no_run_window"
    assert r["rows"]["LOW_VOL"]["status"] == "insufficient"    # row status kept


def test_compute_strategy_regimes_unavailable_skips_nulls(monkeypatch):
    calls = _setup(monkeypatch, {"start_date": "2024-01-01", "end_date": "2024-01-31"},
                   regimes_ok=False)
    r = V.compute_strategy(_Conn((None, None)), "ZZS", cfg=dict(CFGX), bench_series_for=None)
    assert calls["nulls"] == 0
    assert r["rows"]["ALL"]["status"] == "unverifiable"
    assert r["rows"]["ALL"]["reasons"]["precedence"] == "regimes_unavailable"
