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
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest

from montecarlo import hook, verdict

ROOT = Path(__file__).resolve().parents[2]
REGIMES = ("LOW_VOL", "TRANSITIONING", "HIGH_VOL", "CRISIS", "ALL")
SUMMARY_RE = re.compile(
    r"^mc_validation: strategies=\d+ pass=\d+ fail=\d+ insufficient=\d+ unverifiable=\d+ "
    r"unsupported=\d+ cells_off=\d+ deprecated=\d+ gate=(on|off) critical_p=\S+ "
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
             "followups": 0, "digest": [], "selfproof": [], "single": []}
    rows = [
        {"sid": "S_ZZA", "run_id": "ra", "status": "approved", "sleeve": False},
        {"sid": "S_ZZB", "run_id": "rb", "status": "approved", "sleeve": False},
        {"sid": "S_ZZC", "run_id": "rc", "status": "pending_approval", "sleeve": False},
        {"sid": "S_ZZSLV", "run_id": "rs", "status": "approved", "sleeve": True},
        {"sid": "S_ZZDEP", "run_id": "rd", "status": "deprecated", "sleeve": False},
    ]
    state = {"selfproof_ok": True, "raise_for": set(), "apply_result": None,
             "followup_rc": (0, 0), "cfg": dict(verdict.DEFAULTS), "rows": rows,
             "manifest": {"S_ZZDEP": "deprecated"}}

    monkeypatch.delenv("OPENCLAW_MC_GATE", raising=False)
    monkeypatch.setattr(cli, "LOG_DIR", tmp_path)
    monkeypatch.setattr(cli, "LOCK_PATH", tmp_path / ".mc_validation.lock")
    monkeypatch.setattr(cli, "_connect", lambda: FakeConn())
    monkeypatch.setattr(cli, "_now_utc",
                        lambda: datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc))  # Monday
    monkeypatch.setattr(cli, "_primary_rows", lambda conn: list(state["rows"]))
    monkeypatch.setattr(cli, "_manifest_states", lambda: dict(state["manifest"]))
    monkeypatch.setattr(cli.verdict, "load_cfg", lambda conn=None: dict(state["cfg"]))
    monkeypatch.setattr(cli.verdict, "make_bench_series_for", lambda conn, prices_loader=None: None)

    def compute(conn, sid, *, cfg, bench_series_for):
        calls["compute"].append(sid)
        if sid in state["raise_for"]:
            raise MemoryError("boom")
        return fake_result(sid, next(r["run_id"] for r in state["rows"] if r["sid"] == sid))
    monkeypatch.setattr(cli.verdict, "compute_strategy", compute)

    def selfproof(*, seeds, cfg):
        calls["selfproof"].append(seeds)
        return {"null_pass_rate": 0.0, "clustered_null_pass_rate": 0.0,
                "planted_pass_rate": 0.94 if state["selfproof_ok"] else 0.5,
                "ok": state["selfproof_ok"],
                "detail": {"seeds": seeds, "elapsed_s": 1.0, "fixture": {"days": 1500}}}
    monkeypatch.setattr(cli.selfproof, "run_selfproof", selfproof)
    monkeypatch.setattr(cli.verdict, "persist",
                        lambda conn, results, *, dry_run: calls["persist"].append(
                            ([r["strategy_id"] for r in results], dry_run)) or [])
    monkeypatch.setattr(cli, "_store_critical_p", lambda conn, p: calls["store"].append(p))

    def plan(conn, results):
        calls["plan"].append([r["strategy_id"] for r in results])
        return [{"strategy_id": "S_ZZA", "regime": "CRISIS", "action": "cell_off",
                 "verdict_id": None, "detail": {}}]
    monkeypatch.setattr(cli.gate, "plan_actions", plan)

    def apply(conn, actions, *, dry_run):
        calls["apply"].append(dry_run)
        return state["apply_result"] or {"cell_off": len(actions), "deprecate": 0, "skipped": 0}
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
    assert cli.main(["--all", "--skip-selfproof"]) == 0
    assert calls["apply"] == [False] and calls["followups"] == 1
    line = _summary(capsys.readouterr().out)
    assert "gate=on" in line and "cells_off=1" in line


def test_followup_failure_rc4(env, capsys):
    cli, calls, state = env
    state["followup_rc"] = (0, 1)
    assert cli.main(["--all", "--skip-selfproof"]) == 4
    out = capsys.readouterr().out
    assert "FOLLOW-UP FAILED" in out
    assert any("strategy_weights rc=1" in l for l in calls["digest"][0][1])


def test_no_followups_when_nothing_applied(env):
    cli, calls, state = env
    state["apply_result"] = {"cell_off": 0, "deprecate": 0, "skipped": 1}
    assert cli.main(["--all", "--skip-selfproof"]) == 0
    assert calls["followups"] == 0


def test_gate_env_off_applies_nothing(env, monkeypatch, capsys):
    cli, calls, _ = env
    monkeypatch.setenv("OPENCLAW_MC_GATE", "0")
    assert cli.main(["--all", "--skip-selfproof"]) == 0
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
    assert cli.main(["--all", "--skip-selfproof"]) == 5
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
    assert argv[-2:] == ["--strategy", "S_ZZA"] and argv[-3].endswith("run_mc_validation.py")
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
