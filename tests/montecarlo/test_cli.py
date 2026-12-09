"""Task 9 — scripts/run_mc_validation.py + the primary-run hook.

Every compute function, the DB, the webhook, the lock/checkpoint paths and
every spawn are stubbed: nothing here touches the real DB, Discord, systemd
or the manifest. finalize_fleet / finalize_single / judge_row run for real
(pure) so the summary counts are the engine's own.
"""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

from montecarlo import hook, verdict

ROOT = Path(__file__).resolve().parents[2]
REGIMES = ("LOW_VOL", "TRANSITIONING", "HIGH_VOL", "CRISIS", "ALL")
SUMMARY_RE = re.compile(
    r"^mc_validation: strategies=\d+ pass=\d+ fail=\d+ insufficient=\d+ unverifiable=\d+ "
    r"unsupported=\d+ cells_off=\d+ deprecated=\d+ manifest_errors=\d+ stale=\d+ "
    r"errors_kept=\d+ gate=(on|off) gate_mode=(cells_only|full) critical_p=\S+ "
    r"elapsed_s=\d+\.\d$", re.M)


def _load_cli():
    spec = importlib.util.spec_from_file_location(
        "run_mc_validation_t9", ROOT / "scripts" / "run_mc_validation.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def fake_result(sid, run_id, p=0.0005, pp=0.99, nan_row=None):
    rows = {}
    for rg in REGIMES:
        st = verdict._row_stats(rg, None, 200)
        st.update({"p_luck": np.float64(p), "p_pos": np.float64(pp), "sharpe": np.float64(1.2),
                   "p_timing": p, "p_selection": p})
        st["reasons"] = {"precedence": "judged", "block": np.int64(7)}
        if rg == nan_row:
            st["p_luck"] = float("nan")
        rows[rg] = st
    return {"strategy_id": sid, "run_id": run_id, "trade_set": "full",
            "instrument_class": "equity", "rows": rows, "config": {"n_null": 1000}}


class FakeConn:
    def __init__(self):
        self.closed = False
        self.rollbacks = 0

    def cursor(self, *a, **k):
        raise AssertionError("tests must not reach a cursor")

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


@pytest.fixture
def env(monkeypatch, tmp_path):
    cli = _load_cli()
    calls = {"compute": [], "persist": [], "store": [], "apply": [], "plan": [],
             "followups": 0, "digest": [], "selfproof": [], "single": [],
             "registered": [], "current_runs": [], "enforced": []}
    rows = [
        {"sid": "S_ZZA", "run_id": "ra", "status": "approved", "sleeve": False},
        {"sid": "S_ZZB", "run_id": "rb", "status": "approved", "sleeve": False},
        {"sid": "S_ZZC", "run_id": "rc", "status": "pending_approval", "sleeve": False},
        {"sid": "S_ZZSLV", "run_id": "rs", "status": "approved", "sleeve": True},
        {"sid": "S_ZZDEP", "run_id": "rd", "status": "deprecated", "sleeve": False},
    ]
    state = {"selfproof_ok": True, "raise_for": set(), "apply_result": None,
             "followup_rc": (0, 0), "cfg": dict(verdict.DEFAULTS), "rows": rows,
             "manifest": {"S_ZZDEP": "deprecated"}, "actions": None, "stale": [],
             "current_runs": {}, "pipeline_config": {}, "clock": [datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)]}

    monkeypatch.delenv("OPENCLAW_MC_GATE", raising=False)
    monkeypatch.setattr(cli, "LOG_DIR", tmp_path)
    monkeypatch.setattr(cli, "LOCK_PATH", tmp_path / ".mc_validation.lock")
    monkeypatch.setattr(cli, "_connect", lambda: FakeConn())
    def now():                     # Monday 10:00Z; tests may queue a moving clock
        return state["clock"].pop(0) if len(state["clock"]) > 1 else state["clock"][0]
    monkeypatch.setattr(cli, "_now_utc", now)

    def registered(conn, sids):
        calls["registered"].append(list(sids))
        return {r["sid"] for r in state["rows"] if r.get("status")}
    monkeypatch.setattr(cli, "_registered_ids", registered)

    def current_runs(conn, sid):
        calls["current_runs"].append(sid)
        return set(state["current_runs"].get(sid, ()))
    monkeypatch.setattr(cli, "_current_verdict_run_ids", current_runs)

    def primary_run(conn, sid):                 # residual F6: per-strategy enforcement
        calls.setdefault("primary", []).append(sid)
        if sid in state.get("primary_err", ()):
            raise RuntimeError("lookup failed")
        return state.get("primary", {}).get(
            sid, next((r["run_id"] for r in state["rows"] if r["sid"] == sid), None))
    monkeypatch.setattr(cli.gate, "_primary_run_id", primary_run)
    monkeypatch.setattr(cli, "_primary_rows", lambda conn: list(state["rows"]))
    monkeypatch.setattr(cli, "_manifest_states", lambda: dict(state["manifest"]))
    monkeypatch.setattr(cli.verdict, "load_cfg", lambda conn=None: dict(state["cfg"]))
    monkeypatch.setattr(cli.verdict, "make_bench_series_for", lambda conn, prices_loader=None: None)

    def compute(conn, sid, *, cfg, bench_series_for):
        calls["compute"].append(sid)
        if sid in state["raise_for"]:
            raise MemoryError("boom")
        return fake_result(sid, next(r["run_id"] for r in state["rows"] if r["sid"] == sid),
                           p=state.get("p", 0.0005))
    monkeypatch.setattr(cli.verdict, "compute_strategy", compute)

    def selfproof(*, seeds, cfg):
        calls["selfproof"].append(seeds)
        return {"null_pass_rate": 0.0, "clustered_null_pass_rate": 0.0,
                "planted_pass_rate": 0.94 if state["selfproof_ok"] else 0.5,
                "ok": state["selfproof_ok"],
                "detail": {"seeds": seeds, "elapsed_s": 1.0, "fixture": {"days": 1500}}}
    monkeypatch.setattr(cli.selfproof, "run_selfproof", selfproof)
    def persist(conn, results, *, dry_run, superseded=False, enforced=False):
        calls["enforced"].append(enforced)
        calls.setdefault("persist_by", []).append(([r["strategy_id"] for r in results], enforced))
        calls["persist"].append(([r["strategy_id"] for r in results], dry_run)
                                + ((True,) if superseded else ()))
        return []
    monkeypatch.setattr(cli.verdict, "persist", persist)
    monkeypatch.setattr(cli, "_store_critical_p", lambda conn, p: calls["store"].append(p))

    def gate_fetchall(conn, sql, params):     # only the gate-mode read reaches gate._fetchall
        assert sql == cli.gate._SQL_GATE_MODE and params == ("mc_gate_mode",), sql
        v = state["pipeline_config"].get(params[0])
        return [(v,)] if v is not None else []
    monkeypatch.setattr(cli.gate, "_fetchall", gate_fetchall)

    def plan(conn, results, stale=None, *, mode):
        calls["plan"].append([r["strategy_id"] for r in results])
        calls.setdefault("plan_mode", []).append(mode)
        if stale is not None:
            stale.extend(state["stale"])
        if state["actions"] is not None:
            return [dict(a) for a in state["actions"]]
        return [{"strategy_id": "S_ZZA", "regime": "CRISIS", "action": "cell_off",
                 "verdict_id": None, "detail": {}}]
    monkeypatch.setattr(cli.gate, "plan_actions", plan)

    def apply(conn, actions, *, dry_run):
        calls["apply"].append(dry_run)
        if state["apply_result"]:
            return dict(state["apply_result"])
        n = lambda k: sum(1 for a in actions if a["action"] == k)
        return {"cell_off": n("cell_off"), "deprecate": n("deprecate"), "skipped": 0,
                "manifest_errors": [], "audit_errors": []}
    monkeypatch.setattr(cli.gate, "apply_actions", apply)

    def followups(runner=None):
        calls["followups"] += 1
        return state["followup_rc"]
    monkeypatch.setattr(cli, "_run_followups", followups)
    monkeypatch.setattr(cli, "_post_digest", lambda s, lines: calls["digest"].append((s, lines)))
    return cli, calls, state


def _summary(out):
    m = SUMMARY_RE.findall(out)
    assert m, out
    return [l for l in out.splitlines() if l.startswith("mc_validation:")][-1]


# ── --all ───────────────────────────────────────────────────────────────────
def test_selfproof_not_ok_aborts_rc3_without_gating(env, capsys):
    cli, calls, state = env
    state["selfproof_ok"] = False
    assert cli.main(["--all"]) == 3
    assert calls["apply"] == [] and calls["compute"] == [] and calls["persist"] == []
    assert calls["store"] == [] and calls["followups"] == 0
    out = capsys.readouterr().out
    assert "selfproof: ok=False" in out and "planted=0.500" in out
    assert "fixture: days=1500" in out
    _summary(out)
    assert calls["selfproof"] == [120]


def test_all_no_gate_persists_but_applies_dry(env, capsys):
    cli, calls, _ = env
    assert cli.main(["--all", "--no-gate"]) == 0
    assert calls["apply"] == [True]
    assert calls["followups"] == 0
    assert calls["persist"] and calls["persist"][0][1] is False
    assert len(calls["store"]) == 1
    line = _summary(capsys.readouterr().out)
    assert "gate=off" in line
    assert calls["digest"] and "gate=off" in calls["digest"][0][0]


def test_all_targets_and_bh_family(env, capsys, monkeypatch):
    cli, calls, _ = env
    seen = {}
    real = cli.verdict.finalize_fleet

    def spy(results, *, approved_ids, cfg):
        seen["approved"] = set(approved_ids)
        return real(results, approved_ids=approved_ids, cfg=cfg)
    monkeypatch.setattr(cli.verdict, "finalize_fleet", spy)
    assert cli.main(["--all", "--no-gate", "--skip-selfproof"]) == 0
    # deprecated excluded; pending + sleeve computed
    assert calls["compute"] == ["S_ZZA", "S_ZZB", "S_ZZC", "S_ZZSLV"]
    assert seen["approved"] == {"S_ZZA", "S_ZZB"}            # sleeve + pending outside BH
    assert calls["selfproof"] == []


def test_manifest_candidate_is_a_target(env):
    cli, calls, state = env
    state["rows"].append({"sid": "S_ZZCAND", "run_id": "rx", "status": None, "sleeve": False})
    state["manifest"]["S_ZZCAND"] = "candidate"
    assert cli.main(["--all", "--no-gate", "--skip-selfproof"]) == 0
    assert "S_ZZCAND" in calls["compute"]


def test_one_strategy_raising_is_unverifiable_others_processed(env, capsys):
    cli, calls, state = env
    state["raise_for"] = {"S_ZZB"}
    assert cli.main(["--all", "--no-gate", "--skip-selfproof"]) == 0
    assert calls["compute"] == ["S_ZZA", "S_ZZB", "S_ZZC", "S_ZZSLV"]
    out = capsys.readouterr().out
    line = _summary(out)
    assert "strategies=4" in line and "unverifiable=1" in line and "pass=3" in line
    assert "MemoryError: boom" in out
    assert calls["persist"][0][0] == ["S_ZZA", "S_ZZB", "S_ZZC", "S_ZZSLV"]


def test_all_gating_runs_followups_and_reports(env, capsys):
    cli, calls, _ = env
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 0
    assert calls["apply"] == [False] and calls["followups"] == 1
    line = _summary(capsys.readouterr().out)
    assert "gate=on" in line and "cells_off=1" in line


def test_followup_failure_rc4(env, capsys):
    cli, calls, state = env
    state["followup_rc"] = (0, 1)
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 4
    out = capsys.readouterr().out
    assert "FOLLOW-UP FAILED" in out
    assert any("strategy_weights rc=1" in l for l in calls["digest"][0][1])


def test_no_followups_when_nothing_applied(env):
    cli, calls, state = env
    state["apply_result"] = {"cell_off": 0, "deprecate": 0, "skipped": 1}
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 0
    assert calls["followups"] == 0


def test_gate_env_off_applies_nothing(env, monkeypatch, capsys):
    cli, calls, _ = env
    monkeypatch.setenv("OPENCLAW_MC_GATE", "0")
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 0
    assert calls["apply"] == [True] and calls["followups"] == 0
    assert "gate=off" in _summary(capsys.readouterr().out)


