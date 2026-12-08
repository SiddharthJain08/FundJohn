"""Task 8 — the MC gate (src/montecarlo/gate.py).

Fully faked DB: FakeDB interprets the handful of statements gate.py issues
against in-memory state. The manifest seam (gate._manifest_transition) is
monkeypatched in every test — nothing here touches the real DB or
src/strategies/manifest.json.
"""
from __future__ import annotations

import re

import pytest

from montecarlo import gate

WRITE_RE = re.compile(r"^\s*(INSERT|UPDATE|DELETE)\b", re.I)


class FakeDB:
    """registry: {sid: {'status', 'sleeve'}}; params: {(sid, regime): eligible};
    verdicts: list of dicts {id, strategy_id, regime, verdict, superseded}."""

    def __init__(self, registry=None, params=None, verdicts=None, log=None, primaries=None):
        self.registry = registry or {}
        self.primaries = primaries   # {sid: run_id}; None = every sid's primary is f"r_{sid}"
        self.params = params or {}
        self.verdicts = verdicts or []
        self.audit: list = []
        self.log = log if log is not None else []
        self.commits = 0

    # connection API
    def cursor(self, cursor_factory=None):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1
        self.log.append(("commit",))

    def rollback(self):
        self.log.append(("rollback",))

    @property
    def writes(self):
        return [e for e in self.log if e[0] == "sql" and WRITE_RE.match(e[1])]


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._rows = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def close(self):
        pass

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def execute(self, sql, params=()):
        db = self.db
        db.log.append(("sql", sql, tuple(params or ())))
        s = " ".join(sql.split())
        self._rows, self.rowcount = [], 0
        cur = [v for v in db.verdicts if not v["superseded"]]
        if "(config ->> 'enforced') = 'true'" in s:
            cur = [v for v in cur if v.get("enforced", True)]
        if s.startswith("SELECT id, regime, verdict FROM strategy_mc_verdicts_current"):
            sid = params[0]
            self._rows = [(v["id"], v["regime"], v["verdict"]) for v in cur
                          if v["strategy_id"] == sid]
        elif s.startswith("SELECT regime FROM strategy_mc_verdicts_current"):
            sid = params[0]
            self._rows = [(v["regime"],) for v in cur if v["strategy_id"] == sid
                          and v["verdict"] == "fail" and v["regime"] != "ALL"]
        elif s.startswith("SELECT regime, verdict FROM strategy_mc_verdicts_current"):
            sid = params[0]
            self._rows = [(v["regime"], v["verdict"]) for v in cur if v["strategy_id"] == sid]
        elif s.startswith("SELECT status, (parameters ->> 'benchmark_sleeve') FROM strategy_registry"):
            r = db.registry.get(params[0])
            self._rows = [(r["status"], "true" if r.get("sleeve") else None)] if r else []
        elif s.startswith("SELECT run_id::text FROM strategy_backtest_runs"):
            sid = params[0]
            rid = (f"r_{sid}" if db.primaries is None else db.primaries.get(sid))
            self._rows = [(rid,)] if rid is not None else []
        elif s.startswith("SELECT regime_state, eligible FROM strategy_regime_params"):
            sid = params[0]
            self._rows = [(rg, el) for (s_, rg), el in db.params.items() if s_ == sid]
        elif s.startswith("UPDATE strategy_registry SET status='deprecated'"):
            sid = params[1]
            r = db.registry.get(sid)
            if r and r["status"] == "approved":
                r["status"] = "deprecated"
                self.rowcount = 1
        elif s.startswith("UPDATE strategy_registry SET status='pending_approval'"):
            r = db.registry.get(params[0])
            if r:
                r["status"] = "pending_approval"
                self.rowcount = 1
        elif s.startswith("UPDATE strategy_regime_params SET eligible=false"):
            assert params[0] == "mc_verdict", "set_by must be 'mc_verdict'"
            sid, rg = params[1], params[2]
            if db.params.get((sid, rg)) is True:
                db.params[(sid, rg)] = False
                self.rowcount = 1
        elif s.startswith("UPDATE strategy_mc_verdicts SET superseded=true"):
            for v in db.verdicts:
                if v["strategy_id"] == params[0] and not v["superseded"]:
                    v["superseded"] = True
                    self.rowcount += 1
        elif s.startswith("SELECT value FROM pipeline_config WHERE key"):
            if getattr(db, "cfg_fail", False):
                raise RuntimeError("pipeline_config unreadable")
            v = (getattr(db, "pipeline_config", None) or {}).get(params[0])
            self._rows = [(v,)] if v is not None else []
        elif s.startswith("INSERT INTO strategy_mc_gate_actions"):
            if getattr(db, "audit_fail", False):
                raise RuntimeError("audit insert failed")
            db.audit.append(params)
            self.rowcount = 1
        else:
            raise AssertionError(f"FakeDB: unexpected SQL: {s[:120]}")


