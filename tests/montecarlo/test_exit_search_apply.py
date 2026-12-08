"""Task 4 — exit search apply path (eligible / search_strategy / confirm_and_apply / record).

Every DB touch, backtest, panel rebuild and subprocess is stubbed: fake
connections and an injected runner only.
"""
from __future__ import annotations

import pytest

from execution import backtest_coupled_recs as bcr
from execution import regime_param_override as rpo
from montecarlo import exit_search as es
from montecarlo import gate
from strategies import eligibility_manager as em


class FakeCur:
    def __init__(self, conn):
        self.conn = conn
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.conn.sql.append((" ".join(sql.split()), params))
        self._rows = list(self.conn.results.pop(0)) if self.conn.results else []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def close(self):
        pass


class FakeConn:
    def __init__(self, results=None):
        self.sql, self.results = [], list(results or [])
        self.commits = self.rollbacks = 0
        self.closed = False

    def cursor(self, *a, **k):
        return FakeCur(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


def cand_result(sid="S_ZZX", stop=2.0, target=1.5, regimes=("LOW_VOL",)):
    return {"strategy_id": sid, "base_run_id": "11111111-1111-1111-1111-111111111111",
            "regimes": list(regimes), "decision": "candidate", "reasons": [],
            "candidate": {"stop_scale": stop, "target_scale": target},
            "n_trades": 500, "pbo": 0.1, "baseline_sharpe": 0.5, "candidate_sharpe": 0.8,
            "p_improve": 0.95, "dsr": 0.97, "kernel_match": 1.0, "grid": [],
            "gap_fill": "level"}


@pytest.fixture
def apply_env(monkeypatch):
    st = {"existing": {}, "set_params": [], "runner": [], "panel": [], "reassign": [],
          "resolver": (None, None), "stored": {"sharpe": 0.5}, "chosen_base": None,
          "metrics": {"sharpe": 0.9, "total_trades": 400}, "runner_raises": None,
          "primary": "11111111-1111-1111-1111-111111111111", "cconns": [],
          "set_params_raises_on": None}
    monkeypatch.setattr(rpo, "gate_on", lambda: True)
    monkeypatch.setattr(es, "_existing_params", lambda conn, sid: {
        k: dict(v) for k, v in st["existing"].items()})
    monkeypatch.setattr(gate, "_primary_run_id", lambda conn, sid: st["primary"])
    monkeypatch.setattr(bcr, "_chosen_resolver", lambda sid: st["resolver"])
    monkeypatch.setattr(bcr, "_chosen_baseline_sharpe", lambda sid, tier: st["chosen_base"])
    monkeypatch.setattr(bcr, "_stored_baseline", lambda sid: st["stored"])
    monkeypatch.setattr(es, "_rebuild_panel", lambda sid: st["panel"].append(sid))
    monkeypatch.setattr(es, "_reassign", lambda sid: st["reassign"].append(sid) or 0)

    def set_params(**kw):
        if st["set_params_raises_on"] and kw["regime_state"] == st["set_params_raises_on"] \
                and kw.get("reason", "").startswith("mc exit search"):
            raise RuntimeError("db gone")
        st["set_params"].append(kw)
        return {}
    monkeypatch.setattr(em, "set_params", set_params)

    def runner(sid, param_override, max_hold_days=None, resolver=None):
        st["runner"].append({"sid": sid, "map": param_override, "resolver": resolver})
        if st["runner_raises"]:
            raise st["runner_raises"]
        c = FakeConn(results=st.get("cconn_results"))
        st["cconns"].append(c)
        seq = st.get("metrics_seq")
        m = seq[len(st["runner"]) - 1] if seq else st["metrics"]
        return c, f"run-{len(st['runner'])}", dict(m)
    st["runner_fn"] = runner
    return st


# (a) confirm improves
def test_confirm_better_applies(apply_env):
    st = apply_env
    st["existing"] = {"LOW_VOL": {"stop_pct": None, "target_pct": None,
                                  "stop_scale": None, "target_scale": None},
                      "HIGH_VOL": {"stop_pct": None, "target_pct": None,
                                   "stop_scale": None, "target_scale": None}}
    res = es.confirm_and_apply(FakeConn(), cand_result(regimes=("LOW_VOL", "HIGH_VOL")),
                               dry_run=False, runner=st["runner_fn"])
    assert res["applied"] is True and res["decision"] == "applied"
    assert res["new_run_id"] == "run-1" and res["confirm_sharpe"] == 0.9
    assert res["confirm_baseline"] == 0.5
    assert [p["regime_state"] for p in st["set_params"]] == ["LOW_VOL", "HIGH_VOL"]
    for p in st["set_params"]:
        assert p["stop_scale"] == 2.0 and p["target_scale"] == 1.5
        assert p["actor"] == "mc_exit_search" and p["source"] == "mc_exit_search"
        assert "stop_pct" not in p and "target_pct" not in p
        assert p["bt_sharpe_before"] == 0.5 and p["bt_sharpe_after"] == 0.9
    c = st["cconns"][0]
    assert c.commits == 1 and c.closed
    assert st["runner"][0]["map"] == {"LOW_VOL": {"stop_scale": 2.0, "target_scale": 1.5},
                                      "HIGH_VOL": {"stop_scale": 2.0, "target_scale": 1.5}}
    assert st["panel"] == ["S_ZZX"] and st["reassign"] == []


# (b) confirm not better
def test_confirm_not_better_rolls_back(apply_env):
    st = apply_env
    st["metrics"] = {"sharpe": 0.4, "total_trades": 400}
    res = es.confirm_and_apply(FakeConn(), cand_result(), dry_run=False, runner=st["runner_fn"])
    assert res["applied"] is False and res["apply_reason"] == "confirm_not_better"
    assert res["decision"] == "confirm_rejected"
    assert st["set_params"] == [] and st["panel"] == []
    c = st["cconns"][0]
    assert c.rollbacks >= 1 and c.commits == 0 and c.closed


def test_confirm_too_few_trades_rejected(apply_env):
    st = apply_env
    st["metrics"] = {"sharpe": 2.0, "total_trades": 29}
    res = es.confirm_and_apply(FakeConn(), cand_result(), dry_run=False, runner=st["runner_fn"])
    assert res["applied"] is False and st["set_params"] == []


# (c) runner raises
def test_runner_raises_nothing_written_and_recorded(apply_env):
    st = apply_env
    st["runner_raises"] = MemoryError("oom-killed")
    res = es.confirm_and_apply(FakeConn(), cand_result(), dry_run=False, runner=st["runner_fn"])
    assert res["applied"] is False and res["decision"] == "error"
    assert "oom-killed" in res["apply_reason"] and "MemoryError" in res["apply_reason"]
    assert st["set_params"] == [] and st["panel"] == []
    conn = FakeConn(results=[[], [(42,)]])
    assert es.record(conn, res) == 42
    assert conn.commits == 1
    ins = [s for s, _ in conn.sql if s.startswith("INSERT INTO strategy_mc_searches")]
    assert len(ins) == 1


def test_set_params_failure_restores_and_rolls_back(apply_env):
    st = apply_env
    st["existing"] = {"LOW_VOL": {"stop_pct": 0.05, "target_pct": None,
                                  "stop_scale": 1.5, "target_scale": None}}
    st["set_params_raises_on"] = "HIGH_VOL"
    res = es.confirm_and_apply(FakeConn(), cand_result(regimes=("LOW_VOL", "HIGH_VOL")),
                               dry_run=False, runner=st["runner_fn"])
    assert res["applied"] is False and res["decision"] == "error"
    assert res["apply_reason"].startswith("apply_failed")
    # LOW_VOL written then restored to its prior values
    assert [p["regime_state"] for p in st["set_params"]] == ["LOW_VOL", "LOW_VOL"]
    restore = st["set_params"][1]
    assert restore["stop_scale"] == 1.5 and restore["target_scale"] == em.NULL_SENTINEL
    c = st["cconns"][0]
    assert c.commits == 0 and c.rollbacks >= 1 and c.closed
    assert st["panel"] == []


# (d) composition + clamp
def test_compose_existing_scale():
    comp, why = es.compose_scales({"LOW_VOL": {"stop_scale": 1.5, "target_scale": None}},
                                  {"stop_scale": 2.0, "target_scale": 1.0}, ["LOW_VOL"])
    assert comp["LOW_VOL"]["stop_scale"] == pytest.approx(3.0)
    assert comp["LOW_VOL"]["target_scale"] is None          # x1.0 on NULL stays NULL
    assert not any("clamped" in w for w in why)


def test_compose_clamps_to_bounds():
    comp, why = es.compose_scales({"LOW_VOL": {"stop_scale": 1.5, "target_scale": 4.0}},
                                  {"stop_scale": 3.0, "target_scale": 2.0}, ["LOW_VOL"])
    assert comp["LOW_VOL"]["stop_scale"] == 4.0
    assert comp["LOW_VOL"]["target_scale"] == 6.0
    assert any("clamped" in w and "stop_scale" in w for w in why)
    assert any("clamped" in w and "target_scale" in w for w in why)


def test_compose_quarter_scale_clamps_at_lower_bound():
    """0.25× candidate on an existing 0.5 scale composes to 0.125 ⇒ clamped
    up to the 0.25 floor on both axes (bounds unchanged by the grid widening)."""
    comp, why = es.compose_scales({"LOW_VOL": {"stop_scale": 0.5, "target_scale": 0.5}},
                                  {"stop_scale": 0.25, "target_scale": 0.25}, ["LOW_VOL"])
    assert comp["LOW_VOL"] == {"stop_scale": 0.25, "target_scale": 0.25}
    assert sum("clamped" in w for w in why) == 2
    comp, why = es.compose_scales({}, {"stop_scale": 0.25, "target_scale": 0.25}, ["LOW_VOL"])
    assert comp["LOW_VOL"] == {"stop_scale": 0.25, "target_scale": 0.25} and why == []


def test_clamp_recorded_in_apply_reasons(apply_env):
    st = apply_env
    st["existing"] = {"LOW_VOL": {"stop_pct": None, "target_pct": None,
                                  "stop_scale": 1.5, "target_scale": None}}
    res = es.confirm_and_apply(FakeConn(), cand_result(stop=3.0, target=1.0),
                               dry_run=False, runner=st["runner_fn"])
    assert res["applied"] is True
    assert any("clamped" in r for r in res["reasons"])
    assert st["set_params"][0]["stop_scale"] == 4.0
    # composed target 1.0 on a NULL target_scale: left NULL (None = keep)
    assert st["set_params"][0]["target_scale"] is None


# (e) the override map carries regimes outside result['regimes'] unchanged
def test_override_map_keeps_other_regimes():
    existing = {"LOW_VOL": {"stop_pct": 0.05, "target_pct": None, "stop_scale": None,
                            "target_scale": None},
                "CRISIS": {"stop_pct": 0.1, "target_pct": 0.2, "stop_scale": 0.75,
                           "target_scale": None},
                "HIGH_VOL": {"stop_pct": None, "target_pct": None, "stop_scale": None,
                             "target_scale": None}}
    comp, _ = es.compose_scales(existing, {"stop_scale": 2.0, "target_scale": 1.5}, ["LOW_VOL"])
    m = es.build_override_map(existing, comp)
    assert m["CRISIS"] == {"stop_pct": 0.1, "target_pct": 0.2, "stop_scale": 0.75}
    assert m["LOW_VOL"] == {"stop_pct": 0.05, "stop_scale": 2.0, "target_scale": 1.5}
    assert "HIGH_VOL" not in m


def test_dry_run_no_runner_no_writes(apply_env):
    st = apply_env
    res = es.confirm_and_apply(FakeConn(), cand_result(), dry_run=True, runner=st["runner_fn"])
    assert st["runner"] == [] and st["set_params"] == [] and res["applied"] is False
    assert res["apply_reason"] == "dry_run" and res["decision"] == "candidate"
    assert res["composed"]["LOW_VOL"]["stop_scale"] == 2.0


def test_gate_off_refuses(apply_env, monkeypatch):
    st = apply_env
    monkeypatch.setattr(rpo, "gate_on", lambda: False)
    res = es.confirm_and_apply(FakeConn(), cand_result(), dry_run=False, runner=st["runner_fn"])
    assert st["runner"] == [] and res["apply_reason"] == "coupling_gate_off"


def test_stale_base_run_refuses(apply_env):
    st = apply_env
    st["primary"] = "22222222-2222-2222-2222-222222222222"
    res = es.confirm_and_apply(FakeConn(), cand_result(), dry_run=False, runner=st["runner_fn"])
    assert st["runner"] == [] and res["apply_reason"] == "stale_base_run"


def test_keep_baseline_is_not_confirmed(apply_env):
    st = apply_env
    r = cand_result()
    r["decision"] = "keep_baseline"
    res = es.confirm_and_apply(FakeConn(), r, dry_run=False, runner=st["runner_fn"])
    assert st["runner"] == [] and res["decision"] == "keep_baseline"


def test_chosen_tier_probe_then_full_canonical(apply_env):
    st = apply_env
    st["resolver"] = ("RESOLVER", "tier_liquid")
    st["chosen_base"] = 0.7
    res = es.confirm_and_apply(FakeConn(), cand_result(), dry_run=False, runner=st["runner_fn"])
    assert res["applied"] is True and res["confirm_baseline"] == 0.7
    assert res["confirm_baseline_source"] == "chosen:tier_liquid"
    assert [r["resolver"] for r in st["runner"]] == ["RESOLVER", None]
    assert st["runner"][0]["map"] == st["runner"][1]["map"]
    probe, full = st["cconns"]
    assert probe.commits == 0 and probe.rollbacks >= 1 and probe.closed
    assert full.commits == 1 and res["new_run_id"] == "run-2"
    assert st["reassign"] == ["S_ZZX"]


def test_chosen_tier_without_shrink_baseline_refuses(apply_env):
    st = apply_env
    st["resolver"] = ("RESOLVER", "tier_liquid")
    res = es.confirm_and_apply(FakeConn(), cand_result(), dry_run=False, runner=st["runner_fn"])
    assert st["runner"] == [] and st["set_params"] == []
    assert res["applied"] is False and res["decision"] == "confirm_rejected"
    assert res["apply_reason"] == "no_chosen_baseline"


# I2 — compute window inside the confirm
def test_window_before_first_run_refuses(apply_env):
    st = apply_env
    leads = []
    res = es.confirm_and_apply(FakeConn(), cand_result(), dry_run=False, runner=st["runner_fn"],
                               window_hit=lambda lead: leads.append(lead) or True)
    assert leads == [60] and st["runner"] == [] and st["set_params"] == []
    assert res["decision"] == "confirm_rejected" and res["apply_reason"] == "window"


def test_chosen_tier_window_leads_and_second_run_hit(apply_env):
    st = apply_env
    st["resolver"] = ("RESOLVER", "tier_liquid")
    st["chosen_base"] = 0.7
    leads = []

    def hit(lead):
        leads.append(lead)
        return len(leads) == 2            # free at the first check, hit before the canonical run
    res = es.confirm_and_apply(FakeConn(), cand_result(), dry_run=False, runner=st["runner_fn"],
                               window_hit=hit)
    assert leads == [80, 45]
    assert len(st["runner"]) == 1 and st["set_params"] == [] and st["panel"] == []
    probe = st["cconns"][0]
    assert probe.commits == 0 and probe.rollbacks >= 1 and probe.closed
    assert res["applied"] is False and res["apply_reason"] == "window"
    assert res["decision"] == "confirm_rejected"


def test_window_free_applies(apply_env):
    st = apply_env
    leads = []
    res = es.confirm_and_apply(FakeConn(), cand_result(), dry_run=False, runner=st["runner_fn"],
                               window_hit=lambda lead: leads.append(lead) or False)
    assert res["applied"] is True and leads == [60]


# C1 — edge candidates are never confirmed
def test_candidate_at_edge_not_confirmed(apply_env):
    st = apply_env
    r = cand_result(stop=0.25, target=0.25)
    r["decision"], r["reasons"] = "candidate_at_edge", ["grid_edge"]
    res = es.confirm_and_apply(FakeConn(), r, dry_run=False, runner=st["runner_fn"])
    assert st["runner"] == [] and st["set_params"] == []
    assert res["decision"] == "candidate_at_edge" and res["applied"] is False


# M3 — confirm vs base window end dates
def test_end_dates_recorded(apply_env):
    import datetime as dt
    st = apply_env
    st["stored"] = {"sharpe": 0.5, "end_date": dt.date(2026, 12, 1)}
    st["cconn_results"] = [[(dt.date(2026, 12, 7),)]]
    res = es.confirm_and_apply(FakeConn(), cand_result(), dry_run=False, runner=st["runner_fn"])
    assert res["applied"] is True
    assert res["base_end_date"] == "2026-12-01" and res["confirm_end_date"] == "2026-12-07"
    conn = FakeConn(results=[[], [(1,)]])
    es.record(conn, res)
    chosen = conn.sql[1][1][5].adapted
    assert chosen["base_end_date"] == "2026-12-01" and chosen["confirm_end_date"] == "2026-12-07"


# (g) eligibility
@pytest.mark.parametrize("reg,verd,ok,why", [
    (("approved", False), "pass", True, "ok"),
    (("pending_approval", False), "pass", False, "registry status=pending_approval"),
    ((None, False), "pass", False, "registry status=None"),
    (("approved", True), "pass", False, "benchmark sleeve"),
    (("approved", False), "fail", False, "mc verdict=fail"),
    (("approved", False), None, False, "mc verdict=None"),
])
def test_eligible(monkeypatch, reg, verd, ok, why):
    monkeypatch.setattr(gate, "_registry", lambda conn, sid: reg)
    seen = {}

    def sv(conn, sid, *, enforced_only=False):
        seen["enforced_only"] = enforced_only
        return verd
    monkeypatch.setattr(gate, "strategy_verdict", sv)
    assert es.eligible(None, "S_ZZX") == (ok, why)
    if reg == ("approved", False):
        assert seen["enforced_only"] is True


# record
def test_record_supersedes_then_inserts():
    res = cand_result()
    res.update({"decision": "applied", "applied": True, "new_run_id": "33333333-3333-3333-3333-333333333333",
                "confirm_sharpe": 0.9, "confirm_baseline": 0.5, "apply_reason": "confirm_better",
                "composed": {"LOW_VOL": {"stop_scale": 2.0, "target_scale": 1.5}}})
    conn = FakeConn(results=[[], [(7,)]])
    assert es.record(conn, res) == 7
    (up, up_p), (ins, ins_p) = conn.sql
    assert up.startswith("UPDATE strategy_mc_searches SET superseded = TRUE")
    assert "stage = 'exit'" in up and "DELETE" not in up.upper()
    assert up_p == ("S_ZZX",)
    assert ins.startswith("INSERT INTO strategy_mc_searches")
    vals = ins_p
    assert vals[0] == "S_ZZX" and vals[1] == "exit"
    chosen = vals[5].adapted
    for k in ("stop_scale", "target_scale", "baseline_sharpe", "candidate_sharpe", "p_improve",
              "dsr", "kernel_match", "n_trades", "regimes", "confirm_sharpe",
              "confirm_baseline", "composed", "gap_fill"):
        assert k in chosen, k
    assert vals[6] == "applied" and vals[7] == res["new_run_id"] and vals[-1] is True
    assert conn.commits == 1


def test_record_superseded_row_leaves_older_rows():
    res = cand_result()
    res.update({"decision": "confirm_rejected", "apply_reason": "window", "superseded": True})
    conn = FakeConn(results=[[(9,)]])
    assert es.record(conn, res) == 9
    assert len(conn.sql) == 1 and conn.sql[0][0].startswith("INSERT INTO strategy_mc_searches")
    assert conn.sql[0][1][-2] is True and conn.sql[0][1][-1] is False


def test_record_rolls_back_on_failure():
    class Boom(FakeConn):
        def cursor(self, *a, **k):
            c = FakeCur(self)

            def ex(sql, params=None):
                raise RuntimeError("insert failed")
            c.execute = ex
            return c
    conn = Boom()
    with pytest.raises(RuntimeError):
        es.record(conn, cand_result())
    assert conn.rollbacks == 1 and conn.commits == 0


# search_strategy: eligible-cell filter, seed, regimes
def test_search_strategy_filters_to_eligible_cells(monkeypatch):
    import types
    import numpy as np  # noqa: F401
    from montecarlo import series, kernel, verdict

    trades = ([{"entry_regime": "LOW_VOL", "id": i} for i in range(5)]
              + [{"entry_regime": "HIGH_VOL", "id": i} for i in range(3)]
              + [{"entry_regime": "CRISIS", "id": i} for i in range(2)])
    ss = types.SimpleNamespace(
        run_id="11111111-1111-1111-1111-111111111111", instrument_class="equity",
        trade_set="full", bars={}, run_config={"start_date": "2020-01-01",
                                               "end_date": "2024-01-01", "gap_fill": "open"},
        rows={"ALL": types.SimpleNamespace(trades=trades)})
    monkeypatch.setattr(series, "load_strategy_series", lambda conn, sid, **k: ss)
    monkeypatch.setattr(kernel, "engine_prices_loader", lambda: None)
    monkeypatch.setattr(kernel, "BarStore", lambda bars: "STORE")
    monkeypatch.setattr(es, "_cell_eligibility",
                        lambda conn, sid: {"LOW_VOL": True, "HIGH_VOL": False, "CRISIS": True})
    seen = {}

    def fake_search(tr, store, run_config, *, seed, n_bootstrap=5000, block_floor=5):
        seen.update(n=len(tr), regs={t["entry_regime"] for t in tr}, seed=seed,
                    store=store, nb=n_bootstrap)
        return {"decision": "keep_baseline", "reasons": ["baseline_is_best"], "n_trades": len(tr)}
    monkeypatch.setattr(es, "search", fake_search)
    out = es.search_strategy(None, "S_ZZX", cfg=dict(verdict.DEFAULTS))
    import zlib
    assert seen["n"] == 7 and seen["regs"] == {"LOW_VOL", "CRISIS"}
    assert seen["seed"] == zlib.crc32(b"11111111-1111-1111-1111-111111111111:exit_search")
    assert out["regimes"] == ["LOW_VOL", "CRISIS"] and out["strategy_id"] == "S_ZZX"
    assert out["base_run_id"] == ss.run_id and out["gap_fill"] == "open"
    assert out["median_distances"] == {}          # fixture trades carry no levels


def test_search_strategy_ends_read_txn_before_replay(monkeypatch):
    import types
    from montecarlo import series, kernel, verdict
    ss = types.SimpleNamespace(
        run_id="r1", instrument_class="equity", trade_set="full", bars={},
        run_config={"start_date": "2020-01-01", "end_date": "2024-01-01"},
        rows={"ALL": types.SimpleNamespace(trades=[{"entry_regime": "LOW_VOL"}])})
    monkeypatch.setattr(series, "load_strategy_series", lambda conn, sid, **k: ss)
    monkeypatch.setattr(kernel, "engine_prices_loader", lambda: None)
    monkeypatch.setattr(kernel, "BarStore", lambda bars: "STORE")
    monkeypatch.setattr(es, "_cell_eligibility", lambda conn, sid: {"LOW_VOL": True})
    conn = FakeConn()
    seen = {}

    def fake_search(tr, store, run_config, **k):
        seen["rollbacks"] = conn.rollbacks
        return {"decision": "insufficient", "reasons": [], "n_trades": 1}
    monkeypatch.setattr(es, "search", fake_search)
    es.search_strategy(conn, "S_ZZX", cfg=dict(verdict.DEFAULTS))
    assert seen["rollbacks"] >= 1


def test_search_strategy_no_primary_run(monkeypatch):
    from montecarlo import series, kernel
    monkeypatch.setattr(series, "load_strategy_series", lambda conn, sid, **k: None)
    monkeypatch.setattr(kernel, "engine_prices_loader", lambda: None)
    out = es.search_strategy(None, "S_ZZX", cfg={})
    assert out["decision"] == "insufficient" and out["base_run_id"] is None


def test_search_strategy_unsupported_config(monkeypatch):
    import types
    from montecarlo import series, kernel
    ss = types.SimpleNamespace(run_id="r", instrument_class="equity", trade_set="full",
                               bars={}, run_config={"methodology": "options straddle"},
                               rows={"ALL": types.SimpleNamespace(trades=[])})
    monkeypatch.setattr(series, "load_strategy_series", lambda conn, sid, **k: ss)
    monkeypatch.setattr(kernel, "engine_prices_loader", lambda: None)
    monkeypatch.setattr(es, "search", lambda *a, **k: pytest.fail("must not search"))
    out = es.search_strategy(None, "S_ZZX", cfg={})
    assert out["decision"] == "unsupported" and "options" in " ".join(out["reasons"])


def test_cell_eligibility_missing_row_is_not_eligible():
    conn = FakeConn(results=[[("LOW_VOL", True), ("HIGH_VOL", False)]])
    cells = es._cell_eligibility(conn, "S_ZZX")
    assert cells == {"LOW_VOL": True, "HIGH_VOL": False}
    assert es.eligible_cells(cells) == ["LOW_VOL"]


# F2 — confirm must show a real effect
@pytest.mark.parametrize("cs,ok", [(0.58, False), (0.5999, False), (0.62, True), (0.9, True)])
def test_confirm_min_delta(apply_env, cs, ok):
    st = apply_env
    st["metrics"] = {"sharpe": cs, "total_trades": 400}
    res = es.confirm_and_apply(FakeConn(), cand_result(), dry_run=False, runner=st["runner_fn"])
    assert es.CONFIRM_MIN_DELTA == 0.10
    assert res["applied"] is ok
    if not ok:
        assert res["apply_reason"] == "confirm_not_better" and st["set_params"] == []


def test_chosen_tier_full_run_worse_refuses(apply_env):
    st = apply_env
    st["resolver"] = ("RESOLVER", "tier_liquid")
    st["chosen_base"] = 0.7
    st["stored"] = {"sharpe": 0.5}
    st["metrics_seq"] = [{"sharpe": 0.9, "total_trades": 400},
                         {"sharpe": 0.45, "total_trades": 900}]
    res = es.confirm_and_apply(FakeConn(), cand_result(), dry_run=False, runner=st["runner_fn"])
    assert len(st["runner"]) == 2
    assert res["applied"] is False and res["decision"] == "confirm_rejected"
    assert res["apply_reason"] == "full_run_worse"
    assert st["set_params"] == [] and st["panel"] == [] and st["reassign"] == []
    probe, full = st["cconns"]
    assert full.commits == 0 and full.rollbacks >= 1 and full.closed


def test_chosen_tier_full_run_at_least_base_applies(apply_env):
    st = apply_env
    st["resolver"] = ("RESOLVER", "tier_liquid")
    st["chosen_base"] = 0.7
    st["stored"] = {"sharpe": 0.5}
    st["metrics_seq"] = [{"sharpe": 0.9, "total_trades": 400},
                         {"sharpe": 0.5, "total_trades": 900}]
    res = es.confirm_and_apply(FakeConn(), cand_result(), dry_run=False, runner=st["runner_fn"])
    assert res["applied"] is True and res["confirm_full_baseline"] == 0.5


def test_chosen_tier_without_full_baseline_refuses(apply_env):
    st = apply_env
    st["resolver"] = ("RESOLVER", "tier_liquid")
    st["chosen_base"] = 0.7
    st["stored"] = {}
    res = es.confirm_and_apply(FakeConn(), cand_result(), dry_run=False, runner=st["runner_fn"])
    assert st["runner"] == [] and res["apply_reason"] == "no_full_baseline"


# F8 — live bracket bounds, checked before any compute
@pytest.mark.parametrize("dist,stop,target,bad", [
    ({"stop": 0.04, "target": 0.08}, 2.0, 1.5, False),
    ({"stop": 0.04, "target": 0.08}, 0.2, 1.5, True),       # stop 0.8 % < 1 %
    ({"stop": 0.03, "target": 0.08}, 0.25, 1.5, True),      # 0.25× grid edge: stop 0.75 % < 1 %
    ({"stop": 0.04, "target": 0.03}, 1.0, 0.25, True),      # 0.25× target 0.75 % < 1 %
    ({"stop": 0.06, "target": 0.08}, 0.25, 0.25, False),    # 0.25× both: 1.5 % / 2 % in bounds
    ({"stop": 0.30, "target": 0.08}, 2.0, 1.5, True),       # stop 60 % > 50 %
    ({"stop": 0.04, "target": 0.20}, 2.0, 3.0, True),       # target 60 %
    ({"stop": 0.04, "target": None}, 2.0, 40.0, False)])    # absent leg not checked
def test_live_bounds_refuse_before_compute(apply_env, dist, stop, target, bad):
    st = apply_env
    r = cand_result(stop=stop, target=target)
    r["median_distances"] = {"LOW_VOL": dist, "HIGH_VOL": {"stop": 0.9, "target": 0.9}}
    res = es.confirm_and_apply(FakeConn(), r, dry_run=False, runner=st["runner_fn"])
    if bad:
        assert st["runner"] == [] and st["set_params"] == []
        assert res["decision"] == "confirm_rejected"
        assert res["apply_reason"] == "distance_out_of_live_bounds"
        assert any(x.startswith("live_bounds LOW_VOL") for x in res["reasons"])
    else:
        assert res["apply_reason"] != "distance_out_of_live_bounds"


def test_live_bounds_refuse_in_dry_run_too(apply_env):
    st = apply_env
    r = cand_result(stop=0.2)
    r["median_distances"] = {"LOW_VOL": {"stop": 0.04, "target": 0.08}}
    res = es.confirm_and_apply(FakeConn(), r, dry_run=True, runner=st["runner_fn"])
    assert res["apply_reason"] == "distance_out_of_live_bounds" and st["runner"] == []


def test_median_distances_from_stored_levels():
    trades = [
        {"entry_regime": "LOW_VOL", "entry_price": 100.0, "signal_stop": 96.0,
         "signal_target": 110.0},
        {"entry_regime": "LOW_VOL", "entry_price": 100.0, "signal_stop": 98.0,
         "signal_target": None},
        {"entry_regime": "LOW_VOL", "entry_price": 50.0, "signal_stop": 52.0,     # short
         "signal_target": 45.0},
        {"entry_regime": "LOW_VOL", "entry_price": 100.0, "signal_stop": 1.0,
         "exit_reason": "strategy_exit:x"},                                       # hook: ignored
        {"entry_regime": "CRISIS", "entry_price": None, "signal_stop": 90.0}]
    md = es.median_distances(trades)
    assert md["LOW_VOL"]["stop"] == pytest.approx(0.04)
    assert md["LOW_VOL"]["target"] == pytest.approx(0.10)
    assert "CRISIS" not in md