def test_dry_run_writes_nothing(env, capsys, tmp_path):
    cli, calls, _ = env
    assert cli.main(["--all", "--dry-run", "--skip-selfproof"]) == 0
    assert calls["persist"] == [] and calls["store"] == [] and calls["digest"] == []
    assert calls["apply"] == [True] and calls["followups"] == 0
    assert not list(tmp_path.glob("mc_fleet_*.jsonl"))
    _summary(capsys.readouterr().out)


def test_compute_window_refuses_rc5(env, monkeypatch):
    cli, calls, _ = env
    monkeypatch.setattr(cli, "_now_utc",
                        lambda: datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc))
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 5
    assert calls["compute"] == []
    assert cli.main(["--all", "--skip-selfproof", "--force-window", "--no-gate"]) == 0


def test_window_bounds():
    cli = _load_cli()
    mk = lambda d, h, m: datetime(2026, 12, d, h, m, tzinfo=timezone.utc)
    assert not cli.in_compute_window(mk(7, 19, 44))
    assert cli.in_compute_window(mk(7, 19, 45))
    assert cli.in_compute_window(mk(7, 21, 29))
    assert not cli.in_compute_window(mk(7, 21, 30))
    assert not cli.in_compute_window(mk(5, 20, 0))   # Saturday


def test_lock_held_all_rc6_strategy_rc0(env):
    cli, calls, state = env
    holder = cli.acquire_lock()
    try:
        assert holder is not None
        assert cli.main(["--all", "--skip-selfproof"]) == 6
        state["cfg"]["bh_critical_p"] = 0.01
        assert cli.main(["--strategy", "S_ZZA"]) == 0
        assert calls["compute"] == []
    finally:
        holder.close()


# ── --resume / checkpoint ───────────────────────────────────────────────────
def test_resume_reuses_matching_run_only(env, tmp_path):
    cli, calls, state = env
    ck = tmp_path / "mc_fleet_2026-12-06.jsonl"
    cfg = state["cfg"]
    cli.checkpoint_append(ck, cli.normalise(fake_result("S_ZZA", "ra")), cfg)      # current
    cli.checkpoint_append(ck, cli.normalise(fake_result("S_ZZB", "OLD")), cfg)     # stale run
    assert cli.main(["--all", "--no-gate", "--skip-selfproof", "--resume"]) == 0
    assert calls["compute"] == ["S_ZZB", "S_ZZC", "S_ZZSLV"]
    lines = [json.loads(l) for l in ck.read_text().splitlines()]
    assert [l["strategy_id"] for l in lines] == ["S_ZZA", "S_ZZB", "S_ZZB", "S_ZZC", "S_ZZSLV"]


def test_resume_ignores_entries_from_other_cfg(env, tmp_path):
    cli, calls, state = env
    ck = tmp_path / "mc_fleet_2026-12-06.jsonl"
    cli.checkpoint_append(ck, cli.normalise(fake_result("S_ZZA", "ra")),
                          dict(state["cfg"], n_null=50))
    assert cli.main(["--all", "--no-gate", "--skip-selfproof", "--resume"]) == 0
    assert "S_ZZA" in calls["compute"]


def test_error_results_not_checkpointed(env, tmp_path):
    cli, calls, state = env
    state["raise_for"] = {"S_ZZB"}
    assert cli.main(["--all", "--no-gate", "--skip-selfproof"]) == 0
    ck = next(tmp_path.glob("mc_fleet_*.jsonl"))
    assert "S_ZZB" not in [json.loads(l)["strategy_id"] for l in ck.read_text().splitlines()]


def test_limit_stops_before_finalisation(env):
    cli, calls, _ = env
    assert cli.main(["--all", "--no-gate", "--skip-selfproof", "--limit", "2"]) == 0
    assert calls["compute"] == ["S_ZZA", "S_ZZB"]
    assert calls["persist"] == [] and calls["store"] == [] and calls["apply"] == []


class _CaptureCursor:
    def __init__(self, sink):
        self.sink = sink
        self.n = 0

    def execute(self, sql, params=None):
        self.sink.append(tuple(getattr(p, "adapted", p) for p in params))

    def fetchone(self):
        self.n += 1
        return (self.n,)

    def close(self):
        pass


class _CaptureConn:
    def __init__(self):
        self.params = []

    def cursor(self, *a, **k):
        return _CaptureCursor(self.params)

    def commit(self):
        pass

    def rollback(self):
        pass


def test_checkpoint_round_trip_finalize_persist_identical(tmp_path):
    cli = _load_cli()
    cfg = dict(verdict.DEFAULTS)
    fresh = [cli.normalise(fake_result("S_ZZA", "ra", p=0.0004, nan_row="HIGH_VOL")),
             cli.normalise(fake_result("S_ZZB", "rb", p=0.03, pp=0.8))]
    ck = tmp_path / "mc_fleet_x.jsonl"
    for r in fresh:
        cli.checkpoint_append(ck, r, cfg)
    loaded = cli.checkpoint_load(ck, cfg)
    reloaded = [loaded["S_ZZA"], loaded["S_ZZB"]]
    assert reloaded == fresh
    # the NaN row is unjudgeable in both (normalised to None before entering the family)
    assert fresh[0]["rows"]["HIGH_VOL"]["p_luck"] is None
    out = []
    for results in (fresh, reloaded):
        cp = verdict.finalize_fleet(results, approved_ids={"S_ZZA", "S_ZZB"}, cfg=cfg)
        conn = _CaptureConn()
        verdict.persist(conn, results, dry_run=False)
        out.append((cp, conn.params))
    assert out[0] == out[1]
    assert reloaded[0]["rows"]["HIGH_VOL"]["verdict"] == "insufficient"


# ── --strategy ──────────────────────────────────────────────────────────────
def test_strategy_without_critical_p_exits_before_compute(env, capsys):
    cli, calls, _ = env
    assert cli.main(["--strategy", "S_ZZA"]) == 0
    assert calls["compute"] == [] and calls["persist"] == [] and calls["apply"] == []
    out = capsys.readouterr().out
    assert "mc_bh_critical_p" in out and "critical_p=none" in _summary(out)


def test_strategy_dry_run_without_critical_p_prints_pvalues(env, capsys):
    cli, calls, _ = env
    assert cli.main(["--strategy", "S_ZZA", "--dry-run", "--no-gate"]) == 0
    assert calls["compute"] == ["S_ZZA"] and calls["persist"] == [] and calls["apply"] == []
    out = capsys.readouterr().out
    assert "n/a (no critical p)" in out and "p_luck=0.0005" in out


def test_strategy_gates_only_itself(env, capsys):
    cli, calls, state = env
    state["cfg"]["bh_critical_p"] = 0.01
    assert cli.main(["--strategy", "S_ZZB"]) == 0
    assert calls["compute"] == ["S_ZZB"] and calls["selfproof"] == []
    assert calls["plan"] == [["S_ZZB"]] and calls["apply"] == [False]
    assert calls["persist"] == [(["S_ZZB"], False)] and calls["store"] == []
    assert calls["followups"] == 0
    line = _summary(capsys.readouterr().out)
    assert "pass=1" in line and "critical_p=0.01" in line and "gate=on" in line


def test_strategy_dry_run_with_critical_writes_nothing(env):
    cli, calls, state = env
    state["cfg"]["bh_critical_p"] = 0.01
    assert cli.main(["--strategy", "S_ZZA", "--strategy", "S_ZZB", "--dry-run", "--no-gate"]) == 0
    assert calls["compute"] == ["S_ZZA", "S_ZZB"]
    assert calls["persist"] == [] and calls["apply"] == [True] and calls["digest"] == []


# ── --resurrect ─────────────────────────────────────────────────────────────
def test_resurrect_requires_operator_actor(env, monkeypatch):
    cli, _, _ = env
    seen = []
    monkeypatch.setattr(cli.gate, "resurrect", lambda conn, sid, *, actor: seen.append((sid, actor)))
    assert cli.main(["--resurrect", "S_ZZA"]) == 2
    assert cli.main(["--resurrect", "S_ZZA", "--actor", "system:x"]) == 2
    assert seen == []
    assert cli.main(["--resurrect", "S_ZZA", "--actor", "operator:sid"]) == 0
    assert seen == [("S_ZZA", "operator:sid")]


# ── seams with real bodies (spawn/webhook stubbed) ──────────────────────────
def test_followups_argv_trigger_and_env():
    cli = _load_cli()
    seen = []

    class R:
        def __init__(self, rc):
            self.returncode = rc

    def runner(argv, cwd=None, env=None, timeout=None):
        seen.append((list(argv), dict(env), timeout))
        return R(0)
    assert cli._run_followups(runner=runner) == (0, 0)
    (a_argv, a_env, a_to), (w_argv, w_env, _) = seen
    assert "backtest.activation_assigner" in a_argv and "--all" in a_argv
    assert "--trigger=mc_verdict" in a_argv and "--trigger=daily_cycle" not in a_argv
    assert "execution.strategy_weights" in w_argv and "--rebuild" in w_argv
    assert "--trigger=mc_verdict" in w_argv
    assert w_env["OPENCLAW_AUTO_DEMOTE"] == "0" and a_to == 120


def test_followups_skip_weights_when_assigner_fails():
    cli = _load_cli()
    seen = []

    def runner(argv, cwd=None, env=None, timeout=None):
        seen.append(argv)
        return type("R", (), {"returncode": 3})()
    assert cli._run_followups(runner=runner) == (3, None)
    assert len(seen) == 1


def test_post_digest_uses_activation_webhook_helper(monkeypatch):
    cli = _load_cli()
    from backtest import activation_assigner as aa
    seen = []
    monkeypatch.setattr(aa, "_notify_botjohn_log",
                        lambda summary, nd, dry, **kw: seen.append((summary, nd, dry, kw)))
    cli._post_digest("[MC] x", ["l1"])
    assert seen == [("[MC] x", [], False, {"extra_lines": ["l1"]})]


# ── primary-run hook ────────────────────────────────────────────────────────
def _wrap_systemd(cmd, memory_max=None):
    return ["systemd-run", "--scope", "--collect", "--quiet", "-p",
            f"MemoryMax={memory_max}", "--", *cmd], memory_max


def test_hook_spawns_detached_capped(monkeypatch, tmp_path):
    monkeypatch.delenv("OPENCLAW_MC_ON_PRIMARY_RUN", raising=False)
    monkeypatch.setattr(hook, "LOG_DIR", tmp_path)
    seen = []
    ok = hook.spawn_on_primary_run("S_ZZA", "run1", popen=lambda argv, **kw: seen.append((argv, kw)),
                                   wrap=_wrap_systemd)
    assert ok is True and len(seen) == 1
    argv, kw = seen[0]
    assert argv[:6] == ["systemd-run", "--scope", "--collect", "--quiet", "-p", "MemoryMax=2G"]
    i = argv.index("--")
    assert argv[i + 1:i + 4] == ["nice", "-n", "19"]
    assert argv[-3:] == ["--strategy", "S_ZZA", "--from-hook"]
    assert argv[-4].endswith("run_mc_validation.py")
    assert kw["stdin"] is subprocess.DEVNULL and kw["stderr"] is subprocess.STDOUT
    assert kw["stdout"] not in (None, subprocess.PIPE)
    assert kw["start_new_session"] is True and kw["close_fds"] is True
    assert (tmp_path / "mc_hook_S_ZZA.log").exists()


def test_hook_kill_switch_and_non_primary(monkeypatch, tmp_path):
    monkeypatch.setattr(hook, "LOG_DIR", tmp_path)
    seen = []
    popen = lambda argv, **kw: seen.append(argv)
    monkeypatch.setenv("OPENCLAW_MC_ON_PRIMARY_RUN", "0")
    assert hook.spawn_on_primary_run("S_ZZA", "r", popen=popen, wrap=_wrap_systemd) is False
    monkeypatch.setenv("OPENCLAW_MC_ON_PRIMARY_RUN", "1")
    assert hook.spawn_on_primary_run("S_ZZA", "r", primary=False, popen=popen,
                                     wrap=_wrap_systemd) is False
    assert seen == []