def _v(i, sid, regime, verdict):
    return {"id": i, "strategy_id": sid, "regime": regime, "verdict": verdict,
            "superseded": False}


def _result(sid, rows: dict, run_id=None):
    from montecarlo.verdict import judge_strategy
    return {"strategy_id": sid, "run_id": run_id or f"r_{sid}", "verdict": judge_strategy(rows),
            "rows": {rg: {"verdict": v, "reasons": {}} for rg, v in rows.items()}}


def _rows_to_verdicts(sid, rows: dict, start=1):
    return [_v(start + k, sid, rg, v) for k, (rg, v) in enumerate(rows.items())]


@pytest.fixture(autouse=True)
def _gate_on(monkeypatch):
    monkeypatch.setenv("OPENCLAW_MC_GATE", "1")


@pytest.fixture
def manifest_calls(monkeypatch):
    calls = []

    def fake(sid, states, *, actor, reason, log=None):
        calls.append((sid, tuple(states), actor))
        if log is not None:
            log.append(("manifest", sid, tuple(states)))
    monkeypatch.setattr(gate, "_manifest_transition", fake)
    return calls


PASS_TWO_FAIL = {"LOW_VOL": "pass", "TRANSITIONING": "fail", "HIGH_VOL": "fail",
                 "CRISIS": "insufficient", "ALL": "pass"}
ALL_FAIL = {"LOW_VOL": "fail", "TRANSITIONING": "insufficient", "HIGH_VOL": "fail",
            "CRISIS": "insufficient", "ALL": "fail"}


def _db_for(sid, rows, status="approved", sleeve=False, eligible=True):
    return FakeDB(registry={sid: {"status": status, "sleeve": sleeve}},
                  params={(sid, rg): eligible for rg in
                          ("LOW_VOL", "TRANSITIONING", "HIGH_VOL", "CRISIS")},
                  verdicts=_rows_to_verdicts(sid, rows))


# (a)
def test_pass_strategy_two_fail_cells_two_cell_off(manifest_calls):
    db = _db_for("ZZT1", PASS_TWO_FAIL)
    acts = gate.plan_actions(db, [_result("ZZT1", PASS_TWO_FAIL)])
    assert sorted((a["action"], a["regime"]) for a in acts) == [
        ("cell_off", "HIGH_VOL"), ("cell_off", "TRANSITIONING")]
    assert not db.writes, "plan_actions must be a pure read"
    ids = {v["regime"]: v["id"] for v in db.verdicts}
    assert {a["regime"]: a["verdict_id"] for a in acts} == {
        "TRANSITIONING": ids["TRANSITIONING"], "HIGH_VOL": ids["HIGH_VOL"]}
    out = gate.apply_actions(db, acts, dry_run=False)
    assert out == {"cell_off": 2, "deprecate": 0, "skipped": 0,
                   "manifest_errors": [], "audit_errors": []}
    assert db.params[("ZZT1", "TRANSITIONING")] is False
    assert db.params[("ZZT1", "HIGH_VOL")] is False
    assert db.params[("ZZT1", "LOW_VOL")] is True
    upd = [w for w in db.writes if "strategy_regime_params" in w[1]]
    assert all("mc_verdict" in w[2] or "'mc_verdict'" in w[1] for w in upd)
    assert len(db.audit) == 2 and not manifest_calls
    assert db.registry["ZZT1"]["status"] == "approved"


