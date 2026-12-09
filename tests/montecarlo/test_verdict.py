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


# ── final fix wave ──────────────────────────────────────────────────────────
# F1: no usable critical p ⇒ judgeable rows stay un-finalised (unverifiable,
# no_critical_p) — never a q=1.0 fail.
@pytest.mark.parametrize("crit", [0.0, -1.0, float("nan"), None])
def test_finalize_single_unusable_critical_is_unverifiable(crit):
    a = _res("A", [0.0001, 0.5])
    a["rows"]["X"] = _row(None, status="insufficient")
    V.finalize_single(a, crit, CFG)
    for k in ("R0", "R1"):
        assert a["rows"][k]["verdict"] == "unverifiable"
        assert a["rows"][k]["q_luck"] is None
        assert "no_critical_p" in a["rows"][k]["reasons"]["judge"]
    assert a["rows"]["X"]["verdict"] == "insufficient"
    assert a["verdict"] == "unverifiable"


def test_finalize_fleet_zero_rejections_is_unverifiable_not_fail():
    a = [_res("A", [0.6, 0.7]), _res("B", [0.8])]
    c = _res("C", [1e-9])
    crit = V.finalize_fleet(a + [c], approved_ids={"A", "B"}, cfg=CFG)
    assert crit == 0.0 and not V.usable_critical_p(crit)
    for r in a + [c]:
        assert r["verdict"] == "unverifiable"
        assert all(st["verdict"] == "unverifiable" for st in r["rows"].values())
    assert c["rows"]["R0"]["q_luck"] is None


def test_finalize_fleet_empty_family_is_unverifiable():
    c = _res("C", [1e-9])
    assert V.bh_family_size([c], approved_ids={"A"}) == 0
    V.finalize_fleet([c], approved_ids={"A"}, cfg=CFG)
    assert c["verdict"] == "unverifiable"


def test_bh_family_size_counts_judgeable_approved_rows():
    r = _res("A", [0.001, 0.2])
    r["rows"]["X"] = _row(None, status="insufficient")
    assert V.bh_family_size([r, _res("C", [0.01])], approved_ids={"A"}) == 2


def test_usable_critical_p():
    assert V.usable_critical_p(0.01)
    for x in (0, 0.0, -0.1, float("nan"), float("inf"), None, "x"):
        assert not V.usable_critical_p(x)


# F5: off-clock trades ⇒ unverifiable (regime_relabelled), after kernel/hook.
@pytest.mark.parametrize("nl,want,tag", [
    (_nl(off_clock_frac=0.06), "unverifiable", "regime_relabelled"),
    (_nl(off_clock_frac=0.05), None, "judged"),                         # not strictly greater
    (_nl(off_clock_frac=None), None, "judged"),
    (_nl(off_clock_frac=0.5, kernel_match=0.5), "unverifiable", "kernel_parity"),
    (_nl(off_clock_frac=0.5, hook_frac=0.5), "unsupported", "hook_exits"),
    (_nl(off_clock_frac=0.5, reason="clock too short", p_luck=None), "unverifiable",
     "regime_relabelled"),
])
def test_classify_off_clock(nl, want, tag):
    assert V._classify(None, nl, BS_OK) == (want, tag)


def test_persist_merges_row_config():
    conn = mock.MagicMock()
    cur = conn.cursor.return_value
    cur.fetchone.side_effect = [(1,), (2,)]
    r = _res("A", [0.01, 0.5]); r["run_id"] = "r1"; r["config"] = {"n_null": 1000}
    V.finalize_single(r, 0.05, CFG)
    r["rows"]["R0"]["row_config"] = {"off_clock_frac": 0.02}
    V.persist(conn, [r], dry_run=False)
    cfgs = [c[0][1][-2].adapted for c in cur.execute.call_args_list]
    assert cfgs[0] == {"n_null": 1000, "off_clock_frac": 0.02, "enforced": False}
    assert cfgs[1] == {"n_null": 1000, "enforced": False}
    assert [c[0][1][-1] for c in cur.execute.call_args_list] == [False, False]


