"""Stage 3 param search orchestration: worker, variant loop + cache, plan,
eligible, confirm/apply, record. Fake connections, injected runner/backtest,
tmp cache dirs; no process is spawned and no real DB is touched."""
from __future__ import annotations

import importlib.util
import subprocess
import types
from pathlib import Path

import numpy as np
import pytest

from execution import backtest_coupled_recs as bcr
from montecarlo import exit_search as es
from montecarlo import gate
from montecarlo import param_search as ps
from strategies import tuned_params

ROOT = Path(__file__).resolve().parents[2]
SID = "S_ZZT1"


_REAL_BUSY_PIDS = ps._busy_pids


@pytest.fixture(autouse=True)
def _idle_box(monkeypatch):
    """Never scan the real /proc or sleep: the box is idle unless a test says so."""
    monkeypatch.setattr(ps, "_busy_pids", lambda *a, **k: [])
    monkeypatch.setattr(ps, "_sleep", lambda s: None)
BASE = "11111111-1111-1111-1111-111111111111"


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
        self.conn.events.append("execute")
        self._rows = list(self.conn.results.pop(0)) if self.conn.results else []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def close(self):
        pass


class FakeConn:
    def __init__(self, results=None, events=None):
        self.sql, self.results = [], list(results or [])
        self.events = events if events is not None else []
        self.commits = self.rollbacks = 0
        self.closed = False

    def cursor(self, *a, **k):
        return FakeCur(self)

    def commit(self):
        self.commits += 1
        self.events.append("commit")

    def rollback(self):
        self.rollbacks += 1
        self.events.append("rollback")

    def close(self):
        self.closed = True


def _load_worker():
    spec = importlib.util.spec_from_file_location(
        "mc_param_variant_t3", ROOT / "scripts" / "mc_param_variant.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def worker():
    mod = _load_worker()
    mod._real_mark_oom_victim = mod._mark_oom_victim
    mod._mark_oom_victim = lambda *a, **k: True     # never re-score the pytest process
    return mod


def _ss(run_id, n=40, parity_ok=True, status=None):
    dates = [f"2026-01-{d:02d}" for d in range(1, 21)]
    row = types.SimpleNamespace(trades=[{}] * n, dates=dates,
                                returns=np.linspace(-0.01, 0.02, 20), sharpe=1.25,
                                parity_ok=parity_ok, status=status)
    return types.SimpleNamespace(run_id=run_id, rows={"ALL": row})


# ── worker ─────────────────────────────────────────────────────────────────
@pytest.fixture
def wenv(worker, monkeypatch):
    st = {"conn": FakeConn(), "calls": [], "ss_run": "run-v", "raise": None}
    monkeypatch.setattr(worker, "_connect", lambda: st["conn"])

    def rb(sid, **kw):
        st["calls"].append(("run_backtest", sid, kw))
        if st["raise"]:
            raise st["raise"]
        return "run-v", {"sharpe": 1.2, "total_trades": 40}

    def lss(conn, sid, **kw):
        assert conn is st["conn"]
        st["calls"].append(("series", sid))
        return _ss(st["ss_run"])
    monkeypatch.setattr(worker.ub, "run_backtest", rb)
    monkeypatch.setattr(worker.series, "load_strategy_series", lss)
    return st


def test_worker_success_rolls_back_never_commits_and_npz_roundtrips(worker, wenv, tmp_path):
    out = tmp_path / "v.npz"
    params = {"a": 3, "b": 0.5}
    rc = worker.run(SID, params, out, universe_cap="tier_liquid", end_date="2026-11-30")
    assert rc == 0
    c = wenv["conn"]
    assert c.rollbacks == 1 and c.commits == 0 and c.closed
    _, sid, kw = wenv["calls"][0]
    assert kw["commit"] is False and kw["conn"] is c and kw["strategy_params"] == params
    assert kw["universe_cap"] == "tier_liquid" and kw["end_date"] == "2026-11-30"
    assert kw["generate_tearsheet"] is False and kw["return_metrics"] is True
    assert [x[0] for x in wenv["calls"]] == ["run_backtest", "series"]
    s = ps.load_cached(out, params)
    assert s["n_trades"] == 40 and s["sharpe"] == pytest.approx(1.25)
    assert s["engine_sharpe"] == pytest.approx(1.2)          # run_backtest's own metric
    assert s["parity_ok"] is True and s["status"] is None
    assert s["dates"].dtype == np.dtype("datetime64[D]") and len(s["dates"]) == 20
    np.testing.assert_allclose(s["returns"], np.linspace(-0.01, 0.02, 20))
    assert ps.load_cached(out, {"a": 4, "b": 0.5}) is None      # other params: miss
    assert not list(tmp_path.glob("*.tmp*"))


def test_worker_exception_rolls_back_never_commits(worker, wenv, tmp_path):
    wenv["raise"] = RuntimeError("sim died")
    with pytest.raises(RuntimeError):
        worker.run(SID, {"a": 1}, tmp_path / "v.npz")
    c = wenv["conn"]
    assert c.rollbacks == 1 and c.commits == 0
    assert not (tmp_path / "v.npz").exists()


def test_worker_main_nonzero_on_exception(worker, wenv, tmp_path):
    wenv["raise"] = RuntimeError("sim died")
    rc = worker.main(["--strategy", SID, "--params", '{"a": 1}', "--out",
                      str(tmp_path / "v.npz")])
    assert rc != 0 and wenv["conn"].commits == 0


def test_worker_series_of_another_run_fails(worker, wenv, tmp_path):
    wenv["ss_run"] = "old-primary"
    rc = worker.run(SID, {"a": 1}, tmp_path / "v.npz")
    assert rc != 0 and wenv["conn"].rollbacks == 1 and wenv["conn"].commits == 0
    assert not (tmp_path / "v.npz").exists()


# ── run_variants ───────────────────────────────────────────────────────────
def _plan(fp="f1", base=BASE, n=4):
    return {"strategy_id": SID, "base_run_id": base, "fingerprint": "space-fp",
            "cache_fingerprint": fp, "est_minutes_per_run": 15.0,
            "variants": [{"a": i} for i in range(1, n + 1)], "universe_cap": None,
            "end_date": "2026-11-30"}


def _writer(worker, calls, fail=()):
    def runner(plan, params, out_path, timeout_s=None):
        calls.append(params["a"])
        if params["a"] in fail:
            return False
        worker.write_npz(out_path, dates=["2026-01-02", "2026-01-05"], returns=[0.01, -0.02],
                         n_trades=50, sharpe=0.3, elapsed_s=1.0, params=params,
                         engine_sharpe=0.31, parity_ok=True, status=None)
        return True
    return runner


def test_run_variants_cache_hit_skips_runner(worker, tmp_path):
    calls = []
    p = _plan()
    first = ps.run_variants(p, cache_dir=tmp_path, runner=_writer(worker, calls))
    assert calls == [1, 2, 3, 4] and all(s is not None for s in first)
    again = ps.run_variants(p, cache_dir=tmp_path, runner=_writer(worker, calls))
    assert calls == [1, 2, 3, 4] and all(s["n_trades"] == 50 for s in again)


def test_run_variants_failure_is_none_and_continues(worker, tmp_path):
    calls = []
    res = ps.run_variants(_plan(), cache_dir=tmp_path, runner=_writer(worker, calls, fail={2}))
    assert calls == [1, 2, 3, 4]
    assert res[1] is None and all(res[i] is not None for i in (0, 2, 3))


def test_run_variants_runner_raising_is_none(tmp_path):
    def boom(*a, **k):
        raise OSError("spawn failed")
    res = ps.run_variants(_plan(n=2), cache_dir=tmp_path, runner=boom)
    assert res == [None, None]


def test_run_variants_window_before_variant_3_interrupts_keeps_cache(worker, tmp_path):
    calls, hits = [], []

    def wh(lead):
        hits.append(lead)
        return len(hits) == 3
    p = _plan()
    with pytest.raises(ps.SearchInterrupted) as ei:
        ps.run_variants(p, cache_dir=tmp_path, runner=_writer(worker, calls), window_hit=wh)
    assert ei.value.reason == "window" and ei.value.done == 2
    assert calls == [1, 2] and hits == [50, 50, 50]
    assert ps.cache_path(p, {"a": 1}, tmp_path).exists()
    assert ps.cache_path(p, {"a": 2}, tmp_path).exists()
    assert not ps.cache_path(p, {"a": 3}, tmp_path).exists()
    # the retry reuses 1-2 and runs only 3-4
    ps.run_variants(p, cache_dir=tmp_path, runner=_writer(worker, calls))
    assert calls == [1, 2, 3, 4]


def test_run_variants_deadline_interrupts(worker, tmp_path):
    with pytest.raises(ps.SearchInterrupted) as ei:
        ps.run_variants(_plan(), cache_dir=tmp_path, runner=_writer(worker, []), deadline=0.0)
    assert ei.value.reason == "deadline" and ei.value.done == 0


@pytest.mark.parametrize("other", [{"fp": "f2"}, {"base": "22222222-2222-2222-2222-222222222222"}])
def test_run_variants_other_fingerprint_or_base_misses(worker, tmp_path, other):
    calls = []
    ps.run_variants(_plan(), cache_dir=tmp_path, runner=_writer(worker, calls))
    ps.run_variants(_plan(**other), cache_dir=tmp_path, runner=_writer(worker, calls))
    assert calls == [1, 2, 3, 4, 1, 2, 3, 4]


def test_default_cache_dir_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv(ps.CACHE_DIR_ENV, str(tmp_path))
    assert ps.default_cache_dir() == tmp_path


# ── default runner (no process spawned) ───────────────────────────────────
def test_variant_cmd_scope_nice_env():
    p = dict(_plan(), universe_cap="tier_liquid")
    argv, env, cwd = ps.variant_cmd(p, {"a": 2}, "/x/v.npz", scope=True)
    assert argv[:5] == ["systemd-run", "--scope", "--quiet", "-p", "MemoryMax=4500M"]
    assert "OOMScoreAdjust=1000" not in " ".join(argv)       # systemd rejects it on scopes
    assert argv[5:8] == ["nice", "-n", "19"]
    assert argv[argv.index("--params") + 1] == '{"a":2}'
    assert argv[argv.index("--universe-cap") + 1] == "tier_liquid"
    assert argv[argv.index("--end-date") + 1] == "2026-11-30"
    assert argv[9].endswith("scripts/mc_param_variant.py")
    for k, v in (("PYTHONHASHSEED", "0"), ("NUMEXPR_MAX_THREADS", "1"),
                 ("OPENCLAW_MC_ON_PRIMARY_RUN", "0"), ("OPENCLAW_BT_TEARSHEET", "0"),
                 ("PYTHONPATH", "src")):
        assert env[k] == v
    assert cwd == str(ROOT)
    plain, _, _ = ps.variant_cmd(_plan(), {"a": 2}, "/x/v.npz", scope=False)
    assert plain[:3] == ["nice", "-n", "19"] and "--universe-cap" not in plain


def test_default_runner_kills_group_on_timeout(monkeypatch):
    import os
    killed = []

    class P:
        pid = 4242
        n = 0

        def wait(self, timeout=None):
            P.n += 1
            if P.n == 1:
                raise subprocess.TimeoutExpired("x", timeout)
            return -9

        def poll(self):
            return -9
    monkeypatch.setattr(ps, "_scope_available", lambda: False)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: (
        killed.append(("popen", k.get("start_new_session"))) or P()))
    monkeypatch.setattr(os, "killpg", lambda pid, sig: killed.append(("killpg", pid)))
    assert ps.default_runner(_plan(), {"a": 1}, "/x/v.npz", timeout_s=1) is False
    assert killed[0] == ("popen", True) and killed[1:] and set(killed[1:]) == {("killpg", 4242)}