# (b)
def test_fail_strategy_approved_deprecated_registry_first(monkeypatch):
    db = _db_for("ZZT2", ALL_FAIL)
    calls = []

    def fake(sid, states, *, actor, reason, log=None):
        db.log.append(("manifest", sid, tuple(states), actor))
        calls.append(sid)
    monkeypatch.setattr(gate, "_manifest_transition", fake)
    acts = gate.plan_actions(db, [_result("ZZT2", ALL_FAIL)], mode="full")
    assert [(a["action"], a["regime"]) for a in acts] == [("deprecate", None)]
    all_id = next(v["id"] for v in db.verdicts if v["regime"] == "ALL")
    assert acts[0]["verdict_id"] == all_id
    out = gate.apply_actions(db, acts, dry_run=False)
    assert out == {"cell_off": 0, "deprecate": 1, "skipped": 0,
                   "manifest_errors": [], "audit_errors": []}
    assert db.registry["ZZT2"]["status"] == "deprecated"
    kinds = [e[0] if e[0] != "sql"
             else ("reg" if e[1].lstrip().startswith("UPDATE strategy_registry") else "sql")
             for e in db.log]
    i_reg = kinds.index("reg")
    i_man = kinds.index("manifest")
    assert i_reg < i_man
    assert "commit" in kinds[i_reg:i_man], "registry deprecation committed before manifest"
    assert db.log[i_man][3] == "system:mc_verdict"
    assert len(db.audit) == 1
    # no cells touched by a deprecate
    assert all(v is True for v in db.params.values())


def test_manifest_error_keeps_registry_and_continues(monkeypatch):
    db = FakeDB(registry={"ZZT2": {"status": "approved"}, "ZZT3": {"status": "approved"}},
                verdicts=_rows_to_verdicts("ZZT2", ALL_FAIL)
                + _rows_to_verdicts("ZZT3", ALL_FAIL, start=50))
    seen = []

    def fake(sid, states, *, actor, reason, log=None):
        seen.append(sid)
        if sid == "ZZT2":
            raise RuntimeError("strategy ZZT2 not in manifest")
    monkeypatch.setattr(gate, "_manifest_transition", fake)
    acts = gate.plan_actions(db, [_result("ZZT2", ALL_FAIL), _result("ZZT3", ALL_FAIL)], mode="full")
    out = gate.apply_actions(db, acts, dry_run=False)
    assert out["deprecate"] == 2 and seen == ["ZZT2", "ZZT3"]
    assert out["manifest_errors"] == [
        {"strategy_id": "ZZT2", "error": "RuntimeError: strategy ZZT2 not in manifest"}]
    assert db.registry["ZZT2"]["status"] == "deprecated"
    detail = db.audit[0][4]
    assert "not in manifest" in str(detail.adapted if hasattr(detail, "adapted") else detail)


# (c)
@pytest.mark.parametrize("status", ["pending_approval", "candidate", "deprecated"])
def test_fail_non_approved_no_actions(status, manifest_calls):
    db = _db_for("ZZT4", ALL_FAIL, status=status)
    assert gate.plan_actions(db, [_result("ZZT4", ALL_FAIL)]) == []
    db2 = _db_for("ZZT4", PASS_TWO_FAIL, status=status)
    assert gate.plan_actions(db2, [_result("ZZT4", PASS_TWO_FAIL)]) == []


# (d)
def test_sleeve_exempt(manifest_calls):
    db = _db_for("S_beta_spy", ALL_FAIL, sleeve=True)
    assert gate.plan_actions(db, [_result("S_beta_spy", ALL_FAIL)]) == []
    db = _db_for("S_beta_spy", PASS_TWO_FAIL, sleeve=True)
    assert gate.plan_actions(db, [_result("S_beta_spy", PASS_TWO_FAIL)]) == []


# (e)
def test_unverifiable_no_actions(manifest_calls):
    rows = {"LOW_VOL": "unverifiable", "TRANSITIONING": "unverifiable",
            "HIGH_VOL": "insufficient", "CRISIS": "unsupported", "ALL": "unverifiable"}
    db = _db_for("ZZT5", rows)
    assert gate.plan_actions(db, [_result("ZZT5", rows)]) == []


def test_all_row_never_cell_off(manifest_calls):
    rows = {"LOW_VOL": "pass", "ALL": "fail"}
    db = _db_for("ZZT6", rows)
    assert gate.plan_actions(db, [_result("ZZT6", rows)]) == []


def test_already_off_or_missing_cell_no_action(manifest_calls):
    db = _db_for("ZZT7", PASS_TWO_FAIL, eligible=False)
    assert gate.plan_actions(db, [_result("ZZT7", PASS_TWO_FAIL)]) == []
    db = FakeDB(registry={"ZZT7": {"status": "approved"}},
                verdicts=_rows_to_verdicts("ZZT7", PASS_TWO_FAIL))
    assert gate.plan_actions(db, [_result("ZZT7", PASS_TWO_FAIL)]) == []