def test_hook_never_raises(monkeypatch, tmp_path):
    monkeypatch.delenv("OPENCLAW_MC_ON_PRIMARY_RUN", raising=False)
    monkeypatch.setattr(hook, "LOG_DIR", tmp_path)

    def bad_popen(argv, **kw):
        raise OSError("no fork")
    assert hook.spawn_on_primary_run("S_ZZA", "r", popen=bad_popen, wrap=_wrap_systemd) is False

    def bad_wrap(cmd, memory_max=None):
        raise RuntimeError("probe")
    assert hook.spawn_on_primary_run("S_ZZA", "r", popen=bad_popen, wrap=bad_wrap) is False


def test_hook_uncapped_fallback_still_nice(monkeypatch, tmp_path):
    monkeypatch.delenv("OPENCLAW_MC_ON_PRIMARY_RUN", raising=False)
    monkeypatch.setattr(hook, "LOG_DIR", tmp_path)
    seen = []
    hook.spawn_on_primary_run("S_ZZA", "r", popen=lambda argv, **kw: seen.append(argv),
                              wrap=lambda cmd, memory_max=None: (list(cmd), None))
    assert seen[0][:3] == ["nice", "-n", "19"]


def test_digest_survives_discord_clip_with_large_fleet():
    cli = _load_cli()
    from backtest.activation_assigner import _notify_content
    results = []
    for i in range(150):
        r = fake_result(f"S_ZZ_LONG_STRATEGY_NAME_{i:03d}", f"r{i}")
        r["verdict"] = "fail"
        results.append(r)
    deps = [f"S_ZZ_LONG_STRATEGY_NAME_{i:03d}" for i in (3, 77, 141)]
    actions = [{"strategy_id": s, "regime": None, "action": "deprecate"} for s in deps]
    actions += [{"strategy_id": f"S_ZZ_LONG_STRATEGY_NAME_{i:03d}", "regime": "CRISIS",
                 "action": "cell_off"} for i in range(40)]
    extra = ["activation_assigner rc=0 strategy_weights rc=1",
             "FOLLOW-UP FAILED — eligibility/weights may be stale"]
    sp = ["selfproof: ok=True null=0.000 clustered_null=0.000 planted=0.942 seeds=120 elapsed_s=1500",
          "selfproof fixture: " + ", ".join(f"k{i}=v{i}" for i in range(20))]
    lines = cli._digest_lines(results, actions, sp, extra)
    content = _notify_content("[MC] " + "x" * 200, [], False, extra_lines=lines)
    assert len(content) <= 1900
    assert "FOLLOW-UP FAILED" in content and "strategy_weights rc=1" in content
    for s in deps:
        assert s in content
    assert "fail=150" in content and "cell_off=40" in content


# ── final fix wave ──────────────────────────────────────────────────────────
def _utc(h, m, d=7):
    return datetime(2026, 12, d, h, m, tzinfo=timezone.utc)


# F1 — degenerate fleet run
def test_degenerate_fleet_run_rc7_no_store_no_gate(env, capsys):
    cli, calls, state = env
    state["p"] = 0.6                            # zero BH rejections
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 7
    assert calls["store"] == [] and calls["apply"] == [] and calls["plan"] == []
    assert calls["followups"] == 0
    assert calls["persist"] == [(["S_ZZA", "S_ZZB", "S_ZZC", "S_ZZSLV"], False, True)]
    out = capsys.readouterr().out
    assert "DEGENERATE: no rejections in a family of 10" in out
    line = _summary(out)
    assert "unverifiable=4" in line and "fail=0" in line
    assert any("DEGENERATE: no rejections in a family of 10" in l for l in calls["digest"][0][1])


def test_degenerate_empty_family_rc7(env, capsys):
    cli, calls, state = env
    for r in state["rows"]:
        if r["status"] == "approved" and not r["sleeve"]:
            r["status"] = "pending_approval"
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 7
    assert calls["store"] == [] and calls["apply"] == []
    assert "family of 0" in capsys.readouterr().out


# F1 — mass-deprecation interlock
DEP2 = [{"strategy_id": s, "regime": None, "action": "deprecate", "verdict_id": None,
         "detail": {}} for s in ("S_ZZA", "S_ZZB")]


def test_mass_deprecate_interlock_rc8_applies_nothing(env, capsys):
    cli, calls, state = env
    state["actions"] = DEP2
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof",
                     "--gate-mode", "full"]) == 8
    assert set(calls["plan_mode"]) == {"full"}
    assert calls["apply"] == [] and calls["followups"] == 0
    assert len(calls["store"]) == 1                              # critical p still stored
    # follow-up ruling: CURRENT rows, enforced=false (not superseded)
    assert calls["persist"] == [(["S_ZZA", "S_ZZB", "S_ZZC", "S_ZZSLV"], False)]
    assert calls["enforced"] == [False]
    out = capsys.readouterr().out
    assert "MASS-DEPRECATION INTERLOCK: 2 planned deprecations > 0.50 of 2" in out
    assert "planned deprecations: S_ZZA, S_ZZB" in out
    dl = calls["digest"][0][1]
    assert any("planned deprecations: S_ZZA, S_ZZB" in l for l in dl)


def test_mass_deprecate_override_applies(env):
    cli, calls, state = env
    state["actions"] = DEP2
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof",
                     "--allow-mass-deprecate", "--gate-mode", "full"]) == 0
    assert calls["apply"] == [False] and calls["followups"] == 1
    assert calls["persist"] == [(["S_ZZA", "S_ZZB", "S_ZZC", "S_ZZSLV"], False)]


def test_mass_deprecate_at_share_applies(env):
    cli, calls, state = env
    state["actions"] = DEP2[:1]                                  # 1 of 2 = 0.50, not above
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof",
                     "--gate-mode", "full"]) == 0
    assert calls["apply"] == [False]


def test_mass_deprecate_share_from_cfg(env):
    cli, calls, state = env
    state["actions"] = DEP2[:1]
    state["cfg"]["max_deprecate_share"] = 0.25
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof",
                     "--gate-mode", "full"]) == 8
    assert calls["apply"] == []


# F1 — --strategy refuses an unusable stored critical p
@pytest.mark.parametrize("crit", [0.0, -0.01, float("nan")])
def test_strategy_unusable_critical_refuses(env, crit, capsys):
    cli, calls, state = env
    state["cfg"]["bh_critical_p"] = crit
    assert cli.main(["--strategy", "S_ZZA"]) == 0
    assert calls["compute"] == [] and calls["persist"] == [] and calls["apply"] == []
    assert "no usable stored mc_bh_critical_p" in capsys.readouterr().out


# F2 — compute window
def test_window_bounds_with_lead():
    cli = _load_cli()
    assert not cli.in_compute_window(_utc(19, 24), lead_minutes=20)
    assert cli.in_compute_window(_utc(19, 25), lead_minutes=20)
    assert cli.in_compute_window(_utc(21, 29), lead_minutes=20)
    assert not cli.in_compute_window(_utc(21, 30), lead_minutes=20)
    assert not cli.in_compute_window(_utc(19, 30, d=5), lead_minutes=20)   # Saturday


def test_window_stops_fleet_before_next_strategy_rc5(env, tmp_path, capsys):
    cli, calls, state = env
    # start, S_ZZA ok, S_ZZB at 19:26 (inside the 20-min lead)
    state["clock"] = [_utc(10, 0), _utc(10, 0), _utc(19, 10), _utc(19, 26)]
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 5
    assert calls["compute"] == ["S_ZZA"]
    assert calls["persist"] == [] and calls["store"] == [] and calls["apply"] == []
    ck = next(tmp_path.glob("mc_fleet_*.jsonl"))
    assert [json.loads(l)["strategy_id"] for l in ck.read_text().splitlines()] == ["S_ZZA"]
    assert "--resume" in capsys.readouterr().out


def test_window_before_gate_persists_but_no_gate_rc5(env, capsys):
    cli, calls, state = env
    state["clock"] = [_utc(10, 0)] * 6 + [_utc(19, 50)]          # 7th read = before gate
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 5
    assert calls["persist"] and len(calls["store"]) == 1
    assert calls["apply"] == [] and calls["followups"] == 0
    assert any("gate and follow-ups NOT run" in l for l in calls["digest"][0][1])


def test_window_before_followups_rc5(env):
    cli, calls, state = env
    state["clock"] = [_utc(10, 0)] * 7 + [_utc(19, 50)]          # 8th read = before follow-ups
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 5
    assert calls["apply"] == [False] and calls["followups"] == 0
    assert any("activation_assigner + strategy_weights NOT run" in l
               for l in calls["digest"][0][1])


def test_force_window_bypasses_all_checks(env):
    cli, calls, state = env
    state["clock"] = [_utc(20, 0)]
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof",
                     "--force-window"]) == 0
    assert calls["apply"] == [False] and calls["followups"] == 1


def test_strategy_inside_window_exits_0_without_compute(env, capsys):
    cli, calls, state = env
    state["cfg"]["bh_critical_p"] = 0.01
    state["clock"] = [_utc(19, 30)]
    assert cli.main(["--strategy", "S_ZZA"]) == 0
    assert calls["compute"] == [] and calls["registered"] == []
    out = capsys.readouterr().out
    assert len([l for l in out.splitlines() if l.strip()]) == 1 and "compute window" in out
    assert cli.main(["--strategy", "S_ZZA", "--force-window"]) == 0
    assert calls["compute"] == ["S_ZZA"]


# F7 — compute errors never overwrite current verdicts of the same run
def test_error_result_keeps_previous_verdict(env, capsys):
    cli, calls, state = env
    state["raise_for"] = {"S_ZZB"}
    state["current_runs"] = {"S_ZZB": {"rb"}}
    assert cli.main(["--all", "--no-gate", "--skip-selfproof"]) == 0
    assert "S_ZZB" in calls["current_runs"]
    assert calls["persist"][0][0] == ["S_ZZA", "S_ZZC", "S_ZZSLV"]
    out = capsys.readouterr().out
    assert "S_ZZB [approved] run=rb verdict=error (kept previous verdict)" in out
    assert "errors_kept=1" in _summary(out)


def test_error_result_persisted_when_current_rows_are_other_run(env):
    cli, calls, state = env
    state["raise_for"] = {"S_ZZB"}
    state["current_runs"] = {"S_ZZB": {"OLDRUN"}}
    assert cli.main(["--all", "--no-gate", "--skip-selfproof"]) == 0
    assert calls["persist"][0][0] == ["S_ZZA", "S_ZZB", "S_ZZC", "S_ZZSLV"]


def test_strategy_error_result_keeps_previous_verdict(env):
    cli, calls, state = env
    state["cfg"]["bh_critical_p"] = 0.01
    state["raise_for"] = {"S_ZZB"}
    state["current_runs"] = {"S_ZZB": {"rb"}}
    assert cli.main(["--strategy", "S_ZZB"]) == 0
    assert calls["persist"] == [([], False)]


# F8 — manifest-transition failures surfaced
def test_manifest_errors_printed_summarised_and_lead_digest(env, capsys):
    cli, calls, state = env
    state["apply_result"] = {"cell_off": 0, "deprecate": 1, "skipped": 0,
                             "manifest_errors": [{"strategy_id": "S_ZZA",
                                                  "error": "LifecycleError: not in manifest"}],
                             "audit_errors": []}
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof",
                     "--gate-mode", "full"]) == 0
    out = capsys.readouterr().out
    assert "MANIFEST ERROR S_ZZA: LifecycleError: not in manifest" in out
    assert "manifest_errors=1" in _summary(out)
    assert calls["digest"][0][1][0] == "MANIFEST ERROR S_ZZA: LifecycleError: not in manifest"


# F6 — stale results counted
def test_stale_counted_in_summary_and_digest(env, capsys):
    cli, calls, state = env
    state["stale"] = ["S_ZZA", "S_ZZB"]
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 0
    assert "stale=2" in _summary(capsys.readouterr().out)
    assert any(l.startswith("stale=2") for l in calls["digest"][0][1])


# F9 — --skip-selfproof implies no gate
def test_skip_selfproof_implies_no_gate(env, capsys):
    cli, calls, _ = env
    assert cli.main(["--all", "--skip-selfproof"]) == 0
    assert calls["apply"] == [True] and calls["followups"] == 0
    assert calls["persist"] and calls["persist"][0][1] is False and len(calls["store"]) == 1
    assert "gate=off" in _summary(capsys.readouterr().out)
    assert "gate=off (selfproof skipped)" in calls["digest"][0][1]