def test_persist_superseded_evidence_rows():
    conn = mock.MagicMock()
    cur = conn.cursor.return_value
    cur.fetchone.side_effect = [(1,)]
    r = _res("A", [0.01]); r["run_id"] = "r1"
    V.finalize_single(r, 0.05, CFG)
    V.persist(conn, [r], dry_run=False, superseded=True)
    sql, params = cur.execute.call_args[0]
    assert "superseded" in sql and params[-1] is True


# F4: judged trade count vs the count activation scores.
def test_compute_strategy_trade_set_mismatch(monkeypatch):
    calls = _setup(monkeypatch, {"start_date": "2024-01-01", "end_date": "2024-01-31"})
    ss = _ss({"start_date": "2024-01-01", "end_date": "2024-01-31"})
    for rg in REGS:
        ss.rows[rg].status = None            # all judgeable, 3 trades each
    monkeypatch.setattr(mseries, "load_strategy_series", lambda *a, **k: ss)
    seen = []

    def scored(conn, run_id):
        seen.append(run_id)
        return {"LOW_VOL": 3, "TRANSITIONING": 7, "ALL": 99}
    monkeypatch.setattr(mseries, "scored_trade_counts", scored)
    r = V.compute_strategy(_Conn((None, None)), "ZZS", cfg=dict(CFGX), bench_series_for=None)
    assert seen == ["run1"]
    t = r["rows"]["TRANSITIONING"]
    assert t["status"] == "unverifiable" and t["reasons"]["precedence"] == "trade_set_mismatch"
    assert t["reasons"]["trade_set_mismatch"] == "trade_set_mismatch(judged=3,scored=7)"
    assert r["rows"]["LOW_VOL"]["status"] is None            # equal counts ⇒ judged
    assert r["rows"]["HIGH_VOL"]["status"] is None           # no scored row ⇒ no check
    assert r["rows"]["ALL"]["status"] is None                # ALL exempt
    assert calls["nulls"] == 4                               # mismatch row skips the nulls


def test_compute_strategy_records_off_clock_in_row_config(monkeypatch):
    calls = _setup(monkeypatch, {"start_date": "2024-01-01", "end_date": "2024-01-31"})
    monkeypatch.setattr(mseries, "scored_trade_counts", lambda conn, rid: {})
    base = mnulls.run_nulls

    def with_off(*a, **k):
        d = base(*a, **k)
        d["off_clock_frac"] = 0.2
        return d
    monkeypatch.setattr(mnulls, "run_nulls", with_off)
    r = V.compute_strategy(_Conn((None, None)), "ZZS", cfg=dict(CFGX), bench_series_for=None)
    a = r["rows"]["ALL"]
    assert a["row_config"] == {"off_clock_frac": 0.2}
    assert a["status"] == "unverifiable" and a["reasons"]["precedence"] == "regime_relabelled"


def test_persist_stamps_enforced():
    conn = mock.MagicMock()
    cur = conn.cursor.return_value
    cur.fetchone.side_effect = [(1,), (2,)]
    r = _res("A", [0.01]); r["run_id"] = "r1"; r["config"] = {"n_null": 1}
    V.finalize_single(r, 0.05, CFG)
    V.persist(conn, [r], dry_run=False, enforced=True)
    assert cur.execute.call_args[0][1][-2].adapted["enforced"] is True
    V.persist(conn, [r], dry_run=False)
    assert cur.execute.call_args[0][1][-2].adapted["enforced"] is False


# ── F3: a tuned / explicit primary run is a best-of-N ──────────────────────
RUNCFG = {"start_date": "2024-01-01", "end_date": "2024-01-31"}