# (f)
def test_second_apply_zero_writes(manifest_calls):
    db = FakeDB(registry={"ZZT1": {"status": "approved"}, "ZZT2": {"status": "approved"}},
                params={("ZZT1", rg): True for rg in ("LOW_VOL", "TRANSITIONING", "HIGH_VOL", "CRISIS")},
                verdicts=_rows_to_verdicts("ZZT1", PASS_TWO_FAIL)
                + _rows_to_verdicts("ZZT2", ALL_FAIL, start=50))
    results = [_result("ZZT1", PASS_TWO_FAIL), _result("ZZT2", ALL_FAIL)]
    acts = gate.plan_actions(db, results, mode="full")
    out1 = gate.apply_actions(db, acts, dry_run=False)
    assert out1 == {"cell_off": 2, "deprecate": 1, "skipped": 0,
                    "manifest_errors": [], "audit_errors": []}
    n_writes, n_audit, n_man = len(db.writes), len(db.audit), len(manifest_calls)
    # replanning on the new state yields nothing
    assert gate.plan_actions(db, results, mode="full") == []
    # replaying the stale action list writes nothing either
    out2 = gate.apply_actions(db, acts, dry_run=False)
    assert out2 == {"cell_off": 0, "deprecate": 0, "skipped": 3,
                    "manifest_errors": [], "audit_errors": []}
    assert len(db.audit) == n_audit and len(manifest_calls) == n_man
    new_writes = db.writes[n_writes:]
    # conditional UPDATEs may be issued but must change nothing
    assert all(w[1].lstrip().upper().startswith("UPDATE") for w in new_writes)
    assert db.registry["ZZT2"]["status"] == "deprecated"


# (g)
def test_gate_off_zero_writes(monkeypatch, manifest_calls):
    monkeypatch.setenv("OPENCLAW_MC_GATE", "0")
    assert gate.gate_enabled() is False
    db = FakeDB(registry={"ZZT1": {"status": "approved"}, "ZZT2": {"status": "approved"}},
                params={("ZZT1", rg): True for rg in ("LOW_VOL", "TRANSITIONING", "HIGH_VOL", "CRISIS")},
                verdicts=_rows_to_verdicts("ZZT1", PASS_TWO_FAIL)
                + _rows_to_verdicts("ZZT2", ALL_FAIL, start=50))
    acts = gate.plan_actions(db, [_result("ZZT1", PASS_TWO_FAIL), _result("ZZT2", ALL_FAIL)], mode="full")
    assert len(acts) == 3            # report-only still plans
    out = gate.apply_actions(db, acts, dry_run=False)
    assert out == {"cell_off": 2, "deprecate": 1, "skipped": 0,
                   "manifest_errors": [], "audit_errors": []}
    assert db.writes == [] and db.audit == [] and manifest_calls == []
    assert db.commits == 0
    assert gate.mc_failed_cells(db, "ZZT1") == set()


def test_dry_run_zero_writes(manifest_calls):
    db = _db_for("ZZT2", ALL_FAIL)
    acts = gate.plan_actions(db, [_result("ZZT2", ALL_FAIL)], mode="full")
    out = gate.apply_actions(db, acts, dry_run=True)
    assert out == {"cell_off": 0, "deprecate": 1, "skipped": 0,
                   "manifest_errors": [], "audit_errors": []}
    assert db.writes == [] and db.audit == [] and manifest_calls == []


def test_gate_enabled_default(monkeypatch):
    monkeypatch.delenv("OPENCLAW_MC_GATE", raising=False)
    assert gate.gate_enabled() is True
    monkeypatch.setenv("OPENCLAW_MC_GATE", "0")
    assert gate.gate_enabled() is False


def test_mc_failed_cells_and_strategy_verdict():
    db = _db_for("ZZT1", PASS_TWO_FAIL)
    assert gate.mc_failed_cells(db, "ZZT1") == {"TRANSITIONING", "HIGH_VOL"}
    assert gate.strategy_verdict(db, "ZZT1") == "pass"
    db = _db_for("ZZT2", ALL_FAIL)
    assert gate.strategy_verdict(db, "ZZT2") == "fail"
    assert gate.strategy_verdict(db, "ZZT9") is None


def test_mc_failed_cells_fails_open():
    class Boom(FakeDB):
        def cursor(self, cursor_factory=None):
            raise RuntimeError('relation "strategy_mc_verdicts_current" does not exist')
    db = Boom()
    assert gate.mc_failed_cells(db, "ZZT1") == set()
    assert ("rollback",) in db.log