# F11 — unknown strategy id
def test_strategy_unknown_id_rc2(env, capsys):
    cli, calls, state = env
    state["cfg"]["bh_critical_p"] = 0.01
    assert cli.main(["--strategy", "S_ZZNOPE"]) == 2
    assert calls["registered"] == [["S_ZZNOPE"]]
    assert calls["compute"] == [] and calls["persist"] == [] and calls["apply"] == []
    assert "not in strategy_registry: S_ZZNOPE" in capsys.readouterr().out


def test_mass_deprecate_interlock_dry_run_reports_writes_nothing(env, capsys):
    cli, calls, state = env
    state["actions"] = DEP2
    assert cli.main(["--all", "--dry-run", "--skip-selfproof", "--gate-without-selfproof",
                     "--gate-mode", "full"]) == 8
    assert calls["persist"] == [] and calls["store"] == [] and calls["apply"] == []
    assert calls["digest"] == []
    assert "MASS-DEPRECATION INTERLOCK" in capsys.readouterr().out



# ── follow-up ruling: rows of a run that did not gate are NOT enforced ─────
def test_no_gate_rows_current_not_enforced(env):
    cli, calls, _ = env
    assert cli.main(["--all", "--no-gate", "--skip-selfproof", "--gate-without-selfproof"]) == 0
    assert calls["persist"] == [(["S_ZZA", "S_ZZB", "S_ZZC", "S_ZZSLV"], False)]
    assert calls["enforced"] == [False]


def test_gated_run_rows_enforced(env):
    cli, calls, _ = env
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 0
    assert calls["enforced"] == [True] and calls["apply"] == [False]


def test_skip_selfproof_and_gate_env_off_not_enforced(env, monkeypatch):
    cli, calls, _ = env
    assert cli.main(["--all", "--skip-selfproof"]) == 0
    monkeypatch.setenv("OPENCLAW_MC_GATE", "0")
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 0
    assert calls["enforced"] == [False, False]


def test_window_before_gate_rows_not_enforced(env):
    cli, calls, state = env
    state["clock"] = [_utc(10, 0)] * 6 + [_utc(19, 50)]
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 5
    assert calls["enforced"] == [False] and calls["apply"] == []


def test_degenerate_rows_superseded_not_enforced(env):
    cli, calls, state = env
    state["p"] = 0.6
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 7
    assert calls["persist"][0][-1] is True and calls["enforced"] == [False]


def test_strategy_enforced_only_when_gating(env):
    cli, calls, state = env
    state["cfg"]["bh_critical_p"] = 0.01
    assert cli.main(["--strategy", "S_ZZA"]) == 0
    assert cli.main(["--strategy", "S_ZZA", "--no-gate"]) == 0
    assert calls["enforced"] == [True, False]


def test_hook_unknown_strategy_exits_0(env, capsys):
    cli, calls, state = env
    state["cfg"]["bh_critical_p"] = 0.01
    assert cli.main(["--strategy", "S_ZZNOPE", "--from-hook"]) == 0
    assert calls["compute"] == [] and calls["persist"] == []
    assert "primary-run hook" in capsys.readouterr().out



# ── residual finding: enforcement is per strategy (stale ⇒ not enforced) ───
def test_stale_strategy_rows_not_enforced_others_enforced(env, capsys):
    cli, calls, state = env
    state["primary"] = {"S_ZZB": "rb_NEW"}      # S_ZZB's primary run changed mid-fleet
    state["stale"] = ["S_ZZB"]                  # what the real plan_actions reports
    state["actions"] = [{"strategy_id": "S_ZZA", "regime": "CRISIS", "action": "cell_off",
                         "verdict_id": None, "detail": {}}]
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 0
    assert calls["persist_by"] == [(["S_ZZA", "S_ZZC", "S_ZZSLV"], True), (["S_ZZB"], False)]
    assert "stale=1" in _summary(capsys.readouterr().out)
    assert calls["apply"] == [False]


def test_primary_lookup_error_is_stale(env):
    cli, calls, state = env
    state["primary_err"] = {"S_ZZC"}
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 0
    assert calls["persist_by"] == [(["S_ZZA", "S_ZZB", "S_ZZSLV"], True), (["S_ZZC"], False)]


def test_strategy_mode_stale_not_enforced(env):
    cli, calls, state = env
    state["cfg"]["bh_critical_p"] = 0.01
    state["primary"] = {"S_ZZA": "ra_NEW"}
    assert cli.main(["--strategy", "S_ZZA"]) == 0
    assert calls["persist_by"] == [([], True), (["S_ZZA"], False)]


def test_no_staleness_lookup_when_not_enforcing(env):
    cli, calls, _ = env
    assert cli.main(["--all", "--no-gate", "--skip-selfproof"]) == 0
    assert "primary" not in calls


# ── gate mode (operator ruling 2026-12-08: cells-only by default) ───────────
def test_gate_mode_default_cells_only_when_config_row_absent(env, capsys):
    cli, calls, state = env
    assert state["pipeline_config"] == {}
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 0
    assert calls["plan_mode"] and set(calls["plan_mode"]) == {"cells_only"}
    out = capsys.readouterr().out
    assert "gate_mode=cells_only" in _summary(out)
    assert "gate_mode=cells_only" in calls["digest"][0][0]
    assert any(l.startswith("gate_mode=cells_only (no deprecation") for l in calls["digest"][0][1])


def test_gate_mode_from_config_row_full(env, capsys):
    cli, calls, state = env
    state["pipeline_config"] = {"mc_gate_mode": "full"}
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 0
    assert set(calls["plan_mode"]) == {"full"}
    assert "gate_mode=full" in _summary(capsys.readouterr().out)
    assert any(l.startswith("gate_mode=full") for l in calls["digest"][0][1])


@pytest.mark.parametrize("row", ["", "deprecate", "FULLY", "1"])
def test_gate_mode_unknown_config_value_is_cells_only(env, row):
    cli, calls, state = env
    state["pipeline_config"] = {"mc_gate_mode": row}
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 0
    assert set(calls["plan_mode"]) == {"cells_only"}


def test_gate_mode_unreadable_config_is_cells_only(env, monkeypatch):
    cli, calls, state = env
    def boom(conn, sql, params):
        raise RuntimeError("pipeline_config unreadable")
    monkeypatch.setattr(cli.gate, "_fetchall", boom)
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof"]) == 0
    assert set(calls["plan_mode"]) == {"cells_only"}


def test_gate_mode_flag_overrides_config(env, capsys):
    cli, calls, state = env
    state["pipeline_config"] = {"mc_gate_mode": "cells_only"}
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof",
                     "--gate-mode", "full"]) == 0
    assert set(calls["plan_mode"]) == {"full"}
    state["pipeline_config"] = {"mc_gate_mode": "full"}
    calls["plan_mode"].clear()
    assert cli.main(["--all", "--skip-selfproof", "--gate-without-selfproof",
                     "--gate-mode", "cells_only"]) == 0
    assert set(calls["plan_mode"]) == {"cells_only"}


def test_gate_mode_flag_rejects_unknown_value(env):
    cli, _, _ = env
    with pytest.raises(SystemExit):
        cli.main(["--all", "--gate-mode", "deprecate"])


@pytest.mark.parametrize("argv,row,expected", [
    ([], None, "cells_only"), ([], "full", "full"),
    (["--gate-mode", "full"], None, "full"), (["--gate-mode", "cells_only"], "full", "cells_only")])
def test_strategy_path_honours_gate_mode(env, capsys, argv, row, expected):
    cli, calls, state = env
    state["cfg"]["bh_critical_p"] = 0.01
    if row is not None:
        state["pipeline_config"] = {"mc_gate_mode": row}
    assert cli.main(["--strategy", "S_ZZB", "--from-hook"] + argv) == 0
    assert calls["plan_mode"] == [expected]
    assert f"gate_mode={expected}" in _summary(capsys.readouterr().out)


def test_strategy_refusal_summary_states_gate_mode(env, capsys):
    cli, calls, state = env
    assert cli.main(["--strategy", "S_ZZA"]) == 0          # no stored critical p
    assert "gate_mode=cells_only" in _summary(capsys.readouterr().out)


def test_gate_mode_not_in_fingerprint():
    cli = _load_cli()
    assert cli.FP_KEYS == ("n_null", "n_bootstrap", "max_trades", "parity_tol", "block_floor")
    cfg = dict(verdict.DEFAULTS)
    fp = cli.cfg_fingerprint(cfg)
    for extra in ({"mc_gate_mode": "full"}, {"gate_mode": "full"},
                  {"mc_gate_mode": "cells_only", "gate_mode": "cells_only"}):
        assert cli.cfg_fingerprint(dict(cfg, **extra)) == fp


def test_resume_across_gate_modes_reuses_checkpoint(env, tmp_path):
    """A checkpoint written before the mode existed / under another mode stays
    resumable: the mode is not in the fingerprint or the match rule."""
    cli, calls, state = env
    ck = tmp_path / "mc_fleet_2026-12-08.jsonl"
    ck.write_text(json.dumps({"strategy_id": "S_ZZA", "run_id": "ra",
                              "fp": {k: state["cfg"].get(k) for k in cli.FP_KEYS},
                              "result": cli.normalise(fake_result("S_ZZA", "ra"))}) + "\n")
    for mode in ("full", "cells_only"):
        calls["compute"].clear()
        assert cli.main(["--all", "--no-gate", "--skip-selfproof", "--resume",
                         "--gate-mode", mode]) == 0
        assert "S_ZZA" not in calls["compute"]


# ── Stage 2: --exit-search / --exit-search-backlog ─────────────────────────
EXIT_RE = re.compile(
    r"^mc_exit_search: strategies=\d+ candidate=\d+ at_edge=\d+ applied=\d+ unjudged=\d+ "
    r"regressed=\d+ keep_baseline=\d+ "
    r"insufficient=\d+ unsupported=\d+ ineligible=\d+ errors=\d+ elapsed_s=\d+\.\d$", re.M)


def _exit_line(out):
    assert EXIT_RE.findall(out), out
    return [l for l in out.splitlines() if l.startswith("mc_exit_search:")][-1]


@pytest.fixture
def xenv(env, monkeypatch):
    cli, calls, state = env
    es = cli.exit_search
    calls.update({"x_elig": [], "x_search": [], "x_confirm": [], "x_record": []})
    state.update({"x_ineligible": {}, "x_decision": {}, "x_raise": set(),
                  "x_apply": {}, "x_searches": [], "x_record_fail": set(),
                  "x_confirm_decision": {}})
    state["cfg"]["bh_critical_p"] = 0.01
    state["clock"] = [datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)]   # off both windows

    def elig(conn, sid):
        calls["x_elig"].append(sid)
        why = state["x_ineligible"].get(sid)
        return (False, why) if why else (True, "ok")
    monkeypatch.setattr(es, "eligible", elig)

    def search(conn, sid, *, cfg):
        calls["x_search"].append(sid)
        if sid in state["x_raise"]:
            raise MemoryError("replay blew up")
        run = next((r["run_id"] for r in state["rows"] if r["sid"] == sid), None)
        return {"strategy_id": sid, "base_run_id": run, "regimes": ["LOW_VOL"],
                "decision": state["x_decision"].get(sid, "candidate"), "reasons": [],
                "candidate": {"stop_scale": 2.0, "target_scale": 1.5}, "n_trades": 400}
    monkeypatch.setattr(es, "search_strategy", search)

    def confirm(conn, result, *, dry_run, runner=None, window_hit=None):
        calls["x_confirm"].append((result["strategy_id"], dry_run))
        out = dict(result, applied=False, apply_reason="dry_run" if dry_run else "confirm_not_better")
        if not dry_run and window_hit is not None and window_hit(60):
            out.update(decision="confirm_rejected", apply_reason="window")
            return out
        forced = state["x_confirm_decision"].get(result["strategy_id"])
        if not dry_run and forced:
            out.update(decision=forced[0], apply_reason=forced[1])
            return out
        if not dry_run and state["x_apply"].get(result["strategy_id"]):
            out.update(applied=True, decision="applied", new_run_id="new-" + result["strategy_id"],
                       apply_reason="confirm_better")
        elif not dry_run:
            out["decision"] = "confirm_rejected"
        return out
    monkeypatch.setattr(es, "confirm_and_apply", confirm)

    def record(conn, result):
        if result["strategy_id"] in state["x_record_fail"] and result.get("decision") != "error":
            raise RuntimeError("insert failed")
        calls["x_record"].append((result["strategy_id"], result.get("decision")))
        calls.setdefault("x_record_rows", []).append(dict(result))
        return len(calls["x_record"])
    monkeypatch.setattr(es, "record", record)
    monkeypatch.setattr(cli, "_exit_search_rows", lambda conn: list(state["x_searches"]))
    return cli, calls, state


