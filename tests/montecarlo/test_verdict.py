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