def test_resurrect(manifest_calls):
    db = _db_for("ZZT2", ALL_FAIL, status="deprecated")
    with pytest.raises(ValueError):
        gate.resurrect(db, "ZZT2", actor="system:mc_verdict")
    assert db.writes == [] and manifest_calls == []
    gate.resurrect(db, "ZZT2", actor="operator:alice")
    assert db.registry["ZZT2"]["status"] == "pending_approval"
    assert all(v["superseded"] for v in db.verdicts)
    assert len(db.verdicts) == 5, "never deletes verdict rows"
    assert manifest_calls and manifest_calls[0][0] == "ZZT2"
    assert manifest_calls[0][1][-1] == "candidate"
    assert len(db.audit) == 1 and db.audit[0][2] == "resurrect"
    assert gate.strategy_verdict(db, "ZZT2") is None


class _FakeLSM:
    def __init__(self, state):
        from strategies.lifecycle import StrategyState
        self.state = StrategyState(state)
        self.moves, self.saved = [], 0

    def is_registered(self, sid):
        return sid == "ZZT1"

    def get_state(self, sid):
        return self.state

    def transition(self, sid, tgt, actor, reason):
        self.moves.append(tgt.value)
        self.state = tgt

    def save_manifest(self, path):
        self.saved += 1


@pytest.mark.parametrize("start,states,moves,ok", [
    ("live", ("deprecated",), ["deprecated"], True),
    ("monitoring", ("deprecated",), ["deprecated"], True),
    ("candidate", ("deprecated",), [], False),
    ("deprecated", ("archived", "candidate"), ["archived", "candidate"], True),
    ("archived", ("archived", "candidate"), ["candidate"], True),
    ("candidate", ("archived", "candidate"), [], True),
])
def test_manifest_transition_walk(monkeypatch, start, states, moves, ok):
    from strategies import lifecycle
    lsm = _FakeLSM(start)
    monkeypatch.setattr(lifecycle.LifecycleStateMachine, "from_manifest",
                        classmethod(lambda cls, p: lsm))
    if ok:
        gate._manifest_transition("ZZT1", states, actor=gate.ACTOR, reason="t")
    else:
        with pytest.raises(lifecycle.LifecycleError):
            gate._manifest_transition("ZZT1", states, actor=gate.ACTOR, reason="t")
    assert lsm.moves == moves
    assert lsm.saved == (1 if (ok and moves) else 0)


def test_manifest_transition_unknown_sid(monkeypatch):
    from strategies import lifecycle
    lsm = _FakeLSM("live")
    monkeypatch.setattr(lifecycle.LifecycleStateMachine, "from_manifest",
                        classmethod(lambda cls, p: lsm))
    with pytest.raises(lifecycle.LifecycleError):
        gate._manifest_transition("ZZT9", ("deprecated",), actor=gate.ACTOR, reason="t")
    assert lsm.saved == 0


# ── final fix wave ──────────────────────────────────────────────────────────
# F3: deprecation needs a clean strategy-level fail — any unverifiable /
# unsupported row turns it into cell_off on the failing CELLS only.
@pytest.mark.parametrize("blocker", ["unverifiable", "unsupported"])
def test_fail_with_unverifiable_row_cell_off_not_deprecate(blocker, manifest_calls):
    rows = {"LOW_VOL": "fail", "TRANSITIONING": blocker, "HIGH_VOL": "insufficient",
            "CRISIS": "fail", "ALL": "fail"}
    db = _db_for("ZZT8", rows)
    acts = gate.plan_actions(db, [_result("ZZT8", rows)])
    assert sorted((a["action"], a["regime"]) for a in acts) == [
        ("cell_off", "CRISIS"), ("cell_off", "LOW_VOL")]
    assert all(a["regime"] != "ALL" for a in acts)
    out = gate.apply_actions(db, acts, dry_run=False)
    assert out["deprecate"] == 0 and out["cell_off"] == 2
    assert db.registry["ZZT8"]["status"] == "approved" and not manifest_calls


def test_clean_fail_still_deprecates(manifest_calls):
    rows = {"LOW_VOL": "fail", "TRANSITIONING": "insufficient", "ALL": "fail"}
    db = _db_for("ZZT8", rows)
    acts = gate.plan_actions(db, [_result("ZZT8", rows)], mode="full")
    assert [a["action"] for a in acts] == ["deprecate"]