def test_exit_dry_run_writes_nothing(xenv, capsys):
    cli, calls, state = xenv
    assert cli.main(["--exit-search", "S_ZZA", "--dry-run"]) == 0
    assert calls["x_confirm"] == [("S_ZZA", True)]
    assert calls["x_record"] == [] and calls["persist"] == [] and calls["digest"] == []
    line = _exit_line(capsys.readouterr().out)
    assert "strategies=1 candidate=1 at_edge=0 applied=0" in line


def test_exit_no_apply_records_without_confirm(xenv, capsys):
    cli, calls, state = xenv
    assert cli.main(["--exit-search", "S_ZZA", "--no-apply"]) == 0
    assert calls["x_confirm"] == []
    assert calls["x_record"] == [("S_ZZA", "candidate")]
    assert "candidate=1" in _exit_line(capsys.readouterr().out)


def test_exit_ineligible_skipped_with_reason(xenv, capsys):
    cli, calls, state = xenv
    state["x_ineligible"] = {"S_ZZA": "mc verdict=fail"}
    assert cli.main(["--exit-search", "S_ZZA", "--exit-search", "S_ZZB"]) == 0
    assert calls["x_search"] == ["S_ZZB"]
    assert [r[0] for r in calls["x_record"]] == ["S_ZZB"]
    out = capsys.readouterr().out
    assert "S_ZZA: ineligible (mc verdict=fail)" in out
    assert "ineligible=1" in _exit_line(out)


def test_exit_error_recorded_and_batch_continues(xenv, capsys):
    cli, calls, state = xenv
    state["x_raise"] = {"S_ZZA"}
    state["x_decision"] = {"S_ZZB": "keep_baseline"}
    assert cli.main(["--exit-search", "S_ZZA", "--exit-search", "S_ZZB"]) == 0
    assert calls["x_search"] == ["S_ZZA", "S_ZZB"]
    assert calls["x_record"] == [("S_ZZA", "error"), ("S_ZZB", "keep_baseline")]
    line = _exit_line(capsys.readouterr().out)
    assert "errors=1" in line and "keep_baseline=1" in line and "strategies=2" in line


def test_exit_applied_runs_single_verdict_then_digest(xenv, capsys):
    cli, calls, state = xenv
    state["cfg"]["bh_critical_p"] = 0.01
    state["x_apply"] = {"S_ZZA": True}
    assert cli.main(["--exit-search", "S_ZZA"]) == 0
    assert calls["x_confirm"] == [("S_ZZA", False)]
    assert calls["compute"] == ["S_ZZA"]            # verdict for the new primary run
    assert calls["plan"] == [["S_ZZA"]]
    assert calls["x_record"] == [("S_ZZA", "applied")]
    line = _exit_line(capsys.readouterr().out)
    assert "applied=1" in line and "candidate=1" in line
    assert calls["digest"] and calls["digest"][-1][0].startswith("[MC exit] ")


def test_exit_rejected_no_verdict(xenv, capsys):
    cli, calls, state = xenv
    state["cfg"]["bh_critical_p"] = 0.01
    assert cli.main(["--exit-search", "S_ZZA"]) == 0
    assert calls["compute"] == [] and calls["x_record"] == [("S_ZZA", "confirm_rejected")]


def test_exit_lock_held_rc6(xenv):
    cli, calls, state = xenv
    held = cli.acquire_lock()
    try:
        assert cli.main(["--exit-search", "S_ZZA"]) == 6
        assert calls["x_search"] == []
    finally:
        held.close()


def test_exit_inside_window_rc5(xenv):
    cli, calls, state = xenv
    state["clock"] = [datetime(2026, 12, 7, 19, 30, tzinfo=timezone.utc)]
    assert cli.main(["--exit-search", "S_ZZA"]) == 5
    assert calls["x_search"] == []


def test_exit_window_before_confirm_rc5_recorded_superseded(xenv, capsys):
    cli, calls, state = xenv
    state["clock"] = [datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc),
                      datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc),
                      datetime(2026, 12, 7, 19, 22, tzinfo=timezone.utc)]
    assert cli.main(["--exit-search", "S_ZZA", "--exit-search", "S_ZZB"]) == 5
    assert calls["x_search"] == ["S_ZZA"] and calls["x_confirm"] == [("S_ZZA", False)]
    assert calls["x_record"] == [("S_ZZA", "confirm_rejected")]
    row = calls["x_record_rows"][0]
    assert row["apply_reason"] == "window" and row["superseded"] is True
    _exit_line(capsys.readouterr().out)


def test_exit_window_row_does_not_block_backlog():
    cli = _load_cli()
    prim = [{"sid": "S_ZZA", "run_id": "ra", "status": "approved", "sleeve": False}]
    # a superseded (window) row is not read by _SQL_EXIT_SEARCHES ⇒ no search row
    assert "NOT superseded" in cli._SQL_EXIT_SEARCHES
    assert cli.exit_backlog(prim, []) == ["S_ZZA"]


def test_exit_no_critical_p_refuses_before_confirm(xenv, capsys):
    cli, calls, state = xenv
    state["cfg"]["bh_critical_p"] = None
    assert cli.main(["--exit-search", "S_ZZA", "--exit-search", "S_ZZB"]) == 0
    assert calls["x_confirm"] == []
    assert calls["x_record"] == [("S_ZZA", "confirm_rejected"), ("S_ZZB", "confirm_rejected")]
    row = calls["x_record_rows"][0]
    assert row["apply_reason"] == "no_critical_p" and row["superseded"] is True


def test_exit_candidate_at_edge_recorded_not_confirmed(xenv, capsys):
    cli, calls, state = xenv
    state["x_decision"] = {"S_ZZA": "candidate_at_edge"}
    assert cli.main(["--exit-search", "S_ZZA"]) == 0
    assert calls["x_confirm"] == []
    assert calls["x_record"] == [("S_ZZA", "candidate_at_edge")]
    line = _exit_line(capsys.readouterr().out)
    assert "candidate=0 at_edge=1" in line


def test_exit_applied_unjudged_when_verdict_raises(xenv, capsys, monkeypatch):
    cli, calls, state = xenv
    state["x_apply"] = {"S_ZZA": True}

    def boom(*a, **k):
        raise RuntimeError("persist exploded")
    monkeypatch.setattr(cli, "single_verdicts", boom)
    assert cli.main(["--exit-search", "S_ZZA"]) == 0
    assert calls["x_record"] == [("S_ZZA", "applied_unjudged")]
    row = calls["x_record_rows"][0]
    assert row["applied"] is True and any("persist exploded" in r for r in row["reasons"])
    line = _exit_line(capsys.readouterr().out)
    assert "applied=0 unjudged=1" in line
    assert any("S_ZZA" in l and "UNJUDGED" in l for l in calls["digest"][-1][1])


def test_exit_applied_unjudged_on_compute_error(xenv, capsys):
    cli, calls, state = xenv
    state["x_apply"] = {"S_ZZA": True}
    state["raise_for"] = {"S_ZZA"}                 # compute_one turns it into an error result
    assert cli.main(["--exit-search", "S_ZZA"]) == 0
    assert calls["x_record"] == [("S_ZZA", "applied_unjudged")]


def test_exit_error_row_keeps_run_ids(xenv, capsys):
    cli, calls, state = xenv
    state["x_apply"] = {"S_ZZA": True}
    state["x_record_fail"] = {"S_ZZA"}
    assert cli.main(["--exit-search", "S_ZZA"]) == 0
    assert calls["x_record"] == [("S_ZZA", "error")]
    row = calls["x_record_rows"][0]
    assert row["base_run_id"] == "ra" and row["new_run_id"] == "new-S_ZZA"
    assert row["applied"] is True


def test_exit_force_window_confirms(xenv):
    cli, calls, state = xenv
    state["clock"] = [datetime(2026, 12, 7, 19, 50, tzinfo=timezone.utc)]
    assert cli.main(["--exit-search", "S_ZZA", "--force-window"]) == 0
    assert calls["x_confirm"] == [("S_ZZA", False)]


def test_exit_backlog_filter_pure():
    cli = _load_cli()
    prim = [{"sid": "S_ZZA", "run_id": "ra", "status": "approved", "sleeve": False},
            {"sid": "S_ZZB", "run_id": "rb", "status": "approved", "sleeve": False},
            {"sid": "S_ZZC", "run_id": "rc", "status": "approved", "sleeve": False},
            {"sid": "S_ZZD", "run_id": "rd", "status": "approved", "sleeve": False},
            {"sid": "S_ZZP", "run_id": "rp", "status": "pending_approval", "sleeve": False},
            {"sid": "S_ZZS", "run_id": "rs", "status": "approved", "sleeve": True}]
    searches = [("S_ZZA", "ra", None),          # searched on the current run
                ("S_ZZB", "old", "rb"),         # applied: created the current run
                ("S_ZZC", "old", None)]         # searched an older run only
    assert cli.exit_backlog(prim, searches) == ["S_ZZC", "S_ZZD"]


def test_exit_backlog_sql_reads_live_exit_rows_only():
    cli = _load_cli()
    sql = " ".join(cli._SQL_EXIT_SEARCHES.split())
    assert "stage = 'exit'" in sql and "NOT superseded" in sql
    assert sql.upper().startswith("SELECT")


def test_exit_backlog_mode_and_limit(xenv, capsys):
    cli, calls, state = xenv
    state["x_searches"] = [("S_ZZA", "ra", None)]
    assert cli.main(["--exit-search-backlog", "--limit", "1"]) == 0
    assert calls["x_search"] == ["S_ZZB"]          # S_ZZA done, sleeve/pending/deprecated out
    _exit_line(capsys.readouterr().out)


def test_exit_modes_are_exclusive():
    cli = _load_cli()
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["--all", "--exit-search", "S_ZZA"])
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["--exit-search-backlog", "--strategy", "S_ZZA"])


# ── final fix wave: F3 regressed, F4 windows, F9 retry semantics ───────────
def test_exit_regressed_verdict_stays_applied(xenv, capsys, monkeypatch):
    cli, calls, state = xenv
    state["x_apply"] = {"S_ZZA": True}
    monkeypatch.setattr(cli, "single_verdicts", lambda conn, sids, **k: {
        "results": [{"strategy_id": sids[0], "verdict": "fail"}], "critical": 0.01})
    assert cli.main(["--exit-search", "S_ZZA"]) == 0
    assert calls["x_record"] == [("S_ZZA", "applied_verdict_regressed")]
    row = calls["x_record_rows"][0]
    assert row["applied"] is True and row["new_run_verdict"] == "fail"
    line = _exit_line(capsys.readouterr().out)
    assert "applied=0 unjudged=0 regressed=1" in line
    head = calls["digest"][-1][1]
    assert any("REGRESSED" in l and "S_ZZA" in l for l in head)


def test_exit_pass_verdict_is_applied(xenv, capsys, monkeypatch):
    cli, calls, state = xenv
    state["x_apply"] = {"S_ZZA": True}
    monkeypatch.setattr(cli, "single_verdicts", lambda conn, sids, **k: {
        "results": [{"strategy_id": sids[0], "verdict": "pass"}], "critical": 0.01})
    assert cli.main(["--exit-search", "S_ZZA"]) == 0
    assert calls["x_record"] == [("S_ZZA", "applied")]
    assert "applied=1 unjudged=0 regressed=0" in _exit_line(capsys.readouterr().out)


@pytest.mark.parametrize("hh,mm,lead,hit", [
    (10, 14, 30, False), (10, 15, 30, True), (11, 44, 0, True), (11, 45, 0, False),
    (9, 44, 60, False), (9, 45, 60, True), (19, 15, 30, True), (19, 14, 30, False)])
def test_exit_search_window_weekday(hh, mm, lead, hit):
    cli = _load_cli()
    now = datetime(2026, 12, 7, hh, mm, tzinfo=timezone.utc)          # Monday
    assert cli.in_exit_search_window(now, lead) is hit