def _runner_env(monkeypatch, wait_fn):
    import os
    import signal
    ev = {"killpg": [], "kill": [], "handlers": []}

    class P:
        pid = 4343

        def wait(self, timeout=None):
            return wait_fn(ev)

        def poll(self):
            return 0
    monkeypatch.setattr(ps, "_scope_available", lambda: False)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: P())
    monkeypatch.setattr(os, "killpg", lambda pid, sig: ev["killpg"].append((pid, sig)))
    monkeypatch.setattr(os, "kill", lambda pid, sig: ev["kill"].append((pid, sig)))
    prev = object()

    def fake_signal(sig, handler):
        ev["handlers"].append((sig, handler))
        return prev if len(ev["handlers"]) == 1 else None
    monkeypatch.setattr(signal, "signal", fake_signal)
    ev["prev"] = prev
    return ev


def test_default_runner_kills_group_on_normal_exit_and_restores_handler(monkeypatch):
    import signal
    ev = _runner_env(monkeypatch, lambda ev: 0)
    assert ps.default_runner(_plan(), {"a": 1}, "/x/v.npz", timeout_s=5) is True
    assert ev["killpg"] == [(4343, signal.SIGKILL)]
    assert ev["handlers"][0][0] == signal.SIGTERM and ev["handlers"][-1] == (signal.SIGTERM, ev["prev"])


def test_default_runner_kills_group_on_any_exception(monkeypatch):
    def boom(ev):
        raise KeyboardInterrupt
    ev = _runner_env(monkeypatch, boom)
    with pytest.raises(KeyboardInterrupt):
        ps.default_runner(_plan(), {"a": 1}, "/x/v.npz", timeout_s=5)
    assert ev["killpg"] and ev["killpg"][0][0] == 4343


def test_default_runner_sigterm_kills_group_and_reraises(monkeypatch):
    import os
    import signal

    def term(ev):
        handler = ev["handlers"][0][1]
        handler(signal.SIGTERM, None)
        return 0
    ev = _runner_env(monkeypatch, term)
    ps.default_runner(_plan(), {"a": 1}, "/x/v.npz", timeout_s=5)
    assert ev["killpg"][0] == (4343, signal.SIGKILL)
    assert ev["handlers"][1] == (signal.SIGTERM, ev["prev"])        # previous handler back
    assert ev["kill"] == [(os.getpid(), signal.SIGTERM)]           # re-raised to ourselves


# ── F5: box-level backtest exclusivity ─────────────────────────────────────
def test_script_of_matches_interpreter_scripts_only():
    assert ps._script_of(["/usr/bin/python3", "-u", "src/backtest/unified_backtest.py", "--x"]) \
        == "unified_backtest"
    assert ps._script_of(["python3", "-m", "backtest.unified_backtest"]) == "unified_backtest"
    assert ps._script_of(["node", "scripts/refresh_backtests_resumable.js"]) == \
        "refresh_backtests_resumable"
    assert ps._script_of(["grep", "unified_backtest"]) is None
    assert ps._script_of(["python3", "-m", "pytest", "tests/backtest/test_unified_backtest.py"]) \
        == "pytest"
    assert ps._script_of(["nice", "-n", "19", "python3", "scripts/mc_param_variant.py"]) is None
    assert ps._script_of([]) is None


def test_busy_pids_excludes_self_and_descendants():
    table = {
        100: (1, ["python3", "scripts/run_mc_validation.py", "--param-search", "S"]),
        101: (100, ["systemd-run", "--scope", "nice", "python3", "scripts/mc_param_variant.py"]),
        102: (101, ["python3", "scripts/mc_param_variant.py", "--strategy", "S"]),
        200: (1, ["python3", "scripts/rebacktest_runner.py"]),
        300: (1, ["python3", "src/backtest/unified_backtest.py", "--strategy-id", "X"]),
        400: (1, ["grep", "unified_backtest"]),
        500: (1, ["python3", "-m", "pytest", "tests/backtest/test_unified_backtest.py"]),
    }
    assert _REAL_BUSY_PIDS(table, me=100) == [200, 300]


def test_wait_until_idle_polls_then_gives_up(monkeypatch):
    seq = [[7], [7], []]
    slept = []
    monkeypatch.setattr(ps, "_busy_pids", lambda: seq.pop(0) if seq else [])
    monkeypatch.setattr(ps, "_sleep", lambda s: slept.append(s))
    assert ps.wait_until_idle(wait_s=600, poll_s=30) == [] and slept == [30, 30]
    monkeypatch.setattr(ps, "_busy_pids", lambda: [9])
    slept.clear()
    assert ps.wait_until_idle(wait_s=600, poll_s=30) == [9] and len(slept) == 20