# F6: a result whose run_id is no longer the primary run drives nothing.
def test_stale_run_no_action(manifest_calls):
    db = FakeDB(registry={"ZZT1": {"status": "approved"}, "ZZT2": {"status": "approved"}},
                params={("ZZT1", rg): True for rg in ("LOW_VOL", "TRANSITIONING", "HIGH_VOL", "CRISIS")},
                verdicts=_rows_to_verdicts("ZZT1", PASS_TWO_FAIL)
                + _rows_to_verdicts("ZZT2", ALL_FAIL, start=50),
                primaries={"ZZT1": "NEWER", "ZZT2": None})
    stale = []
    acts = gate.plan_actions(db, [_result("ZZT1", PASS_TWO_FAIL, run_id="r_ZZT1"),
                                  _result("ZZT2", ALL_FAIL, run_id="r_ZZT2")], stale=stale, mode="full")
    assert acts == [] and stale == ["ZZT1", "ZZT2"]
    db.primaries = {"ZZT1": "r_ZZT1", "ZZT2": "r_ZZT2"}
    stale2 = []
    acts = gate.plan_actions(db, [_result("ZZT1", PASS_TWO_FAIL, run_id="r_ZZT1"),
                                  _result("ZZT2", ALL_FAIL, run_id="r_ZZT2")], stale=stale2, mode="full")
    assert len(acts) == 3 and stale2 == []


def test_result_without_run_id_is_stale(manifest_calls):
    db = _db_for("ZZT2", ALL_FAIL)
    r = _result("ZZT2", ALL_FAIL)
    r["run_id"] = None
    stale = []
    assert gate.plan_actions(db, [r], stale=stale) == [] and stale == ["ZZT2"]


# F8: audit failure after the registry commit is a deprecation, not a skip.
def test_audit_failure_after_registry_counts_as_deprecate(manifest_calls):
    db = _db_for("ZZT2", ALL_FAIL)
    acts = gate.plan_actions(db, [_result("ZZT2", ALL_FAIL)], mode="full")
    db.audit_fail = True
    out = gate.apply_actions(db, acts, dry_run=False)
    assert out["deprecate"] == 1 and out["skipped"] == 0
    assert db.registry["ZZT2"]["status"] == "deprecated"
    assert out["audit_errors"] == [
        {"strategy_id": "ZZT2", "error": "RuntimeError: audit insert failed"}]
    assert manifest_calls and manifest_calls[0][0] == "ZZT2"


# ── follow-up ruling: only enforced rows are enforced ───────────────────────
def test_non_enforced_fail_rows_not_hard_off():
    db = _db_for("ZZT1", PASS_TWO_FAIL)
    for v in db.verdicts:
        v["enforced"] = False                     # e.g. a --no-gate run's rows
    assert gate.mc_failed_cells(db, "ZZT1") == set()
    sql = [e[1] for e in db.log if e[0] == "sql"][-1]
    assert "enforced" in sql
    assert gate.strategy_verdict(db, "ZZT1") == "pass"                  # display reads all
    db2 = _db_for("ZZT2", ALL_FAIL)
    for v in db2.verdicts:
        v["enforced"] = False
    assert gate.strategy_verdict(db2, "ZZT2") == "fail"
    assert gate.strategy_verdict(db2, "ZZT2", enforced_only=True) is None


def test_enforced_fail_rows_honoured():
    db = _db_for("ZZT1", PASS_TWO_FAIL)
    for v in db.verdicts:
        v["enforced"] = True
    assert gate.mc_failed_cells(db, "ZZT1") == {"TRANSITIONING", "HIGH_VOL"}
    db2 = _db_for("ZZT2", ALL_FAIL)
    assert gate.strategy_verdict(db2, "ZZT2", enforced_only=True) == "fail"