def test_exit_search_window_weekend_and_stage1_unchanged():
    cli = _load_cli()
    sat = datetime(2026, 12, 5, 11, 0, tzinfo=timezone.utc)
    assert cli.in_exit_search_window(sat, 30) is False
    mon = datetime(2026, 12, 7, 11, 0, tzinfo=timezone.utc)
    assert cli.in_compute_window(mon, 30) is False                    # Stage 1 ignores 10:45–11:45Z


def test_exit_options_window_rc5(xenv):
    cli, calls, state = xenv
    state["clock"] = [datetime(2026, 12, 7, 10, 20, tzinfo=timezone.utc)]
    assert cli.main(["--exit-search", "S_ZZA"]) == 5
    assert calls["x_search"] == []


def test_exit_confirm_lead_in_rc5_log(xenv, capsys):
    cli, calls, state = xenv
    state["clock"] = [datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc),
                      datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc),
                      datetime(2026, 12, 7, 9, 50, tzinfo=timezone.utc)]
    assert cli.main(["--exit-search", "S_ZZA"]) == 5
    out = capsys.readouterr().out
    assert "60-min lead) reached at the confirming backtest of S_ZZA" in out


@pytest.mark.parametrize("decision,reason", [("error", "confirm_error: boom"),
                                             ("confirm_rejected", "coupling_gate_off")])
def test_exit_retryable_rows_recorded_superseded(xenv, decision, reason):
    cli, calls, state = xenv
    state["x_confirm_decision"] = {"S_ZZA": (decision, reason)}
    assert cli.main(["--exit-search", "S_ZZA"]) == 0
    row = calls["x_record_rows"][0]
    assert row["decision"] == decision and row["superseded"] is True


def test_exit_confirm_rejected_row_stays_live(xenv):
    cli, calls, state = xenv
    assert cli.main(["--exit-search", "S_ZZA"]) == 0
    row = calls["x_record_rows"][0]
    assert row["decision"] == "confirm_rejected" and not row.get("superseded")


def test_exit_non_applied_error_row_superseded(xenv):
    cli, calls, state = xenv
    state["x_raise"] = {"S_ZZA"}
    assert cli.main(["--exit-search", "S_ZZA"]) == 0
    row = calls["x_record_rows"][0]
    assert row["decision"] == "error" and row["superseded"] is True


def test_exit_applied_error_row_stays_live(xenv):
    cli, calls, state = xenv
    state["x_apply"] = {"S_ZZA": True}
    state["x_record_fail"] = {"S_ZZA"}
    assert cli.main(["--exit-search", "S_ZZA"]) == 0
    row = calls["x_record_rows"][0]
    assert row["decision"] == "error" and row["applied"] is True and not row.get("superseded")


def test_explicit_exit_search_re_searches_despite_live_row(xenv, capsys):
    """A --no-apply candidate row is live for the run (the backlog skips it);
    an explicit --exit-search SID still searches and may apply."""
    cli, calls, state = xenv
    state["x_searches"] = [("S_ZZA", "ra", None)]
    assert cli.exit_backlog(state["rows"], state["x_searches"]) == ["S_ZZB"]
    state["x_apply"] = {"S_ZZA": True}
    assert cli.main(["--exit-search", "S_ZZA"]) == 0
    assert calls["x_search"] == ["S_ZZA"] and calls["x_confirm"] == [("S_ZZA", False)]
    assert calls["x_record"][0][1] in ("applied", "applied_verdict_regressed",
                                       "applied_unjudged")
    assert calls["x_record_rows"][0]["applied"] is True


# ── Stage 3: --param-search / --param-search-backlog ───────────────────────
PARAM_RE = re.compile(
    r"^mc_param_search: strategies=\d+ candidate=\d+ applied=\d+ unjudged=\d+ regressed=\d+ "
    r"keep_defaults=\d+ insufficient=\d+ interrupted=\d+ ineligible=\d+ errors=\d+ "
    r"elapsed_s=\d+\.\d+$", re.M)


def _param_line(out):
    assert PARAM_RE.findall(out), out
    return [l for l in out.splitlines() if l.startswith("mc_param_search:")][-1]


@pytest.fixture
def penv(env, monkeypatch):
    cli, calls, state = env
    ps = cli.param_search
    calls.update({"p_elig": [], "p_plan": [], "p_search": [], "p_confirm": [], "p_record": []})
    state.update({"p_ineligible": {}, "p_decision": {}, "p_raise": set(), "p_apply": {},
                  "p_searches": [], "p_interrupt": set(), "p_confirm_window": False,
                  "p_status": {}})
    state["cfg"]["bh_critical_p"] = 0.01
    state["clock"] = [datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)]   # off both windows
    for k in ("OPENCLAW_MC_PARAM_VARIANTS", "OPENCLAW_MC_PARAM_BUDGET_MINS"):
        monkeypatch.delenv(k, raising=False)

    def elig(conn, sid):
        calls["p_elig"].append(sid)
        why = state["p_ineligible"].get(sid)
        return (False, why) if why else (True, "ok")
    monkeypatch.setattr(ps, "eligible", elig)

    def plan(conn, sid, *, n_variants, budget_mins):
        calls["p_plan"].append((sid, n_variants, budget_mins))
        return {"strategy_id": sid, "base_run_id": "r-" + sid, "space": {"lb": [5, 60]},
                "defaults": {"lb": 20}, "variants": [{"lb": 20 + i} for i in range(6)],
                "universe_cap": None, "end_date": "2026-12-04", "start_date": "2016-04-11",
                "est_minutes_per_run": state.get("p_est", 1.0), "fingerprint": "fp",
                "n_planned": 6, "decision": None, "reasons": []}
    monkeypatch.setattr(ps, "plan", plan)

    def search(conn, sid, *, cfg, runner=None, window_hit=None):
        calls["p_search"].append((sid, dict(cfg)))
        if sid in state["p_raise"]:
            raise MemoryError("variant blew up")
        run = next((r["run_id"] for r in state["rows"] if r["sid"] == sid), None)
        base = {"strategy_id": sid, "base_run_id": run, "reasons": [], "n_variants": 6,
                "n_usable": 6, "defaults": {"lb": 20}, "defaults_sharpe": 0.5,
                "candidate_sharpe": 0.9, "candidate": {"lb": 40}}
        if sid in state["p_interrupt"] and window_hit is not None and window_hit(50):
            return dict(base, decision="interrupted", candidate=None,   # CLI must supersede
                        reasons=["interrupted:window after 2 variant(s)"])
        extra = state.get("p_extra", {}).get(sid, {})
        return dict(base, decision=state["p_decision"].get(sid, "candidate"), **extra)
    monkeypatch.setattr(ps, "search_strategy", search)

    def confirm(conn, result, *, dry_run, allow_live, backtest=None, window_hit=None,
                actor=None):
        sid = result["strategy_id"]
        calls["p_confirm"].append((sid, dry_run, allow_live))
        calls.setdefault("p_confirm_actor", []).append(actor)
        out = dict(result, applied=False, new_run_id=None)
        if state["p_status"].get(sid) == "approved" and not allow_live:
            out["apply_reason"] = "live_requires_explicit"
            return out
        if state["p_confirm_window"] and window_hit is not None and window_hit(50):
            out.update(decision="interrupted", apply_reason="window", superseded=True)
            return out
        if state["p_apply"].get(sid):
            out.update(applied=True, decision="applied", new_run_id="new-" + sid,
                       apply_reason="confirm_better", confirm_sharpe=0.95,
                       confirm_n_trades=300, params_before=None)
        else:
            out.update(decision="confirm_rejected", apply_reason="confirm_not_better")
        return out
    monkeypatch.setattr(ps, "confirm_and_apply", confirm)

    def record(conn, result):
        if result["strategy_id"] in state.get("p_record_fail", ()) and result.get("decision") != "error":
            raise RuntimeError("insert failed")
        calls["p_record"].append((result["strategy_id"], result.get("decision")))
        calls.setdefault("p_record_rows", []).append(dict(result))
        return len(calls["p_record"])
    monkeypatch.setattr(ps, "record", record)
    monkeypatch.setattr(cli, "_param_search_rows", lambda conn: list(state["p_searches"]))
    monkeypatch.setattr(cli, "_tuned_set_at", lambda conn: dict(state.get("p_tuned_at", {})))
    monkeypatch.setattr(cli, "_sleep", lambda s: None)
    monkeypatch.delenv("OPENCLAW_MC_PARAM_COOLDOWN_DAYS", raising=False)
    return cli, calls, state


def test_param_modes_are_exclusive():
    cli = _load_cli()
    for argv in (["--param-search", "S_ZZA", "--exit-search", "S_ZZB"],
                 ["--param-search-backlog", "--all"],
                 ["--param-search-backlog", "--param-search", "S_ZZA"],
                 ["--param-search", "S_ZZA", "--strategy", "S_ZZB"]):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(argv)
    a = cli.build_parser().parse_args(["--param-search", "S_ZZA", "--param-search", "S_ZZB"])
    assert a.param_search == ["S_ZZA", "S_ZZB"]


def test_param_backlog_filter_pure():
    cli = _load_cli()
    prim = [{"sid": "S_ZZA", "run_id": "ra", "status": "approved", "sleeve": False},
            {"sid": "S_ZZB", "run_id": "rb", "status": "approved", "sleeve": False},
            {"sid": "S_ZZC", "run_id": "rc", "status": "pending_approval", "sleeve": False},
            {"sid": "S_ZZD", "run_id": "rd", "status": "deprecated", "sleeve": False},
            {"sid": "S_ZZP", "run_id": "rp", "status": "pending_approval", "sleeve": False},
            {"sid": "S_ZZS", "run_id": "rs", "status": "approved", "sleeve": True}]
    searches = [("S_ZZA", "ra", None),          # searched on the current run
                ("S_ZZB", "old", "rb"),         # applied: created the current run
                ("S_ZZC", "old", None)]         # searched an older run only
    assert cli.param_backlog(prim, searches) == ["S_ZZC", "S_ZZP"]


def test_param_backlog_sql_reads_live_param_rows_only():
    cli = _load_cli()
    sql = " ".join(cli._SQL_PARAM_SEARCHES.split())
    assert "stage = 'param'" in sql and "NOT superseded" in sql
    assert sql.upper().startswith("SELECT")


def test_param_backlog_mode_selection(penv, capsys):
    cli, calls, state = penv
    state["p_searches"] = [("S_ZZA", "ra", None)]
    assert cli.main(["--param-search-backlog", "--no-apply"]) == 0
    # S_ZZA done; sleeve / deprecated out; pending_approval S_ZZC in
    assert [s for s, _ in calls["p_search"]] == ["S_ZZB", "S_ZZC"]
    assert calls["p_elig"] == ["S_ZZB", "S_ZZC"]
    assert calls["p_confirm"] == []
    assert calls["p_record"] == [("S_ZZB", "candidate"), ("S_ZZC", "candidate")]
    assert "candidate=2" in _param_line(capsys.readouterr().out)


def test_param_backlog_approved_allow_live_false(penv, capsys):
    cli, calls, state = penv
    state["p_status"] = {"S_ZZA": "approved", "S_ZZB": "approved"}
    state["p_apply"] = {"S_ZZC": True}
    assert cli.main(["--param-search-backlog"]) == 0
    assert calls["p_confirm"] == [("S_ZZA", False, False), ("S_ZZB", False, False),
                                  ("S_ZZC", False, False)]
    assert calls["p_record"][:2] == [("S_ZZA", "candidate"), ("S_ZZB", "candidate")]
    rows = calls["p_record_rows"]
    assert rows[0]["apply_reason"] == "live_requires_explicit" and not rows[0].get("superseded")
    line = _param_line(capsys.readouterr().out)
    assert "candidate=3 applied=1" in line


def test_param_explicit_allow_live_true_and_applied_digest(penv, capsys):
    cli, calls, state = penv
    state["p_status"] = {"S_ZZA": "approved"}
    state["p_apply"] = {"S_ZZA": True}
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA"]) == 0
    assert calls["p_confirm"] == [("S_ZZA", False, True)]
    assert calls["compute"] == ["S_ZZA"]               # verdict for the new primary run
    assert calls["p_record"] == [("S_ZZA", "applied")]
    line = _param_line(capsys.readouterr().out)
    assert "candidate=1 applied=1 unjudged=0" in line
    summary, lines = calls["digest"][-1]
    assert summary.startswith("[MC param] mc_param_search:")
    app = [l for l in lines if l.startswith("S_ZZA:")][0]
    assert '{"lb": 20} -> {"lb": 40}' in app and "defaults 0.500->winner 0.900" in app
    assert "confirm=reproduction confirm_n=300" in app
    assert (Path(cli.LOG_DIR) / ".mc_validation.lock").exists()   # main lock was taken