def test_compute_strategy_untouched_without_param_source(monkeypatch):
    _setup(monkeypatch, dict(RUNCFG))
    seen = []
    monkeypatch.setattr(V, "_param_trials", lambda *a: seen.append(a) or (99, "x"))
    r1 = V.compute_strategy(_Conn((None, None)), "ZZS", cfg=dict(CFGX), bench_series_for=None)
    _setup(monkeypatch, dict(RUNCFG, strategy_params_source="defaults"))
    r2 = V.compute_strategy(_Conn((None, None)), "ZZS", cfg=dict(CFGX), bench_series_for=None)
    assert seen == []
    for r in (r1, r2):
        assert r["rows"]["ALL"]["p_luck"] == 0.01 and "param_trials" not in r
        assert "n_trials" not in r["rows"]["ALL"]["reasons"]
    assert V._jsonable(r1) == V._jsonable(r2)


@pytest.mark.parametrize("src", ["tuned", "explicit"])
def test_compute_strategy_multiplies_luck_p_by_trials(monkeypatch, src):
    _setup(monkeypatch, dict(RUNCFG, strategy_params_source=src))
    monkeypatch.setattr(V, "_param_trials", lambda conn, sid, run_id: (16, "tuned_row"))
    r = V.compute_strategy(_Conn((None, None)), "ZZS", cfg=dict(CFGX), bench_series_for=None)
    st = r["rows"]["ALL"]
    assert st["p_luck"] == pytest.approx(0.16) and st["reasons"]["p_luck_raw"] == 0.01
    assert st["reasons"]["n_trials"] == 16 and r["param_trials"] == 16
    V.finalize_single(r, 0.05, dict(CFGX))
    assert st["q_luck"] == pytest.approx(
        V.mcstats.q_against_critical(0.16, 0.05, CFGX["q_luck_max"]))


def test_compute_strategy_trials_capped_at_one(monkeypatch):
    _setup(monkeypatch, dict(RUNCFG, strategy_params_source="tuned"))
    monkeypatch.setattr(V, "_param_trials", lambda conn, sid, run_id: (500, "tuned_row"))
    r = V.compute_strategy(_Conn((None, None)), "ZZS", cfg=dict(CFGX), bench_series_for=None)
    assert r["rows"]["ALL"]["p_luck"] == 1.0


class _TrialsCur:
    def __init__(self, answers):
        self.answers, self._r = answers, None

    def execute(self, sql, args=None):
        for key, val in self.answers.items():
            if key in sql:
                if isinstance(val, Exception):
                    raise val
                self._r = val
                return
        self._r = []

    def fetchall(self):
        return list(self._r or [])

    def fetchone(self):
        return (self._r or [None])[0]

    def close(self):
        pass


class _TrialsConn:
    def __init__(self, answers):
        self.answers, self.rollbacks = answers, 0

    def cursor(self, *a, **k):
        return _TrialsCur(self.answers)

    def rollback(self):
        self.rollbacks += 1


def test_param_trials_sources(monkeypatch):
    monkeypatch.delenv("OPENCLAW_MC_PARAM_VARIANTS", raising=False)
    row = ("ZZS", {"a": 1}, None, None, "x", None, 28, None, None)
    assert V._param_trials(_TrialsConn({"FROM strategy_tuned_params": [row]}), "ZZS", "r1") \
        == (28, "tuned_row")
    nul = ("ZZS", {"a": 1}, None, None, "x", None, None, None, None)
    c = _TrialsConn({"FROM strategy_tuned_params": [nul], "FROM strategy_mc_searches": [(12,)]})
    assert V._param_trials(c, "ZZS", "r1") == (12, "param_search")
    c = _TrialsConn({"FROM strategy_tuned_params": RuntimeError("down"),
                     "FROM strategy_mc_searches": RuntimeError("down")})
    assert V._param_trials(c, "ZZS", "r1") == (16, "env_default") and c.rollbacks == 2
    monkeypatch.setenv("OPENCLAW_MC_PARAM_VARIANTS", "8")
    assert V._param_trials(_TrialsConn({}), "ZZS", "r1") == (8, "env_default")
    row0 = ("ZZS", {}, None, None, "x", None, 0, None, None)
    assert V._param_trials(_TrialsConn({"FROM strategy_tuned_params": [row0]}), "ZZS", "r1")[0] == 1