# ── gate mode (operator ruling 2026-12-08: cells-only by default) ───────────
def test_cells_only_strategy_fail_two_cells_off_no_deprecate(manifest_calls):
    db = _db_for("ZZT2", ALL_FAIL)
    acts = gate.plan_actions(db, [_result("ZZT2", ALL_FAIL)], mode="cells_only")
    assert [(a["action"], a["regime"]) for a in acts] == [("cell_off", "LOW_VOL"),
                                                          ("cell_off", "HIGH_VOL")]
    assert all(a["detail"]["gate_mode"] == "cells_only" for a in acts)
    assert all(a["detail"]["strategy_verdict"] == "fail" for a in acts)
    assert [a["verdict_id"] for a in acts] == [1, 3]
    out = gate.apply_actions(db, acts, dry_run=False)
    assert out["deprecate"] == 0 and out["cell_off"] == 2
    assert db.registry["ZZT2"]["status"] == "approved" and manifest_calls == []
    assert db.params[("ZZT2", "LOW_VOL")] is False and db.params[("ZZT2", "HIGH_VOL")] is False
    assert db.params[("ZZT2", "TRANSITIONING")] is True


def test_plan_actions_default_mode_is_cells_only(manifest_calls):
    db = _db_for("ZZT2", ALL_FAIL)
    acts = gate.plan_actions(db, [_result("ZZT2", ALL_FAIL)])
    assert [a["action"] for a in acts] == ["cell_off", "cell_off"]


def test_cells_only_fail_with_only_all_row_failing_no_action(manifest_calls):
    rows = {"LOW_VOL": "insufficient", "TRANSITIONING": "insufficient",
            "HIGH_VOL": "insufficient", "CRISIS": "insufficient", "ALL": "fail"}
    db = _db_for("ZZT2", rows)
    assert gate.plan_actions(db, [_result("ZZT2", rows)], mode="cells_only") == []
    assert [a["action"] for a in gate.plan_actions(db, [_result("ZZT2", rows)],
                                                   mode="full")] == ["deprecate"]


@pytest.mark.parametrize("blocker", ["unverifiable", "unsupported"])
def test_cells_only_with_blocker_keeps_blocked_by_detail(blocker, manifest_calls):
    rows = dict(ALL_FAIL, CRISIS=blocker)
    db = _db_for("ZZT8", rows)
    acts = gate.plan_actions(db, [_result("ZZT8", rows)], mode="cells_only")
    assert [a["action"] for a in acts] == ["cell_off", "cell_off"]
    assert all(a["detail"]["deprecate_blocked_by"] == {"CRISIS": blocker}
               and a["detail"]["gate_mode"] == "cells_only" for a in acts)


def test_cells_only_pass_strategy_unchanged(manifest_calls):
    db = _db_for("ZZT1", PASS_TWO_FAIL)
    a1 = gate.plan_actions(db, [_result("ZZT1", PASS_TWO_FAIL)], mode="cells_only")
    a2 = gate.plan_actions(db, [_result("ZZT1", PASS_TWO_FAIL)], mode="full")
    assert a1 == a2 and [a["action"] for a in a1] == ["cell_off", "cell_off"]


@pytest.mark.parametrize("status", ["pending_approval", "candidate", "deprecated"])
def test_cells_only_non_approved_sleeve_stale_unchanged(status, manifest_calls):
    assert gate.plan_actions(_db_for("ZZT4", ALL_FAIL, status=status),
                             [_result("ZZT4", ALL_FAIL)], mode="cells_only") == []
    assert gate.plan_actions(_db_for("S_beta_spy", ALL_FAIL, sleeve=True),
                             [_result("S_beta_spy", ALL_FAIL)], mode="cells_only") == []
    db = _db_for("ZZT2", ALL_FAIL)
    db.primaries = {"ZZT2": "r_new"}
    stale = []
    assert gate.plan_actions(db, [_result("ZZT2", ALL_FAIL)], stale=stale,
                             mode="cells_only") == [] and stale == ["ZZT2"]


def test_plan_actions_rejects_unknown_mode(manifest_calls):
    with pytest.raises(ValueError):
        gate.plan_actions(_db_for("ZZT2", ALL_FAIL), [], mode="deprecate_all")


@pytest.mark.parametrize("stored,expected", [
    (None, "cells_only"), ("full", "full"), (" full\n", "full"), (" FULL ", "cells_only"),
    ("cells_only", "cells_only"), ("", "cells_only"), ("ful", "cells_only"),
    ("true", "cells_only"), ('"full"', "cells_only")])
def test_load_gate_mode(stored, expected):
    db = FakeDB()
    db.pipeline_config = {} if stored is None else {"mc_gate_mode": stored}
    assert gate.load_gate_mode(db) == expected
    assert not db.writes


def test_load_gate_mode_unreadable_is_cells_only():
    db = FakeDB()
    db.cfg_fail = True
    assert gate.load_gate_mode(db) == "cells_only"
    assert ("rollback",) in db.log