def test_param_main_lock_released_after_verdict(penv, monkeypatch):
    cli, calls, state = penv
    state["p_apply"] = {"S_ZZA": True, "S_ZZB": True}
    monkeypatch.setattr(cli, "MAIN_LOCK_WAIT_S", 0.0)
    handles, real = [], cli.acquire_lock

    def tracking(path=None):
        fh = real(path)
        handles.append((Path(path or cli.LOCK_PATH).name, fh))
        return fh
    monkeypatch.setattr(cli, "acquire_lock", tracking)
    main_free_during_search = []
    orig_search = cli.param_search.search_strategy

    def search(conn, sid, **kw):
        fh = real(cli.LOCK_PATH)                        # main lock never held while searching
        main_free_during_search.append(fh is not None)
        if fh:
            fh.close()
        return orig_search(conn, sid, **kw)
    monkeypatch.setattr(cli.param_search, "search_strategy", search)
    held = []
    orig_judge = cli._judge_new_run

    def judge(conn, res, **kw):
        held.append(real(cli.LOCK_PATH) is None)        # main lock held during the verdict
        return orig_judge(conn, res, **kw)
    monkeypatch.setattr(cli, "_judge_new_run", judge)
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA", "--param-search", "S_ZZB"]) == 0
    assert main_free_during_search == [True, True] and held == [True, True]
    mains = [fh for name, fh in handles if name == ".mc_validation.lock"]
    assert len(mains) == 2 and all(fh.closed for fh in mains)


def test_param_main_lock_timeout_applied_unjudged(penv, capsys, monkeypatch):
    cli, calls, state = penv
    state["p_apply"] = {"S_ZZA": True}
    monkeypatch.setattr(cli, "MAIN_LOCK_WAIT_S", 0.0)
    held = cli.acquire_lock()                           # a fleet run holds the main lock
    try:
        assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA"]) == 0
    finally:
        held.close()
    assert calls["compute"] == []
    assert calls["p_record"] == [("S_ZZA", "applied_unjudged")]
    row = calls["p_record_rows"][0]
    assert row["applied"] is True and "busy" in row["new_run_verdict"]
    line = _param_line(capsys.readouterr().out)
    assert "applied=0 unjudged=1" in line
    assert any("UNJUDGED" in l and "S_ZZA" in l for l in calls["digest"][-1][1])


def test_param_main_lock_bounded_wait_polls(penv, monkeypatch):
    cli, calls, state = penv
    tries = {"n": 0}
    real = cli.acquire_lock

    def flaky(path=None):
        tries["n"] += 1
        return None if tries["n"] < 3 else real(path)
    monkeypatch.setattr(cli, "acquire_lock", flaky)
    fh = cli._acquire_main_lock_bounded(wait_s=60, poll_s=0)
    assert fh is not None and tries["n"] == 3
    fh.close()


def test_param_interrupted_during_search_rc5_superseded(penv, capsys):
    cli, calls, state = penv
    state["p_interrupt"] = {"S_ZZA"}
    state["clock"] = [datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc),
                      datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc),
                      datetime(2026, 12, 7, 19, 0, tzinfo=timezone.utc)]
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA", "--param-search", "S_ZZB"]) == 5
    assert [s for s, _ in calls["p_search"]] == ["S_ZZA"]
    assert calls["p_record"] == [("S_ZZA", "interrupted")]
    assert calls["p_record_rows"][0]["superseded"] is True
    assert "interrupted=1" in _param_line(capsys.readouterr().out)


def test_param_interrupted_before_confirm_rc5(penv, capsys):
    cli, calls, state = penv
    state["p_confirm_window"] = True
    state["clock"] = [datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc),
                      datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc),
                      datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)]   # options window lead
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA", "--param-search", "S_ZZB"]) == 5
    assert calls["p_record"] == [("S_ZZA", "interrupted")]
    row = calls["p_record_rows"][0]
    assert row["superseded"] is True and row["apply_reason"] == "window"
    out = capsys.readouterr().out
    assert "50-min lead" in out and "interrupted=1" in _param_line(out)


def test_param_inside_window_rc5_nothing_run(penv):
    cli, calls, state = penv
    state["clock"] = [datetime(2026, 12, 7, 19, 0, tzinfo=timezone.utc)]   # 45 min before 19:45Z
    assert cli.main(["--param-search-backlog"]) == 5
    assert calls["p_search"] == [] and calls["p_record"] == []


def test_param_force_window_runs(penv):
    cli, calls, state = penv
    state["clock"] = [datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc)]
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA", "--force-window", "--no-apply"]) == 0
    assert [s for s, _ in calls["p_search"]] == ["S_ZZA"]


def test_param_lock_held_rc6(penv):
    cli, calls, state = penv
    held = cli.acquire_lock(Path(cli.LOG_DIR) / ".mc_param_search.lock")
    try:
        assert cli.main(["--param-search-backlog"]) == 6
        assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA"]) == 6
        assert calls["p_search"] == []
    finally:
        held.close()


def test_param_own_lock_independent_of_main_lock(penv):
    cli, calls, state = penv
    held = cli.acquire_lock()                           # main lock held: search still runs
    try:
        assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA", "--no-apply"]) == 0
        assert [s for s, _ in calls["p_search"]] == ["S_ZZA"]
    finally:
        held.close()


def test_param_dry_run_plans_only_writes_nothing(penv, capsys):
    cli, calls, state = penv
    assert cli.main(["--param-search-backlog", "--dry-run"]) == 0
    assert [p[0] for p in calls["p_plan"]] == ["S_ZZA", "S_ZZB", "S_ZZC"]
    assert calls["p_search"] == [] and calls["p_confirm"] == [] and calls["p_record"] == []
    assert calls["compute"] == [] and calls["persist"] == [] and calls["digest"] == []
    assert not (Path(cli.LOG_DIR) / ".mc_validation.lock").exists()
    out = capsys.readouterr().out
    assert "S_ZZA: plan base_run=r-S_ZZA n_planned=6" in out and '  v00 {"lb": 20}' in out
    assert "est_search_min=7" in out
    assert "strategies=3" in _param_line(out)


def test_param_budget_env_and_batch_stop(penv, capsys, monkeypatch):
    cli, calls, state = penv
    monkeypatch.setenv("OPENCLAW_MC_PARAM_VARIANTS", "8")
    monkeypatch.setenv("OPENCLAW_MC_PARAM_BUDGET_MINS", "100")
    state["p_est"] = 15.0                              # (6 + 1) × 15 = 105 min > 100 left
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA", "--param-search", "S_ZZB", "--no-apply"]) == 0
    assert [(sid, {k: c[k] for k in ("n_variants", "budget_mins")})
            for sid, c in calls["p_search"]] == [("S_ZZA", {"n_variants": 8, "budget_mins": 100})]
    assert calls["p_search"][0][1]["deadline"] > 0
    out = capsys.readouterr().out
    assert "budget:" in out and "strategies=1" in _param_line(out)


def test_param_budget_defaults(penv):
    cli, calls, state = penv
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA", "--param-search", "S_ZZB", "--no-apply"]) == 0
    assert [{k: c[k] for k in ("n_variants", "budget_mins")} for _, c in calls["p_search"]] \
        == [{"n_variants": 16, "budget_mins": 300}] * 2
    d = [c["deadline"] for _, c in calls["p_search"]]
    assert d[0] == d[1]                                # one batch deadline


def test_param_ineligible_counted_no_row(penv, capsys):
    cli, calls, state = penv
    state["p_ineligible"] = {"S_ZZA": "empty_param_space"}
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA", "--param-search", "S_ZZB", "--no-apply"]) == 0
    assert [s for s, _ in calls["p_search"]] == ["S_ZZB"]
    assert [r[0] for r in calls["p_record"]] == ["S_ZZB"]
    out = capsys.readouterr().out
    assert "S_ZZA: ineligible (empty_param_space)" in out
    assert "ineligible=1" in _param_line(out)


def test_param_decision_folding_and_errors(penv, capsys):
    cli, calls, state = penv
    state["p_decision"] = {"S_ZZB": "keep_defaults", "S_ZZC": "insufficient_budget"}
    state["p_raise"] = {"S_ZZA"}
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA", "--param-search", "S_ZZB",
                     "--param-search", "S_ZZC", "--param-search", "S_ZZDEP"]) == 0
    assert calls["p_record"][:3] == [("S_ZZA", "error"), ("S_ZZB", "keep_defaults"),
                                     ("S_ZZC", "insufficient_budget")]
    assert calls["p_record_rows"][0]["superseded"] is True
    line = _param_line(capsys.readouterr().out)
    assert "keep_defaults=2" in line              # S_ZZDEP: confirm_rejected folds in
    assert "insufficient=1" in line and "errors=1" in line and "strategies=4" in line


def test_param_confirm_rejected_folds_into_keep_defaults(penv, capsys):
    cli, calls, state = penv
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA"]) == 0
    assert calls["p_record"] == [("S_ZZA", "confirm_rejected")]
    assert "candidate=1 applied=0 unjudged=0 regressed=0 keep_defaults=1" in \
        _param_line(capsys.readouterr().out)


def test_param_no_critical_p_refuses_before_confirm(penv, capsys):
    cli, calls, state = penv
    state["cfg"]["bh_critical_p"] = None
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA"]) == 0
    assert calls["p_confirm"] == []
    row = calls["p_record_rows"][0]
    assert row["apply_reason"] == "no_critical_p" and row["superseded"] is True


def test_param_regressed_verdict_stays_applied(penv, capsys):
    cli, calls, state = penv
    state["p_apply"] = {"S_ZZA": True}
    state["p"] = 0.5                                    # verdict computed but not pass
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA"]) == 0
    assert calls["p_record"] == [("S_ZZA", "applied_verdict_regressed")]
    assert "applied=0 unjudged=0 regressed=1" in _param_line(capsys.readouterr().out)


def test_param_summary_regex_matches_builder():
    cli = _load_cli()
    line = cli.param_summary_line({k: 0 for k in cli.PARAM_COUNT_KEYS}, 0, 1.23)
    assert PARAM_RE.match(line) and line.endswith("elapsed_s=1.2")


def test_param_unit_files_documented_not_installed():
    sd = ROOT / "docs/systemd"
    for name in ("openclaw-mc-param-search.service", "openclaw-mc-param-search.timer"):
        assert not (sd / name).exists(), name          # install_systemd.sh globs the top level
    svc = (sd / "mc-param-search/openclaw-mc-param-search.service").read_text()
    tmr = (sd / "mc-param-search/openclaw-mc-param-search.timer").read_text()
    assert "Type=oneshot" in svc
    assert re.search(r"^SuccessExitStatus=5$", svc, re.M)   # rc 6 (lock held) stays a failure
    assert ("ExecStart=/usr/bin/python3 scripts/run_mc_validation.py --param-search-backlog"
            in svc)
    for k in ("WorkingDirectory=/root/openclaw", "Nice=19", "MemoryMax=5G",
              "TimeoutStartSec=21600",
              "Environment=PYTHONPATH=src PYTHONHASHSEED=0 NUMEXPR_MAX_THREADS=1"):
        assert k in svc, k
    assert "OnCalendar=Sun *-*-* 00:30:00 America/New_York" in tmr
    assert "Persistent=false" in tmr
    readme = (ROOT / "docs/systemd/README.md").read_text()
    assert "mc-param-search/openclaw-mc-param-search" in readme and "not installed" in readme
    installer = (ROOT / "scripts/install_systemd.sh").read_text()
    assert "mc-param-search" not in installer


# ── Task 4 fix round 1 ─────────────────────────────────────────────────────
def test_param_all_ineligible_posts_no_digest(penv, capsys):
    cli, calls, state = penv
    state["p_ineligible"] = {s: "no_param_space" for s in ("S_ZZA", "S_ZZB", "S_ZZC")}
    assert cli.main(["--param-search-backlog"]) == 0
    assert calls["p_search"] == [] and calls["digest"] == []
    assert "ineligible=3" in _param_line(capsys.readouterr().out)