def test_run_variants_busy_box_interrupts(worker, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(ps, "wait_until_idle", lambda: [123])
    with pytest.raises(ps.SearchInterrupted) as ei:
        ps.run_variants(_plan(), cache_dir=tmp_path, runner=_writer(worker, calls))
    assert ei.value.reason == "backtest_busy" and calls == []


def test_search_busy_box_is_interrupted_superseded(penv, tmp_path, monkeypatch):
    monkeypatch.setattr(ps, "wait_until_idle", lambda: [123])
    res = ps.search_strategy(FakeConn(), SID, cfg={"cache_dir": tmp_path, "n_variants": 6,
                                                   "budget_mins": 300}, runner=lambda *a, **k: True)
    assert res["decision"] == "interrupted" and res["superseded"] is True
    assert res["reasons"] == ["interrupted:backtest_busy after 0 variant(s)"]


def test_confirm_busy_box_runs_nothing(aenv, monkeypatch):
    monkeypatch.setattr(ps, "wait_until_idle", lambda: [123])
    res = ps.confirm_and_apply(FakeConn(), cand(), dry_run=False, allow_live=False,
                               backtest=aenv["backtest"])
    assert res["decision"] == "interrupted" and res["apply_reason"] == "backtest_busy"
    assert res["superseded"] is True and aenv["bt"] == []


def test_revert_busy_box_runs_nothing(renv, monkeypatch):
    monkeypatch.setattr(ps, "wait_until_idle", lambda: [123])
    res = ps.revert(FakeConn(), SID, actor="operator:t", backtest=renv["backtest"])
    assert res["decision"] == "interrupted" and res["apply_reason"] == "backtest_busy"
    assert renv["bt"] == []


# ── plan ───────────────────────────────────────────────────────────────────
def _cls(space=None, defaults=None, has_space=True):
    d = defaults or {"a": 5, "b": 0.5, "c": 99}

    class S:
        def default_parameters(self):
            return dict(d)
    if has_space:
        S.PARAM_SPACE = space if space is not None else {"a": (1, 20), "b": (0.1, 0.9)}
    return S


@pytest.fixture
def penv(monkeypatch):
    st = {"primary": {"run_id": BASE, "total_sharpe": 0.8, "end_date": "2026-11-30",
                      "start_date": "2016-04-11",
                      "config": {"universe_bound_source": "cap",
                                 "universe_bound_tier": "tier_liquid"}},
          "cls": _cls(), "registry": ("pending_approval", False), "verdict": None,
          "verdict_kw": None}
    monkeypatch.setattr(ps, "_primary_run", lambda conn, sid: st["primary"])
    monkeypatch.setattr(ps, "strategy_class", lambda sid: st["cls"])
    monkeypatch.setattr(ps, "code_identity", lambda sid: {"code_sha": "c1", "head_sha": "h1"})
    monkeypatch.setattr(gate, "_registry", lambda conn, sid: st["registry"])
    st["tuned_row"] = None
    monkeypatch.setattr(ps, "_tuned_row", lambda conn, sid: st["tuned_row"])
    # the variant-0 reproduction guard has its own tests; elsewhere it is off
    monkeypatch.setattr(ps, "BASE_REPRO_TOL", float("inf"))

    def sv(conn, sid, **kw):
        st["verdict_kw"] = kw
        return st["verdict"]
    monkeypatch.setattr(gate, "strategy_verdict", sv)
    return st


def test_plan_full_budget_variant0_defaults(penv):
    p = ps.plan(FakeConn(), SID, n_variants=16, budget_mins=300)
    assert p["decision"] is None and len(p["variants"]) == 16
    assert p["variants"][0] == {"a": 5, "b": 0.5}
    assert p["defaults"] == {"a": 5, "b": 0.5}
    assert p["est_minutes_per_run"] == 15.0
    assert p["universe_cap"] == "tier_liquid" and p["end_date"] == "2026-11-30"
    assert p["base_run_id"] == BASE and p["fingerprint"]
    assert p == ps.plan(FakeConn(), SID, n_variants=16, budget_mins=300)   # deterministic


def test_plan_n_reduced_by_budget(penv):
    p = ps.plan(FakeConn(), SID, n_variants=16, budget_mins=120)
    assert p["decision"] is None and len(p["variants"]) == 8


def test_plan_insufficient_budget(penv):
    p = ps.plan(FakeConn(), SID, n_variants=16, budget_mins=89)
    assert p["decision"] == "insufficient_budget" and p["variants"] == []


def test_plan_uses_recorded_duration_and_no_cap_for_filter_ref(penv):
    penv["primary"]["config"] = {"elapsed_s": 600, "universe_bound_source": "filter_ref",
                                 "universe_bound_tier": "tier_liquid"}
    p = ps.plan(FakeConn(), SID, n_variants=16, budget_mins=100)
    assert p["est_minutes_per_run"] == 10.0 and len(p["variants"]) == 10
    assert p["universe_cap"] is None


# ── eligible ───────────────────────────────────────────────────────────────
def test_eligible_ok(penv):
    assert ps.eligible(FakeConn(), SID) == (True, "ok")
    assert penv["verdict_kw"] == {"enforced_only": True}
    penv["registry"] = ("approved", False)
    assert ps.eligible(FakeConn(), SID) == (True, "ok")


@pytest.mark.parametrize("mut,why", [
    (lambda st: st.update(registry=("deprecated", False)), "registry status=deprecated"),
    (lambda st: st.update(registry=(None, False)), "registry status=None"),
    (lambda st: st.update(registry=("approved", True)), "benchmark sleeve"),
    (lambda st: st.update(primary=None), "no primary run"),
    (lambda st: st["primary"].update(total_sharpe=0.0), "primary run total_sharpe=0.0"),
    (lambda st: st["primary"].update(total_sharpe=None), "primary run total_sharpe=None"),
    (lambda st: st.update(verdict="fail"), "mc verdict=fail"),
    (lambda st: st.update(cls=_cls(has_space=False)), "no_param_space"),
    (lambda st: st.update(cls=_cls(space={"zz": (1, 2)})), "unknown_key:zz"),
    (lambda st: st.update(cls=_cls(space={})), "empty_param_space"),
])
def test_eligible_refusals(penv, mut, why):
    mut(penv)
    assert ps.eligible(FakeConn(), SID) == (False, why)


def test_eligible_class_load_failure(penv, monkeypatch):
    def boom(sid):
        raise FileNotFoundError("no implementation file")
    monkeypatch.setattr(ps, "strategy_class", boom)
    ok, why = ps.eligible(FakeConn(), SID)
    assert ok is False and why.startswith("strategy class: FileNotFoundError")


# ── search_strategy ────────────────────────────────────────────────────────
def test_search_strategy_passes_space_and_seed(penv, monkeypatch, tmp_path, worker):
    seen = {}

    def sel(variants, series, *, seed, n_bootstrap, n_reality, space, baseline_idx=0):
        seen.update(seed=seed, space=space, n=len(variants), nb=n_bootstrap, bi=baseline_idx)
        return {"decision": "keep_defaults", "reasons": ["defaults_are_best"], "candidate": None,
                "grid": [{"usable": True}] * len(variants), "pbo": 0.5,
                "defaults_sharpe": 0.4}
    monkeypatch.setattr(ps, "select", sel)
    res = ps.search_strategy(FakeConn(), SID, cfg={"cache_dir": tmp_path, "n_variants": 6,
                                                   "budget_mins": 300, "n_bootstrap": 100},
                             runner=_writer_any(worker))
    assert seen["space"] == ps.parse_space(penv["cls"])[0] and seen["n"] == 6
    assert seen["seed"] == ps._seed(SID, res["fingerprint"]) and seen["nb"] == 100
    assert seen["bi"] == 0 and res["baseline"] == "defaults"
    assert res["decision"] == "keep_defaults" and res["strategy_id"] == SID
    assert res["base_run_id"] == BASE and res["n_variants"] == 6 and res["n_usable"] == 6
    assert res["fingerprint"] and "elapsed_s" in res


def _writer_any(worker):
    def runner(plan, params, out_path, timeout_s=None):
        worker.write_npz(out_path, dates=["2026-01-02"], returns=[0.0], n_trades=50,
                         sharpe=0.1, elapsed_s=1.0, params=params,
                         engine_sharpe=0.1 + params["a"] / 100.0, parity_ok=True, status=None)
        return True
    return runner


def test_search_strategy_interrupted_is_superseded(penv, tmp_path, worker):
    res = ps.search_strategy(FakeConn(), SID, cfg={"cache_dir": tmp_path, "n_variants": 6,
                                                   "budget_mins": 300},
                             runner=_writer_any(worker), window_hit=lambda lead: True)
    assert res["decision"] == "interrupted" and res["superseded"] is True
    assert res["base_run_id"] == BASE


def test_search_strategy_ineligible_runs_nothing(penv, tmp_path):
    penv["registry"] = ("deprecated", False)

    def runner(*a, **k):
        raise AssertionError("must not run")
    res = ps.search_strategy(FakeConn(), SID, cfg={"cache_dir": tmp_path}, runner=runner)
    assert res["decision"] == "ineligible"


# ── confirm_and_apply ──────────────────────────────────────────────────────
def cand(**kw):
    r = {"strategy_id": SID, "base_run_id": BASE, "decision": "candidate", "reasons": [],
         "candidate": {"a": 9, "b": 0.3}, "defaults": {"a": 5, "b": 0.5},
         "defaults_sharpe": 0.5, "candidate_sharpe": 0.9, "universe_cap": "tier_liquid",
         "defaults_engine_sharpe": 0.5, "candidate_engine_sharpe": 0.72,
         "end_date": "2026-11-30", "grid": [], "pbo": 0.1}
    r.update(kw)
    return r


@pytest.fixture
def aenv(monkeypatch):
    st = {"registry": ("pending_approval", False), "primary": BASE, "events": [],
          "bt": [], "metrics": {"sharpe": 0.7, "total_trades": 200}, "bt_raise": None,
          "set_raise": None, "panel": [], "reassign": [], "resolver": (None, None),
          "cconn": None}
    monkeypatch.setattr(gate, "_registry", lambda conn, sid: st["registry"])
    monkeypatch.setattr(gate, "_primary_run_id", lambda conn, sid: st["primary"])
    monkeypatch.setattr(es, "_rebuild_panel", lambda sid: st["panel"].append(sid))
    monkeypatch.setattr(es, "_reassign", lambda sid: st["reassign"].append(sid) or 0)
    monkeypatch.setattr(bcr, "_chosen_resolver", lambda sid: st["resolver"])

    def set_params(cur, sid, params, **kw):
        st["events"].append(("set_params", sid, dict(params or {}), kw))
        if st["set_raise"]:
            raise st["set_raise"]
        return {"before": {}, "after": dict(params or {})}
    monkeypatch.setattr(tuned_params, "set_params", set_params)

    def backtest(sid, **kw):
        st["bt"].append((sid, kw))
        if st["bt_raise"]:
            raise st["bt_raise"]
        st["cconn"] = FakeConn(events=st["events"])
        return st["cconn"], "new-run", dict(st["metrics"])
    st["backtest"] = backtest
    return st


def test_confirm_accept_set_params_then_commit(aenv):
    main = FakeConn()
    res = ps.confirm_and_apply(main, cand(), dry_run=False, allow_live=False,
                               backtest=aenv["backtest"])
    assert res["applied"] is True and res["decision"] == "applied"
    assert res["new_run_id"] == "new-run" and res["confirm_sharpe"] == 0.7
    sid, kw = aenv["bt"][0]
    assert kw == {"strategy_params": {"a": 9, "b": 0.3}, "universe_cap": "tier_liquid",
                  "end_date": "2026-11-30", "start_date": None}
    ev = [e if isinstance(e, str) else e[0] for e in aenv["events"]]
    assert ev.index("set_params") < ev.index("commit")
    assert ev.count("commit") == 1 and "rollback" not in ev
    _, _, params, skw = [e for e in aenv["events"] if not isinstance(e, str)][0]
    assert params == {"a": 9, "b": 0.3} and skw["actor"] == ps.ACTOR
    assert skw["base_run_id"] == BASE and skw["run_id"] == "new-run"
    c = aenv["cconn"]
    assert c.commits == 1 and c.closed and main.commits == 0
    assert aenv["panel"] == [SID] and aenv["reassign"] == []


def test_confirm_accept_reassigns_chosen_tier(aenv):
    aenv["resolver"] = (object(), "tier_liquid")
    res = ps.confirm_and_apply(FakeConn(), cand(), dry_run=False, allow_live=False,
                               backtest=aenv["backtest"])
    assert res["applied"] and aenv["reassign"] == [SID] and res["reassign_rc"] == 0


@pytest.mark.parametrize("metrics,cand_eng", [({"sharpe": 0.59, "total_trades": 200}, 0.58),
                                              ({"sharpe": 0.72, "total_trades": 29}, 0.72),
                                              ({"sharpe": 0.30, "total_trades": 200}, 0.31)])
def test_confirm_reject_rolls_back_no_set_params(aenv, metrics, cand_eng):
    aenv["metrics"] = metrics
    res = ps.confirm_and_apply(FakeConn(), cand(candidate_engine_sharpe=cand_eng),
                               dry_run=False, allow_live=False, backtest=aenv["backtest"])
    assert res["applied"] is False and res["decision"] == "confirm_rejected"
    assert res["apply_reason"] == "confirm_not_better"
    assert not [e for e in aenv["events"] if not isinstance(e, str)]
    c = aenv["cconn"]
    assert c.rollbacks >= 1 and c.commits == 0 and c.closed
    assert aenv["panel"] == []


def test_confirm_backtest_raising_recorded(aenv):
    aenv["bt_raise"] = RuntimeError("OOM")
    res = ps.confirm_and_apply(FakeConn(), cand(), dry_run=False, allow_live=False,
                               backtest=aenv["backtest"])
    assert res["decision"] == "error" and res["applied"] is False
    assert "OOM" in res["apply_reason"] and aenv["events"] == []
    assert not res.get("superseded")          # a deterministic error is not retried forever


def test_confirm_set_params_raising_rolls_back(aenv):
    aenv["set_raise"] = RuntimeError("db gone")
    res = ps.confirm_and_apply(FakeConn(), cand(), dry_run=False, allow_live=False,
                               backtest=aenv["backtest"])
    assert res["decision"] == "error" and res["applied"] is False
    c = aenv["cconn"]
    assert c.commits == 0 and c.rollbacks == 1 and c.closed and aenv["panel"] == []


def test_confirm_approved_without_allow_live_runs_nothing(aenv):
    aenv["registry"] = ("approved", False)
    res = ps.confirm_and_apply(FakeConn(), cand(), dry_run=False, allow_live=False,
                               backtest=aenv["backtest"])
    assert res["decision"] == "candidate" and res["apply_reason"] == "live_requires_explicit"
    assert aenv["bt"] == [] and res["applied"] is False


def test_confirm_approved_with_allow_live_applies(aenv):
    aenv["registry"] = ("approved", False)
    res = ps.confirm_and_apply(FakeConn(), cand(), dry_run=False, allow_live=True,
                               backtest=aenv["backtest"])
    assert res["applied"] is True


def test_confirm_stale_base_run_runs_nothing(aenv):
    aenv["primary"] = "99999999-9999-9999-9999-999999999999"
    res = ps.confirm_and_apply(FakeConn(), cand(), dry_run=False, allow_live=True,
                               backtest=aenv["backtest"])
    assert res["apply_reason"] == "stale_base_run" and aenv["bt"] == []
    assert res["decision"] == "confirm_rejected"


def test_confirm_dry_run_does_nothing(aenv):
    res = ps.confirm_and_apply(FakeConn(), cand(), dry_run=True, allow_live=True,
                               backtest=aenv["backtest"])
    assert res["apply_reason"] == "dry_run" and res["decision"] == "candidate"
    assert aenv["bt"] == [] and aenv["events"] == []


def test_confirm_window_interrupts(aenv):
    res = ps.confirm_and_apply(FakeConn(), cand(), dry_run=False, allow_live=True,
                               backtest=aenv["backtest"], window_hit=lambda lead: lead == 50)
    assert res["decision"] == "interrupted" and res["superseded"] is True
    assert aenv["bt"] == []


@pytest.mark.parametrize("dec", ["keep_defaults", "insufficient", "interrupted"])
def test_confirm_non_candidate_untouched_even_with_candidate_dict(aenv, dec):
    res = ps.confirm_and_apply(FakeConn(), cand(decision=dec), dry_run=False, allow_live=True,
                               backtest=aenv["backtest"])
    assert res["decision"] == dec and res["apply_reason"] == "not_candidate"
    assert aenv["bt"] == []


# ── record ─────────────────────────────────────────────────────────────────
def test_exit_record_param_stage_supersedes_only_param_rows():
    conn = FakeConn(results=[[], [(5,)]])
    assert es.record(conn, cand(decision="keep_defaults"), stage="param",
                     chosen={"x": 1}) == 5
    (up, up_p), (ins, ins_p) = conn.sql
    assert up.startswith("UPDATE strategy_mc_searches SET superseded = TRUE")
    assert "stage = %s" in up and "'exit'" not in up and "DELETE" not in up.upper()
    assert up_p == (SID, "param")
    assert ins_p[1] == "param" and ins_p[5].adapted == {"x": 1}


def test_exit_record_default_unchanged():
    r = cand()
    r.update({"candidate": {"stop_scale": 2.0, "target_scale": 1.5}})
    conn = FakeConn(results=[[], [(6,)]])
    es.record(conn, r)
    (up, up_p), (_, ins_p) = conn.sql
    assert "stage = 'exit'" in up and up_p == (SID,) and ins_p[1] == "exit"
    assert ins_p[5].adapted["stop_scale"] == 2.0


def test_param_record_payload():
    r = cand(decision="applied", applied=True, new_run_id="33333333-3333-3333-3333-333333333333",
             confirm_sharpe=0.7, apply_reason="confirm_better", n_variants=16, n_usable=14,
             fingerprint="fp", p_improve=0.95, p_reality=0.01, candidate_idx=4)
    conn = FakeConn(results=[[], [(8,)]])
    assert ps.record(conn, r) == 8
    (up, up_p), (_, v) = conn.sql
    assert up_p == (SID, "param")
    assert v[1] == "param" and v[6] == "applied" and v[7] == r["new_run_id"] and v[-1] is True
    ch = v[5].adapted
    assert ch["params"] == {"a": 9, "b": 0.3} and ch["defaults"] == {"a": 5, "b": 0.5}
    for k in ("defaults_sharpe", "candidate_sharpe", "p_improve", "p_reality", "confirm_sharpe",
              "n_variants", "n_usable", "fingerprint", "universe_cap", "end_date",
              "candidate_idx", "apply_reason"):
        assert k in ch, k
    assert conn.commits == 1


def test_param_record_interrupted_touches_no_other_row():
    conn = FakeConn(results=[[(9,)]])
    ps.record(conn, cand(decision="interrupted", superseded=True))
    assert len(conn.sql) == 1 and conn.sql[0][0].startswith("INSERT INTO strategy_mc_searches")
    assert conn.sql[0][1][-2] is True


# ── fix round 1 ────────────────────────────────────────────────────────────
def test_worker_stores_parity_and_status(worker, wenv, tmp_path, monkeypatch):
    monkeypatch.setattr(worker.series, "load_strategy_series",
                        lambda conn, sid, **kw: _ss("run-v", parity_ok=False, status="unsupported"))
    out = tmp_path / "v.npz"
    assert worker.run(SID, {"a": 1}, out) == 0
    s = ps.load_cached(out, {"a": 1})
    assert s["parity_ok"] is False and s["status"] == "unsupported"


def test_old_npz_without_engine_fields_is_a_miss(tmp_path):
    out = tmp_path / "old.npz"
    with open(out, "wb") as fh:
        np.savez(fh, dates=np.array(["2026-01-02"], dtype="datetime64[D]"),
                 returns=np.array([0.0]), n_trades=np.int64(50), sharpe=np.float64(0.1),
                 elapsed_s=np.float64(1.0), params_json=np.array(ps._canon({"a": 1})))
    assert ps.load_cached(out, {"a": 1}) is None


def test_cache_fingerprint_covers_code_and_head(monkeypatch, tmp_path, worker):
    a = ps.cache_fingerprint("sfp", {"code_sha": "c1", "head_sha": "h1"})
    assert a != ps.cache_fingerprint("sfp", {"code_sha": "c2", "head_sha": "h1"})
    assert a != ps.cache_fingerprint("sfp", {"code_sha": "c1", "head_sha": "h2"})
    assert a == ps.cache_fingerprint("sfp", {"code_sha": "c1", "head_sha": "h1"})
    calls = []
    ps.run_variants(_plan(fp=a), cache_dir=tmp_path, runner=_writer(worker, calls))
    b = ps.cache_fingerprint("sfp", {"code_sha": "c2", "head_sha": "h1"})
    ps.run_variants(_plan(fp=b), cache_dir=tmp_path, runner=_writer(worker, calls))
    assert calls == [1, 2, 3, 4] * 2


def test_plan_cache_fingerprint_and_pure_space_fp(penv, monkeypatch):
    p = ps.plan(FakeConn(), SID, n_variants=16, budget_mins=300)
    sp, _ = ps.parse_space(penv["cls"])
    assert p["fingerprint"] == ps.space_fingerprint(sp, penv["cls"]().default_parameters())
    assert p["cache_fingerprint"] == ps.cache_fingerprint(p["fingerprint"],
                                                          {"code_sha": "c1", "head_sha": "h1"})
    monkeypatch.setattr(ps, "code_identity", lambda sid: {"code_sha": "c9", "head_sha": "h1"})
    q = ps.plan(FakeConn(), SID, n_variants=16, budget_mins=300)
    assert q["fingerprint"] == p["fingerprint"] and q["cache_fingerprint"] != p["cache_fingerprint"]


def _series_writer(worker, per):
    """per(i_param_a) -> dict overrides (parity_ok/status/n_trades/engine_sharpe)."""
    def runner(plan, params, out_path, timeout_s=None):
        kw = dict(n_trades=50, sharpe=0.1, engine_sharpe=0.2, parity_ok=True, status=None)
        kw.update(per(params) or {})
        worker.write_npz(out_path, dates=["2026-01-02"], returns=[0.0], elapsed_s=900.0,
                         params=params, **kw)
        return True
    return runner


def _cap_select(monkeypatch, seen):
    def sel(variants, series, *, seed, n_bootstrap, n_reality, space, baseline_idx=0):
        seen.update(variants=variants, series=series, baseline_idx=baseline_idx)
        return {"decision": "keep_defaults", "reasons": ["defaults_are_best"],
                "candidate": None, "candidate_idx": None,
                "grid": [{"usable": s is not None} for s in series], "pbo": 0.5}
    monkeypatch.setattr(ps, "select", sel)


def test_search_defaults_unrepresentative_is_insufficient(penv, monkeypatch, tmp_path, worker):
    seen = {}
    _cap_select(monkeypatch, seen)
    p0 = ps.plan(FakeConn(), SID, n_variants=6, budget_mins=300)["variants"][0]
    runner = _series_writer(worker, lambda pr: {"parity_ok": False} if pr == p0 else None)
    res = ps.search_strategy(FakeConn(), SID, cfg={"cache_dir": tmp_path, "n_variants": 6},
                             runner=runner)
    assert res["decision"] == "insufficient" and "series_unrepresentative" in res["reasons"][0]
    assert seen == {} and not res.get("superseded")


def test_search_unsupported_defaults_is_insufficient(penv, monkeypatch, tmp_path, worker):
    seen = {}
    _cap_select(monkeypatch, seen)
    runner = _series_writer(worker, lambda pr: {"status": "unsupported"})
    res = ps.search_strategy(FakeConn(), SID, cfg={"cache_dir": tmp_path, "n_variants": 6},
                             runner=runner)
    assert res["decision"] == "insufficient" and seen == {}


def test_search_unrepresentative_variant_excluded(penv, monkeypatch, tmp_path, worker):
    seen = {}
    _cap_select(monkeypatch, seen)
    vs = ps.plan(FakeConn(), SID, n_variants=7, budget_mins=300)["variants"]
    runner = _series_writer(worker, lambda pr: {"parity_ok": False} if pr == vs[3] else None)
    res = ps.search_strategy(FakeConn(), SID, cfg={"cache_dir": tmp_path, "n_variants": 7},
                             runner=runner)
    assert seen["series"][3] is None
    assert all(seen["series"][i] is not None for i in (0, 1, 2, 4, 5, 6))
    assert any(r.startswith("excluded_unrepresentative=[3]") for r in res["reasons"])
    assert res["variant_sharpes_engine"][3] == 0.2      # still recorded


def test_search_engine_sharpes_carried(penv, monkeypatch, tmp_path, worker):
    vs = ps.plan(FakeConn(), SID, n_variants=6, budget_mins=300)["variants"]

    def sel(variants, series, **kw):
        return {"decision": "candidate", "reasons": [], "candidate": variants[2],
                "candidate_idx": 2, "grid": [{"usable": True}] * 6, "pbo": 0.1,
                "defaults_sharpe": 0.4, "candidate_sharpe": 0.9}
    monkeypatch.setattr(ps, "select", sel)
    eng = {ps.variant_key(v): 0.3 + i / 10 for i, v in enumerate(vs)}
    runner = _series_writer(worker, lambda pr: {"engine_sharpe": eng[ps.variant_key(pr)]})
    res = ps.search_strategy(FakeConn(), SID, cfg={"cache_dir": tmp_path, "n_variants": 6},
                             runner=runner)
    assert res["defaults_engine_sharpe"] == pytest.approx(0.3)
    assert res["candidate_engine_sharpe"] == pytest.approx(0.5)


def test_confirm_not_reproducible(aenv):
    aenv["metrics"] = {"sharpe": 0.8, "total_trades": 200}       # candidate variant 0.72
    res = ps.confirm_and_apply(FakeConn(), cand(), dry_run=False, allow_live=False,
                               backtest=aenv["backtest"])
    assert res["decision"] == "confirm_rejected"
    assert res["apply_reason"] == "confirm_not_reproducible"
    assert res["confirm_vs_variant_delta"] == pytest.approx(0.08)
    assert aenv["cconn"].commits == 0 and aenv["cconn"].rollbacks >= 1
    assert not [e for e in aenv["events"] if not isinstance(e, str)]


def test_confirm_uses_engine_sharpes_not_rebuilt(aenv):
    # rebuilt defaults_sharpe would allow it (0.7 − 0.3), the engine one does not (0.7 − 0.65)
    aenv["metrics"] = {"sharpe": 0.7, "total_trades": 200}
    res = ps.confirm_and_apply(FakeConn(), cand(defaults_sharpe=0.3, defaults_engine_sharpe=0.65),
                               dry_run=False, allow_live=False, backtest=aenv["backtest"])
    assert res["apply_reason"] == "confirm_not_better" and res["applied"] is False


def test_confirm_missing_engine_sharpe_refused(aenv):
    res = ps.confirm_and_apply(FakeConn(), cand(defaults_engine_sharpe=None), dry_run=False,
                               allow_live=False, backtest=aenv["backtest"])
    assert res["apply_reason"] == "no_defaults_engine_sharpe" and aenv["bt"] == []


def test_confirm_notes_and_chosen_carry_base_end_date(aenv):
    res = ps.confirm_and_apply(FakeConn(), cand(), dry_run=False, allow_live=False,
                               backtest=aenv["backtest"])
    assert res["applied"] and res["base_end_date"] == "2026-11-30"
    note_sql = [p for q, p in aenv["cconn"].sql if q.startswith("UPDATE strategy_backtest_runs")]
    assert "base_end_date 2026-11-30" in note_sql[0][0]
    sp = [e for e in aenv["events"] if not isinstance(e, str) and e[0] == "set_params"][0]
    assert "base_end_date 2026-11-30" in sp[3]["reason"]
    conn = FakeConn(results=[[], [(1,)]])
    ps.record(conn, res)
    ch = conn.sql[1][1][5].adapted
    assert ch["base_end_date"] == "2026-11-30" and ch["confirm_vs_variant_delta"] is not None
    assert ch["defaults_engine_sharpe"] == 0.5 and ch["candidate_engine_sharpe"] == 0.72


def test_confirm_connection_lock_timeout(monkeypatch):
    import psycopg2
    from backtest import unified_backtest as ub
    seen = {}

    def connect(uri, **kw):
        seen.update(kw)
        return FakeConn()
    monkeypatch.setenv("POSTGRES_URI", "postgresql://fake/none")
    monkeypatch.setattr(psycopg2, "connect", connect)
    monkeypatch.setattr(ub, "run_backtest", lambda sid, **kw: ("r", {"sharpe": 1.0}))
    c, rid, m = ps._confirm_backtest(SID, strategy_params={"a": 1})
    assert "lock_timeout=30000" in seen["options"] and rid == "r"


def test_worker_connection_options(worker, monkeypatch):
    import psycopg2
    seen = {}
    monkeypatch.setenv("POSTGRES_URI", "postgresql://fake/none")
    monkeypatch.setattr(psycopg2, "connect", lambda uri, **kw: seen.update(kw) or FakeConn())
    worker._connect()
    assert "lock_timeout=30000" in seen["options"]
    assert "idle_in_transaction_session_timeout=600000" in seen["options"]


def test_run_variants_deadline_needs_one_run_left(worker, tmp_path, monkeypatch):
    import time
    calls = []
    now = time.monotonic()
    with pytest.raises(ps.SearchInterrupted) as ei:        # 10 min left < 15 min per run
        ps.run_variants(_plan(), cache_dir=tmp_path, runner=_writer(worker, calls),
                        deadline=now + 600)
    assert ei.value.reason == "deadline" and calls == [] and ei.value.series == []


def _clock(monkeypatch, step_s):
    """time.monotonic advancing step_s per runner call."""
    import time
    t = {"now": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: t["now"])
    return t


def test_search_budget_truncated_selects_on_finished(penv, monkeypatch, tmp_path, worker):
    seen = {}
    _cap_select(monkeypatch, seen)
    t = _clock(monkeypatch, 0)
    base = _series_writer(worker, lambda pr: None)

    def runner(plan, params, out_path, timeout_s=None):
        t["now"] += 15 * 60                                   # one estimated run each
        return base(plan, params, out_path)
    # 16 planned, deadline = start + 100 min ⇒ 6 variants fit (6 × 15 = 90, 10 min left < 15)
    res = ps.search_strategy(FakeConn(), SID, cfg={"cache_dir": tmp_path, "n_variants": 16,
                                                   "budget_mins": 300,
                                                   "deadline": 1000.0 + 100 * 60},
                             runner=runner)
    assert len(seen["variants"]) == 6 and len(seen["series"]) == 6
    assert res["n_variants"] == 6 and res["decision"] == "keep_defaults"
    assert res["reasons"][0].startswith("budget_truncated after 6 of 16")
    assert not res.get("superseded")


def test_search_budget_truncated_too_few_is_insufficient_budget(penv, monkeypatch, tmp_path,
                                                                 worker):
    seen = {}
    _cap_select(monkeypatch, seen)
    t = _clock(monkeypatch, 0)
    base = _series_writer(worker, lambda pr: None)

    def runner(plan, params, out_path, timeout_s=None):
        t["now"] += 15 * 60
        return base(plan, params, out_path)
    res = ps.search_strategy(FakeConn(), SID, cfg={"cache_dir": tmp_path, "n_variants": 16,
                                                   "budget_mins": 300,
                                                   "deadline": 1000.0 + 50 * 60},
                             runner=runner)
    assert res["decision"] == "insufficient_budget" and seen == {}
    assert "budget_truncated after 3" in res["reasons"][0]
    assert res["superseded"] is True          # variants cached: the backlog retries it


def test_search_default_deadline_is_budget(penv, monkeypatch, tmp_path):
    import time
    seen = {}

    def rv(plan, *, cache_dir, runner, window_hit, deadline):
        seen["deadline"] = deadline
        raise ps.SearchInterrupted("window", 0, [])
    monkeypatch.setattr(ps, "run_variants", rv)
    t0 = time.monotonic()
    res = ps.search_strategy(FakeConn(), SID, cfg={"cache_dir": tmp_path, "budget_mins": 120})
    assert res["decision"] == "interrupted" and res["superseded"] is True
    assert t0 + 120 * 60 - 5 <= seen["deadline"] <= time.monotonic() + 120 * 60


# ── fix round 2 ────────────────────────────────────────────────────────────
def test_code_identity_content_hashes(monkeypatch, tmp_path):
    from backtest import unified_backtest as ub
    f = tmp_path / "S_ZZT1.py"
    monkeypatch.setattr(ub, "find_strategy_file", lambda sid: str(f))
    f.write_text("X = 1\n")
    a = ps.code_identity(SID)
    assert set(a) == {"strategy", *ps.CODE_FILES} and "head_sha" not in a
    f.write_text("X = 2\n")
    b = ps.code_identity(SID)
    f.write_text("X = 1\n")
    c = ps.code_identity(SID)
    assert a["strategy"] != b["strategy"] and a == c
    fa, fb, fc = (ps.cache_fingerprint("sfp", x) for x in (a, b, c))
    assert fa != fb and fa == fc
    p = dict(_plan(fp=fa))
    assert ps.cache_path(p, {"a": 1}, tmp_path) != ps.cache_path(dict(p, cache_fingerprint=fb),
                                                                 {"a": 1}, tmp_path)


def test_code_identity_unreadable_raises(monkeypatch, tmp_path):
    from backtest import unified_backtest as ub
    monkeypatch.setattr(ub, "find_strategy_file", lambda sid: str(tmp_path / "missing.py"))
    with pytest.raises(OSError):
        ps.code_identity(SID)
    monkeypatch.setattr(ub, "find_strategy_file", lambda sid: None)
    with pytest.raises(FileNotFoundError):
        ps.code_identity(SID)


def test_code_identity_engine_file_change_changes_key(monkeypatch, tmp_path):
    from backtest import unified_backtest as ub
    f = tmp_path / "S_ZZT1.py"
    f.write_text("X = 1\n")
    monkeypatch.setattr(ub, "find_strategy_file", lambda sid: str(f))
    for rel in ps.CODE_FILES:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("engine v1\n")
    monkeypatch.setattr(ps, "_repo_root", lambda: tmp_path)
    a = ps.code_identity(SID)
    (tmp_path / "src/montecarlo/series.py").write_text("engine v2\n")
    assert ps.cache_fingerprint("sfp", a) != ps.cache_fingerprint("sfp", ps.code_identity(SID))
    (tmp_path / "scripts/mc_param_variant.py").unlink()
    with pytest.raises(OSError):
        ps.code_identity(SID)


def test_plan_stage_insufficient_budget_not_superseded(penv, tmp_path):
    res = ps.search_strategy(FakeConn(), SID, cfg={"cache_dir": tmp_path, "n_variants": 16,
                                                   "budget_mins": 60})
    assert res["decision"] == "insufficient_budget" and not res.get("superseded")
    assert not any("budget_truncated" in r for r in res["reasons"])


def test_search_none_defaults_engine_sharpe_is_insufficient(penv, monkeypatch, tmp_path, worker):
    seen = {}
    _cap_select(monkeypatch, seen)
    p0 = ps.plan(FakeConn(), SID, n_variants=6, budget_mins=300)["variants"][0]
    runner = _series_writer(worker, lambda pr: {"engine_sharpe": float("nan")} if pr == p0
                            else None)
    res = ps.search_strategy(FakeConn(), SID, cfg={"cache_dir": tmp_path, "n_variants": 6},
                             runner=runner)
    assert res["decision"] == "insufficient" and res["reasons"] == ["no_defaults_engine_sharpe"]
    assert seen == {}


@pytest.mark.parametrize("cand_eng", [None, float("nan")])
def test_confirm_none_or_nan_candidate_engine_refused(aenv, cand_eng):
    res = ps.confirm_and_apply(FakeConn(), cand(candidate_engine_sharpe=cand_eng), dry_run=False,
                               allow_live=False, backtest=aenv["backtest"])
    assert res["apply_reason"] == "no_candidate_engine_sharpe" and aenv["bt"] == []


@pytest.mark.parametrize("sh", [None, float("nan")])
def test_confirm_none_or_nan_confirm_sharpe_refused(aenv, sh):
    aenv["metrics"] = {"sharpe": sh, "total_trades": 200}
    res = ps.confirm_and_apply(FakeConn(), cand(), dry_run=False, allow_live=False,
                               backtest=aenv["backtest"])
    assert res["apply_reason"] == "no_confirm_sharpe" and res["applied"] is False
    assert aenv["cconn"].commits == 0 and aenv["cconn"].rollbacks >= 1
    assert not [e for e in aenv["events"] if not isinstance(e, str)]


# real select on synthetic series: index bookkeeping with None columns / truncation
@pytest.fixture
def real_select_env(penv, monkeypatch):
    from backtest import risk_free
    monkeypatch.setenv("OPENCLAW_RF_SOURCE", "const")
    risk_free.clear_cache()
    penv["cls"] = _cls(space={"a": (1, 40)}, defaults={"a": 3})
    yield penv
    risk_free.clear_cache()


def _planted_writer(worker, excluded_a=None):
    """mean daily return peaks around a=30 (broad plateau); engine_sharpe
    encodes the variant (a / 1000) so the bookkeeping is checkable."""
    import pandas as pd
    dates = pd.bdate_range("2019-01-01", periods=1500)

    def runner(plan, params, out_path, timeout_s=None):
        a = int(params["a"])
        rng = np.random.default_rng(1000 + a)
        mu = 0.0025 * np.exp(-((a - 30) / 8.0) ** 2)
        r = mu + 0.006 * rng.standard_normal(len(dates))
        worker.write_npz(out_path, dates=list(dates), returns=r, n_trades=400, sharpe=None,
                         elapsed_s=900.0, params=params, engine_sharpe=a / 1000.0,
                         parity_ok=(a != excluded_a), status=None)
        return True
    return runner


def test_real_select_candidate_index_with_excluded_variant_before_it(real_select_env, tmp_path,
                                                                    worker):
    vs = ps.plan(FakeConn(), SID, n_variants=16, budget_mins=300)["variants"]
    ex = vs[1]["a"]
    res = ps.search_strategy(FakeConn(), SID,
                             cfg={"cache_dir": tmp_path, "n_variants": 16, "n_bootstrap": 300,
                                  "n_reality": 300},
                             runner=_planted_writer(worker, excluded_a=ex))
    assert any(r.startswith("excluded_unrepresentative=[1]") for r in res["reasons"])
    assert res["grid"][1]["usable"] is False
    ci = res["candidate_idx"]
    assert ci is not None and ci > 1
    assert res["candidate"] == vs[ci]
    assert res["candidate_engine_sharpe"] == pytest.approx(vs[ci]["a"] / 1000.0)
    assert res["defaults_engine_sharpe"] == pytest.approx(0.003)
    assert abs(vs[ci]["a"] - 30) <= 10                 # on the planted plateau


def test_real_select_candidate_after_truncation(real_select_env, tmp_path, worker, monkeypatch):
    import time
    t = {"now": 5000.0}
    monkeypatch.setattr(time, "monotonic", lambda: t["now"])
    base = _planted_writer(worker)

    def runner(plan, params, out_path, timeout_s=None):
        t["now"] += 15 * 60
        return base(plan, params, out_path)
    vs = ps.plan(FakeConn(), SID, n_variants=16, budget_mins=300)["variants"]
    res = ps.search_strategy(FakeConn(), SID,
                             cfg={"cache_dir": tmp_path, "n_variants": 16, "n_bootstrap": 300,
                                  "n_reality": 300, "deadline": 5000.0 + 160 * 60},
                             runner=runner)
    assert res["n_variants"] == 10 and len(res["grid"]) == 10
    assert any("budget_truncated" in r for r in res["reasons"])
    ci = res["candidate_idx"]
    assert ci is not None and ci < 10 and res["candidate"] == vs[ci]
    assert res["candidate_engine_sharpe"] == pytest.approx(vs[ci]["a"] / 1000.0)


# ── F1: revert ─────────────────────────────────────────────────────────────
@pytest.fixture
def renv(aenv, monkeypatch):
    aenv["row"] = {"strategy_id": SID, "params": {"a": 9}, "n_trials": 16}
    aenv["pr"] = {"run_id": BASE, "total_sharpe": 0.8, "end_date": "2026-11-30",
                  "start_date": "2016-04-11",
                  "config": {"universe_bound_source": "cap", "universe_bound_tier": "tier_liquid"}}
    monkeypatch.setattr(tuned_params, "load_row", lambda cur, sid: aenv["row"])
    monkeypatch.setattr(ps, "_primary_run", lambda conn, sid: aenv["pr"])
    return aenv


def test_revert_no_row_runs_nothing(renv):
    for row in (None, {"strategy_id": SID, "params": {}}):
        renv["row"] = row
        res = ps.revert(FakeConn(), SID, actor="operator:t", backtest=renv["backtest"])
        assert res["decision"] == "no_tuned_row"
    assert renv["bt"] == [] and not any(e[0] == "set_params" for e in renv["events"]
                                        if not isinstance(e, str))


def test_revert_defaults_backtest_then_empty_row_same_txn(renv):
    res = ps.revert(FakeConn(), SID, actor="operator:t", backtest=renv["backtest"])
    assert res["decision"] == "reverted" and res["applied"] and res["new_run_id"] == "new-run"
    sid, kw = renv["bt"][0]
    assert kw == {"strategy_params": {}, "universe_cap": "tier_liquid",
                  "end_date": "2026-11-30", "start_date": "2016-04-11"}
    sp = [e for e in renv["events"] if not isinstance(e, str) and e[0] == "set_params"][0]
    assert sp[2] == {} and sp[3]["actor"] == "operator:t" and sp[3]["reason"] == "revert"
    assert sp[3]["run_id"] == "new-run" and sp[3]["base_run_id"] == BASE
    ev = [e if isinstance(e, str) else e[0] for e in renv["events"]]
    assert ev.index("set_params") < ev.index("commit")
    assert renv["cconn"].closed and res["params_before"] == {"a": 9}
    assert renv["panel"] == [SID]


def test_revert_set_params_none_passes_no_params(renv, monkeypatch):
    seen = []
    monkeypatch.setattr(tuned_params, "set_params",
                        lambda cur, sid, params, **kw: seen.append(params) or {})
    ps.revert(FakeConn(), SID, actor="operator:t", backtest=renv["backtest"])
    assert seen == [None]


def test_revert_backtest_failure_rolls_back(renv):
    renv["bt_raise"] = RuntimeError("boom")
    res = ps.revert(FakeConn(), SID, actor="operator:t", backtest=renv["backtest"])
    assert res["decision"] == "error" and res["superseded"] and not res["applied"]


def test_revert_window_interrupts_before_backtest(renv):
    res = ps.revert(FakeConn(), SID, actor="operator:t", backtest=renv["backtest"],
                    window_hit=lambda lead: True)
    assert res["decision"] == "interrupted" and res["superseded"] and renv["bt"] == []


# ── F2: incumbent-aware plan / search / apply ──────────────────────────────
def test_plan_seed_is_strategy_and_space_not_base_run(penv):
    p1 = ps.plan(FakeConn(), SID, n_variants=16, budget_mins=300)
    penv["primary"] = dict(penv["primary"], run_id="22222222-2222-2222-2222-222222222222")
    p2 = ps.plan(FakeConn(), SID, n_variants=16, budget_mins=300)
    assert p1["variants"] == p2["variants"] and p1["baseline"] == "defaults"
    assert p1["baseline_idx"] == 0 and p1["incumbent"] is None


def test_plan_incumbent_is_variant_1_and_baseline(penv):
    p0 = ps.plan(FakeConn(), SID, n_variants=16, budget_mins=300)
    penv["tuned_row"] = {"params": {"a": 12, "zz_not_in_space": 1}, "n_trials": 16}
    p = ps.plan(FakeConn(), SID, n_variants=16, budget_mins=300)
    assert p["baseline"] == "incumbent" and p["baseline_idx"] == 1
    assert p["variants"][0] == {"a": 5, "b": 0.5}
    assert p["variants"][1] == {"a": 12, "b": 0.5} == p["incumbent"]
    assert len(p["variants"]) == 16 and p["variants"][2:] == p0["variants"][1:15]


def test_plan_incumbent_dedup_of_a_drawn_variant(penv):
    p0 = ps.plan(FakeConn(), SID, n_variants=16, budget_mins=300)
    penv["tuned_row"] = {"params": dict(p0["variants"][4])}
    p = ps.plan(FakeConn(), SID, n_variants=16, budget_mins=300)
    keys = [ps.variant_key(v) for v in p["variants"]]
    assert len(set(keys)) == len(keys) == 16 and p["variants"][1] == p0["variants"][4]


def test_plan_incumbent_equal_to_defaults_is_baseline_0(penv):
    penv["tuned_row"] = {"params": {"a": 5}}
    p = ps.plan(FakeConn(), SID, n_variants=16, budget_mins=300)
    assert p["baseline"] == "incumbent" and p["baseline_idx"] == 0


def test_plan_empty_tuned_row_is_defaults(penv):
    penv["tuned_row"] = {"params": {}}
    p = ps.plan(FakeConn(), SID, n_variants=16, budget_mins=300)
    assert p["baseline"] == "defaults" and p["baseline_idx"] == 0


def test_search_passes_incumbent_baseline(penv, monkeypatch, tmp_path, worker):
    penv["tuned_row"] = {"params": {"a": 12}}
    seen = {}
    _cap_select(monkeypatch, seen)
    res = ps.search_strategy(FakeConn(), SID, cfg={"cache_dir": tmp_path, "n_variants": 6,
                                                   "budget_mins": 300},
                             runner=_writer_any(worker))
    assert seen["baseline_idx"] == 1 and seen["variants"][1] == {"a": 12, "b": 0.5}
    assert res["baseline"] == "incumbent" and res["baseline_idx"] == 1
    assert "baseline_engine_sharpe" in res


def test_confirm_accept_against_incumbent_engine(aenv):
    r = cand(baseline="incumbent", baseline_idx=1, candidate_idx=3, baseline_engine_sharpe=0.65,
             n_variants=16)
    res = ps.confirm_and_apply(FakeConn(), r, dry_run=False, allow_live=False,
                               backtest=aenv["backtest"])
    assert res["decision"] == "confirm_rejected" and res["apply_reason"] == "confirm_not_better"
    r = cand(baseline="incumbent", baseline_idx=1, candidate_idx=3, baseline_engine_sharpe=0.55,
             n_variants=16)
    res = ps.confirm_and_apply(FakeConn(), r, dry_run=False, allow_live=False,
                               backtest=aenv["backtest"])
    assert res["decision"] == "applied" and res["reverted_to_defaults"] is False
    sp = [e for e in aenv["events"] if not isinstance(e, str) and e[0] == "set_params"][-1]
    assert sp[2] == {"a": 9, "b": 0.3} and sp[3]["n_trials"] == 16


def test_confirm_defaults_winning_empties_row(aenv, monkeypatch):
    seen = []
    monkeypatch.setattr(tuned_params, "set_params",
                        lambda cur, sid, params, **kw: seen.append((params, kw)) or {"before": {"a": 9}})
    r = cand(baseline="incumbent", baseline_idx=1, candidate_idx=0,
             candidate={"a": 5, "b": 0.5}, baseline_engine_sharpe=0.55, n_variants=12)
    res = ps.confirm_and_apply(FakeConn(), r, dry_run=False, allow_live=False,
                               backtest=aenv["backtest"])
    assert res["decision"] == "applied" and res["reverted_to_defaults"] is True
    assert aenv["bt"][-1][1]["strategy_params"] == {}
    assert seen[0][0] is None and seen[0][1]["n_trials"] == 12


# ── F4: provenance on the row ──────────────────────────────────────────────
def test_confirm_stores_code_sha_and_space_fingerprint(aenv):
    r = cand(code_identity={"strategy": "sha-strat", "src/x.py": "o"}, fingerprint="fp-space",
             n_variants=16)
    res = ps.confirm_and_apply(FakeConn(), r, dry_run=False, allow_live=False,
                               backtest=aenv["backtest"])
    assert res["decision"] == "applied"
    sp = [e for e in aenv["events"] if not isinstance(e, str) and e[0] == "set_params"][-1]
    assert sp[3]["code_sha"] == "sha-strat" and sp[3]["space_fingerprint"] == "fp-space"


# ── F6: budget re-estimate, failure markers, double truncation ─────────────
def _timed_writer(worker, calls, elapsed):
    def runner(plan, params, out_path, timeout_s=None):
        calls.append(params["a"])
        worker.write_npz(out_path, dates=["2026-01-02"], returns=[0.0], n_trades=50, sharpe=0.1,
                         elapsed_s=elapsed, params=params, engine_sharpe=0.2, parity_ok=True)
        return True
    return runner


def test_reestimate_after_variant0_trims_keeps_order(worker, tmp_path):
    calls = []
    p = dict(_plan(n=10), budget_mins=100, est_minutes_per_run=5.0)
    res = ps.run_variants(p, cache_dir=tmp_path, runner=_timed_writer(worker, calls, 25 * 60))
    assert calls == [1, 2, 3, 4] and len(res) == 4 and p["variants"] == [{"a": i} for i in range(1, 5)]
    assert p["est_minutes_per_run"] == 25.0 and p["retrimmed"] and p["n_planned"] == 4


def test_reestimate_uses_cached_variant0_and_never_drops_baseline(worker, tmp_path):
    calls = []
    p = dict(_plan(n=6), budget_mins=10, baseline_idx=1)
    ps.run_variants(dict(p, variants=p["variants"][:1]), cache_dir=tmp_path,
                    runner=_timed_writer(worker, calls, 60 * 60))
    calls.clear()
    res = ps.run_variants(p, cache_dir=tmp_path, runner=_timed_writer(worker, calls, 60))
    assert len(res) == 2 and calls == [2]                # v0 cached (60 min) ⇒ keep v0 + baseline


def test_reestimate_faster_never_grows_list(worker, tmp_path):
    calls = []
    p = dict(_plan(n=4), budget_mins=300)
    ps.run_variants(p, cache_dir=tmp_path, runner=_timed_writer(worker, calls, 30))
    assert calls == [1, 2, 3, 4] and not p.get("retrimmed")


def test_search_retrimmed_below_min_is_insufficient_budget(penv, tmp_path, worker):
    calls = []
    res = ps.search_strategy(FakeConn(), SID, cfg={"cache_dir": tmp_path, "n_variants": 16,
                                                   "budget_mins": 100},
                             runner=_timed_writer(worker, calls, 40 * 60))
    assert res["decision"] == "insufficient_budget" and not res.get("superseded")
    assert "re-estimated after variant 0" in res["reasons"][-1] and len(calls) == 2


def test_failed_variant_marker_and_no_third_attempt(worker, tmp_path):
    calls = []
    p = _plan(n=3)
    for _ in range(3):
        res = ps.run_variants(p, cache_dir=tmp_path, runner=_writer(worker, calls, fail={2}))
        assert res[1] is None
    assert calls.count(2) == 2 and calls.count(1) == 1 and calls.count(3) == 1
    m = ps._fail_marker(ps.cache_path(p, {"a": 2}, tmp_path))
    assert ps._read_json(m)["attempts"] == 2


def test_failed_once_then_success_clears_marker(worker, tmp_path):
    calls = []
    p = _plan(n=2)
    ps.run_variants(p, cache_dir=tmp_path, runner=_writer(worker, calls, fail={2}))
    m = ps._fail_marker(ps.cache_path(p, {"a": 2}, tmp_path))
    assert m.exists()
    res = ps.run_variants(p, cache_dir=tmp_path, runner=_writer(worker, calls))
    assert res[1] is not None and not m.exists()


def test_second_truncation_same_cache_dir_is_terminal(penv, monkeypatch, tmp_path, worker):
    t = _clock(monkeypatch, 0)
    base = _series_writer(worker, lambda pr: None)

    def runner(plan, params, out_path, timeout_s=None):
        t["now"] += 15 * 60
        return base(plan, params, out_path)
    cfg = {"cache_dir": tmp_path, "n_variants": 16, "budget_mins": 300}
    r1 = ps.search_strategy(FakeConn(), SID, cfg=dict(cfg, deadline=t["now"] + 40 * 60),
                            runner=runner)
    assert r1["decision"] == "insufficient_budget" and r1["superseded"] is True
    r2 = ps.search_strategy(FakeConn(), SID, cfg=dict(cfg, deadline=t["now"] + 40 * 60),
                            runner=runner)
    assert r2["decision"] == "insufficient" and not r2.get("superseded")
    assert "budget_exhausted_twice" in r2["reasons"]
    assert any("budget_truncated" in r for r in r2["reasons"])      # the CLI batch still stops


# ── F7: races and guards at apply ──────────────────────────────────────────
def _sp_events(aenv):
    return [e for e in aenv["events"] if not isinstance(e, str) and e[0] == "set_params"]


def test_apply_registry_approved_since_search_stays_candidate(aenv, monkeypatch):
    seen = []
    monkeypatch.setattr(ps, "_registry_status_for_share",
                        lambda c, sid: seen.append(c) or "approved")
    res = ps.confirm_and_apply(FakeConn(), cand(), dry_run=False, allow_live=False,
                               backtest=aenv["backtest"])
    assert res["decision"] == "candidate" and res["apply_reason"] == "live_requires_explicit"
    assert seen == [aenv["cconn"]] and _sp_events(aenv) == []
    assert aenv["cconn"].rollbacks >= 1 and aenv["cconn"].commits == 0


def test_apply_for_share_sql_on_apply_connection(aenv):
    ps.confirm_and_apply(FakeConn(), cand(), dry_run=False, allow_live=False,
                         backtest=aenv["backtest"])
    q = [x for x, _ in aenv["cconn"].sql]
    i_reg = next(i for i, x in enumerate(q) if "FROM strategy_registry" in x)
    assert q[i_reg].endswith("FOR SHARE")
    assert any("primary_window AND run_id <>" in x for x in q)


def test_apply_primary_moved_since_search_is_stale(aenv, monkeypatch):
    seq = [BASE, "33333333-3333-3333-3333-333333333333"]
    monkeypatch.setattr(gate, "_primary_run_id", lambda conn, sid: seq.pop(0))
    res = ps.confirm_and_apply(FakeConn(), cand(), dry_run=False, allow_live=False,
                               backtest=aenv["backtest"])
    assert res["decision"] == "confirm_rejected" and res["apply_reason"] == "stale_base_run"
    assert _sp_events(aenv) == [] and aenv["cconn"].commits == 0


def test_apply_other_primary_on_apply_conn_is_stale(aenv, monkeypatch):
    monkeypatch.setattr(ps, "_other_primary_on", lambda c, sid, run_id: ["x"])
    res = ps.confirm_and_apply(FakeConn(), cand(), dry_run=False, allow_live=False,
                               backtest=aenv["backtest"])
    assert res["apply_reason"] == "stale_base_run" and _sp_events(aenv) == []


def test_truncated_selection_is_review_only(aenv):
    r = cand(reasons=["budget_truncated after 7 of 16 variant(s)"])
    res = ps.confirm_and_apply(FakeConn(), r, dry_run=False, allow_live=True,
                               backtest=aenv["backtest"])
    assert res["decision"] == "candidate" and res["apply_reason"] == "truncated_review_only"
    assert aenv["bt"] == []


def test_apply_actor_written_to_row_and_audit(aenv):
    res = ps.confirm_and_apply(FakeConn(), cand(), dry_run=False, allow_live=True,
                               backtest=aenv["backtest"], actor="operator:t")
    assert _sp_events(aenv)[0][3]["actor"] == "mc_param_search:operator:t"
    assert res["actor"] == "mc_param_search:operator:t"


def test_confirm_passes_start_date(aenv):
    ps.confirm_and_apply(FakeConn(), cand(start_date="2016-04-11"), dry_run=False,
                         allow_live=False, backtest=aenv["backtest"])
    assert aenv["bt"][0][1]["start_date"] == "2016-04-11"


def test_variant_cmd_start_date():
    argv, _, _ = ps.variant_cmd(dict(_plan(), start_date="2016-04-11"), {"a": 1}, "/x/v.npz",
                                scope=False)
    assert argv[argv.index("--start-date") + 1] == "2016-04-11"
    argv, _, _ = ps.variant_cmd(_plan(), {"a": 1}, "/x/v.npz", scope=False)
    assert "--start-date" not in argv


def test_worker_passes_start_date(worker, wenv, tmp_path):
    assert worker.main(["--strategy", SID, "--params", '{"a": 1}', "--out",
                        str(tmp_path / "v.npz"), "--start-date", "2016-04-11"]) == 0
    kw = [c for c in wenv["calls"] if c[0] == "run_backtest"][0][2]
    assert kw["start_date"] == "2016-04-11"
    worker.main(["--strategy", SID, "--params", '{"a": 1}', "--out", str(tmp_path / "w.npz")])
    kw = [c for c in wenv["calls"] if c[0] == "run_backtest"][-1][2]
    assert "start_date" not in kw


def test_search_variant0_must_reproduce_base_run(penv, monkeypatch, tmp_path, worker):
    monkeypatch.setattr(ps, "BASE_REPRO_TOL", 0.05)
    seen = {}
    _cap_select(monkeypatch, seen)
    penv["primary"] = dict(penv["primary"], total_sharpe=0.8)
    res = ps.search_strategy(FakeConn(), SID, cfg={"cache_dir": tmp_path, "n_variants": 6,
                                                   "budget_mins": 300},
                             runner=_series_writer(worker, lambda pr: None))   # engine 0.2
    assert res["decision"] == "insufficient" and "base_not_reproduced" in res["reasons"][-1]
    assert seen == {}
    penv["primary"] = dict(penv["primary"], total_sharpe=0.23)
    res = ps.search_strategy(FakeConn(), SID, cfg={"cache_dir": tmp_path, "n_variants": 6,
                                                   "budget_mins": 300},
                             runner=_series_writer(worker, lambda pr: None))
    assert res["decision"] == "keep_defaults" and seen


def test_search_with_incumbent_skips_base_reproduction(penv, monkeypatch, tmp_path, worker):
    monkeypatch.setattr(ps, "BASE_REPRO_TOL", 0.05)
    penv["tuned_row"] = {"params": {"a": 12}}
    seen = {}
    _cap_select(monkeypatch, seen)
    res = ps.search_strategy(FakeConn(), SID, cfg={"cache_dir": tmp_path, "n_variants": 6,
                                                   "budget_mins": 300},
                             runner=_series_writer(worker, lambda pr: None))
    assert res["decision"] == "keep_defaults" and seen


# ── F5 follow-up: oom_score_adj from the worker; busy wait before the window ─
def test_worker_marks_itself_oom_victim(worker, tmp_path):
    f = tmp_path / "oom_score_adj"
    f.write_text("0")
    assert worker._real_mark_oom_victim(str(f)) is True and f.read_text() == "1000"
    assert worker._real_mark_oom_victim(str(tmp_path / "nope" / "x")) is False


def test_worker_main_calls_mark(worker, wenv, tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(worker, "_mark_oom_victim", lambda *a, **k: seen.append(1) or True)
    worker.main(["--strategy", SID, "--params", '{"a": 1}', "--out", str(tmp_path / "v.npz")])
    assert seen == [1]


def test_scope_probe_uses_the_variant_properties(monkeypatch):
    import os
    seen = []
    monkeypatch.setattr(ps, "_SCOPE_OK", None)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(subprocess, "run", lambda argv, **k: seen.append(argv) or
                        types.SimpleNamespace(returncode=0))
    assert ps._scope_available() is True
    assert seen[0][:3] == ["systemd-run", "--scope", "--quiet"]
    assert seen[0][3:-1] == ps._scope_props("64M") and seen[0][-1] == "/bin/true"
    monkeypatch.setattr(ps, "_SCOPE_OK", None)


def test_busy_wait_happens_before_the_window_check(worker, tmp_path, monkeypatch):
    order = []
    monkeypatch.setattr(ps, "wait_until_idle", lambda: order.append("idle") or [])
    ps.run_variants(_plan(n=1), cache_dir=tmp_path, runner=_writer(worker, []),
                    window_hit=lambda lead: order.append("window") or False)
    assert order == ["idle", "window"]


def test_confirm_and_revert_wait_before_the_window(aenv, renv, monkeypatch):
    order = []
    monkeypatch.setattr(ps, "wait_until_idle", lambda: order.append("idle") or [])
    ps.confirm_and_apply(FakeConn(), cand(), dry_run=False, allow_live=False,
                         backtest=aenv["backtest"],
                         window_hit=lambda lead: order.append("window") or False)
    assert order == ["idle", "window"]
    order.clear()
    ps.revert(FakeConn(), SID, actor="operator:t", backtest=renv["backtest"],
              window_hit=lambda lead: order.append("window") or False)
    assert order == ["idle", "window"]