def test_param_digest_posted_when_searched(penv):
    cli, calls, state = penv
    state["p_decision"] = {"S_ZZA": "keep_defaults"}
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA"]) == 0
    assert len(calls["digest"]) == 1


def test_param_digest_posted_on_window_rc_without_search(penv):
    cli, calls, state = penv
    state["clock"] = [datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc),
                      datetime(2026, 12, 7, 19, 0, tzinfo=timezone.utc)]
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA"]) == 5
    assert calls["p_search"] == [] and len(calls["digest"]) == 1


def test_param_no_double_count_when_record_fails_after_apply(penv, capsys):
    cli, calls, state = penv
    state["p_apply"] = {"S_ZZA": True}
    state["p_record_fail"] = {"S_ZZA"}
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA"]) == 0
    assert calls["p_record"] == [("S_ZZA", "error")]
    row = calls["p_record_rows"][0]
    assert row["applied"] is True and row["new_run_id"] == "new-S_ZZA" and not row.get("superseded")
    line = _param_line(capsys.readouterr().out)
    assert "candidate=1 applied=0 unjudged=0 regressed=0 keep_defaults=0" in line
    assert "errors=1" in line


def test_param_no_double_count_when_record_fails_after_keep(penv, capsys):
    cli, calls, state = penv
    state["p_decision"] = {"S_ZZA": "keep_defaults"}
    state["p_record_fail"] = {"S_ZZA"}
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA"]) == 0
    line = _param_line(capsys.readouterr().out)
    assert "keep_defaults=0" in line and "errors=1" in line


def test_param_line_prints_engine_sharpes_when_present(penv):
    cli, calls, state = penv
    state["p_apply"] = {"S_ZZA": True}
    state["p_extra"] = {"S_ZZA": {"defaults_engine_sharpe": 0.52,
                                  "candidate_engine_sharpe": 0.93}}
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA"]) == 0
    app = [l for l in calls["digest"][-1][1] if l.startswith("S_ZZA:")][0]
    assert "sharpe[engine] defaults 0.520->confirm 0.950 winner 0.930" in app
    assert "winner 0.900" not in app and '{"lb": 20} -> {"lb": 40}' in app


def test_param_line_falls_back_to_selection_sharpes():
    cli = _load_cli()
    ln = cli._param_line({"strategy_id": "S_ZZA", "decision": "keep_defaults",
                          "defaults_sharpe": 0.5, "candidate_sharpe": 0.7})
    assert "sharpe defaults 0.500->winner 0.700" in ln and "engine" not in ln


@pytest.mark.parametrize("decision,reason", [
    ("insufficient_budget", "budget_truncated after 3 variant(s): 3 usable < 6"),
    ("keep_defaults", "budget_truncated after 8 of 16 variant(s)")])
def test_param_budget_stop_ends_batch_rc0(penv, capsys, decision, reason):
    cli, calls, state = penv
    state["p_decision"] = {"S_ZZA": decision}
    state["p_extra"] = {"S_ZZA": {"reasons": [reason]}}
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA", "--param-search", "S_ZZB"]) == 0
    assert [s for s, _ in calls["p_search"]] == ["S_ZZA"]
    assert calls["p_record"] == [("S_ZZA", decision)]
    assert not calls["p_record_rows"][0].get("superseded")
    out = capsys.readouterr().out
    assert "interrupted=0" in _param_line(out) and "wall clock" in out


def test_param_deadline_passed_as_batch_wall_clock(penv, monkeypatch):
    cli, calls, state = penv
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA", "--param-search", "S_ZZB", "--no-apply"]) == 0
    d = [c["deadline"] for _, c in calls["p_search"]]
    assert len(set(d)) == 1                              # one deadline for the whole batch


# ── F1: --param-revert ─────────────────────────────────────────────────────
@pytest.fixture
def renv(penv, monkeypatch):
    cli, calls, state = penv
    calls["p_revert"] = []
    calls["hook"] = []
    state["p_revert_dec"] = "reverted"

    def revert(conn, sid, *, actor, backtest=None, window_hit=None):
        calls["p_revert"].append((sid, actor))
        dec = state["p_revert_dec"]
        if dec == "interrupted" or (window_hit is not None and state.get("p_revert_window")
                                    and window_hit(50)):
            return {"strategy_id": sid, "decision": "interrupted", "superseded": True,
                    "reasons": ["interrupted:window"]}
        out = {"strategy_id": sid, "decision": dec, "reasons": [],
               "params_before": {"lb": 40}, "base_run_id": "r-" + sid}
        if dec == "reverted":
            out.update(applied=True, new_run_id="new-" + sid)
        return out
    monkeypatch.setattr(cli.param_search, "revert", revert)
    from montecarlo import hook
    monkeypatch.setattr(hook, "spawn_on_primary_run",
                        lambda sid, run_id=None, **k: calls["hook"].append((sid, run_id)) or True)
    return cli, calls, state


def test_param_revert_requires_operator_actor(renv):
    cli, calls, _ = renv
    assert cli.main(["--param-revert", "S_ZZA"]) == 2
    assert cli.main(["--param-revert", "S_ZZA", "--actor", "bot"]) == 2
    assert calls["p_revert"] == []


def test_param_revert_no_tuned_row_rc0_nothing_recorded(renv):
    cli, calls, state = renv
    state["p_revert_dec"] = "no_tuned_row"
    assert cli.main(["--param-revert", "S_ZZA", "--actor", "operator:t"]) == 0
    assert calls["p_revert"] == [("S_ZZA", "operator:t")]
    assert calls["p_record"] == [] and calls["compute"] == []


def test_param_revert_judged_and_recorded_reverted(renv, capsys):
    cli, calls, state = renv
    assert cli.main(["--param-revert", "S_ZZA", "--actor", "operator:t"]) == 0
    assert calls["compute"] == ["S_ZZA"]
    assert calls["p_record"] == [("S_ZZA", "reverted")]
    row = calls["p_record_rows"][-1]
    assert row["new_run_id"] == "new-S_ZZA" and row.get("new_run_verdict")
    assert calls["hook"] == []
    assert "decision=reverted" in capsys.readouterr().out


def test_param_revert_unjudged_spawns_hook(renv, monkeypatch):
    cli, calls, state = renv
    monkeypatch.setattr(cli, "MAIN_LOCK_WAIT_S", 0.0)
    held = cli.acquire_lock(cli.LOCK_PATH)
    try:
        assert cli.main(["--param-revert", "S_ZZA", "--actor", "operator:t"]) == 0
    finally:
        held.close()
    assert calls["hook"] == [("S_ZZA", "new-S_ZZA")]
    assert calls["p_record"] == [("S_ZZA", "reverted")]


def test_param_revert_window_rc5_and_lock(renv):
    cli, calls, state = renv
    state["clock"] = [datetime(2026, 12, 7, 19, 30, tzinfo=timezone.utc)]
    assert cli.main(["--param-revert", "S_ZZA", "--actor", "operator:t"]) == 5
    assert calls["p_revert"] == []
    state["clock"] = [datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)]
    held = cli.acquire_lock(Path(cli.LOG_DIR) / cli.PARAM_LOCK_NAME)
    try:
        assert cli.main(["--param-revert", "S_ZZA", "--actor", "operator:t"]) == 6
    finally:
        held.close()
    assert calls["p_revert"] == []


def test_param_revert_exclusive_with_search():
    cli = _load_cli()
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["--param-revert", "S_ZZA", "--param-search", "S_ZZB"])


# ── F2: cooldown ───────────────────────────────────────────────────────────
def test_param_backlog_cooldown_skips_recent_tuned_rows(penv, capsys):
    cli, calls, state = penv
    now = state["clock"][0]
    state["p_tuned_at"] = {"S_ZZA": now - timedelta(days=10), "S_ZZB": now - timedelta(days=120)}
    assert cli.main(["--param-search-backlog"]) == 0
    assert "S_ZZA" not in [s for s, _ in calls["p_search"]]
    assert "S_ZZB" in [s for s, _ in calls["p_search"]]
    assert "S_ZZA" not in calls["p_elig"]
    assert all(r[0] != "S_ZZA" for r in calls["p_record"])
    out = capsys.readouterr().out
    assert "S_ZZA: ineligible (cooldown" in out


def test_param_backlog_cooldown_env(penv, monkeypatch):
    cli, calls, state = penv
    now = state["clock"][0]
    state["p_tuned_at"] = {"S_ZZA": now - timedelta(days=10)}
    monkeypatch.setenv("OPENCLAW_MC_PARAM_COOLDOWN_DAYS", "5")
    assert cli.main(["--param-search-backlog"]) == 0
    assert "S_ZZA" in [s for s, _ in calls["p_search"]]


def test_param_explicit_ignores_cooldown(penv):
    cli, calls, state = penv
    state["p_tuned_at"] = {"S_ZZA": state["clock"][0] - timedelta(days=1)}
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA"]) == 0
    assert [s for s, _ in calls["p_search"]] == ["S_ZZA"]


def test_param_backlog_cooldown_lookup_failure_refuses(penv, monkeypatch):
    cli, calls, state = penv

    def boom(conn):
        raise RuntimeError("db down")
    monkeypatch.setattr(cli, "_tuned_set_at", boom)
    assert cli.main(["--param-search-backlog"]) == 1
    assert calls["p_search"] == []


# ── F5: busy box + help ────────────────────────────────────────────────────
def test_param_busy_box_interrupt_rc5_superseded(penv, monkeypatch, capsys):
    cli, calls, state = penv
    state["p_decision"] = {"S_ZZA": "interrupted"}
    state["p_extra"] = {"S_ZZA": {"reasons": ["interrupted:backtest_busy after 3 variant(s)"],
                                  "candidate": None}}
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA"]) == 5
    rows = calls["p_record_rows"]
    assert rows[-1]["decision"] == "interrupted" and rows[-1]["superseded"] is True
    assert "kept the box busy" in capsys.readouterr().out


def test_param_help_mentions_capped_unit():
    cli = _load_cli()
    h = cli.build_parser().format_help()
    assert h.count("capped transient unit") >= 3


# ── F7: actor for an applying explicit search, hook on unjudged ────────────
def test_param_explicit_apply_requires_operator_actor(penv):
    cli, calls, state = penv
    for argv in (["--param-search", "S_ZZA"], ["--param-search", "S_ZZA", "--actor", "bot"]):
        with pytest.raises(SystemExit) as ei:
            cli.main(argv)
        assert ei.value.code == 2
    assert calls["p_search"] == []
    assert cli.main(["--param-search", "S_ZZA", "--no-apply"]) == 0
    assert cli.main(["--param-search", "S_ZZA", "--dry-run"]) == 0


def test_param_actor_passed_to_apply_backlog_has_none(penv):
    cli, calls, state = penv
    state["p_apply"] = {"S_ZZA": True}
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA"]) == 0
    assert calls["p_confirm_actor"] == ["operator:t"]
    calls["p_confirm_actor"].clear()
    calls["p_confirm"].clear()
    assert cli.main(["--param-search-backlog"]) == 0
    assert calls["p_confirm_actor"] and set(calls["p_confirm_actor"]) == {None}
    assert all(al is False for _, _, al in calls["p_confirm"])


def test_param_applied_unjudged_spawns_hook(penv, monkeypatch):
    cli, calls, state = penv
    state["p_apply"] = {"S_ZZA": True}
    hooks = []
    from montecarlo import hook
    monkeypatch.setattr(hook, "spawn_on_primary_run",
                        lambda sid, run_id=None, **k: hooks.append((sid, run_id)) or True)
    monkeypatch.setattr(cli, "MAIN_LOCK_WAIT_S", 0.0)
    held = cli.acquire_lock(cli.LOCK_PATH)
    try:
        assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA"]) == 0
    finally:
        held.close()
    assert hooks == [("S_ZZA", "new-S_ZZA")]
    row = calls["p_record_rows"][-1]
    assert row["decision"] == "applied_unjudged" and "hook_spawned=True" in row["reasons"]


def test_param_judged_apply_spawns_no_hook(penv, monkeypatch):
    cli, calls, state = penv
    state["p_apply"] = {"S_ZZA": True}
    hooks = []
    from montecarlo import hook
    monkeypatch.setattr(hook, "spawn_on_primary_run", lambda *a, **k: hooks.append(a) or True)
    assert cli.main(["--actor", "operator:t", "--param-search", "S_ZZA"]) == 0
    assert hooks == []
