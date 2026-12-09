"""tuned_params_consistency: tuned rows vs PARAM_SPACE, primary run and code.
Fake rows and a fake inspector only — no DB, no class load."""
from src.system_checks.checks import tuned_params_consistency as chk
from src.system_checks.types import Status

SPACE = {"n": ("int", 1, 6), "p": ("float", 0.8, 0.98), "m": ("choice", ["a", "b"])}


def _insp(space=SPACE, sha="sha1", err=None):
    return lambda sid: (space, sha, err)


def _row(params, cfg_params=None, code_sha="sha1", run="r1"):
    cfg = {"strategy_params": cfg_params if cfg_params is not None else params,
           "strategy_params_source": "explicit"}
    return ("S_ZZA", params, code_sha, run, cfg)


def test_pass_no_rows():
    st, d = chk.evaluate([], _insp())
    assert st is Status.PASS and d == "no tuned rows"


def test_pass_consistent():
    st, d = chk.evaluate([_row({"n": 3, "p": 0.9, "m": "b"})], _insp())
    assert st is Status.PASS and "1/1" in d


def test_fail_key_not_in_space():
    st, d = chk.evaluate([_row({"zz": 1})], _insp())
    assert st is Status.FAIL and "outside PARAM_SPACE: zz" in d


def test_fail_value_out_of_bounds_or_choices():
    for p in ({"n": 9}, {"p": 0.5}, {"m": "q"}, {"n": 2.5}, {"n": True}):
        st, d = chk.evaluate([_row(p)], _insp())
        assert st is Status.FAIL, p


def test_fail_primary_run_differs():
    st, d = chk.evaluate([_row({"n": 3}, cfg_params={"n": 4})], _insp())
    assert st is Status.FAIL and "not run on the tuned parameters" in d
    st, _ = chk.evaluate([("S_ZZA", {"n": 3}, "sha1", "r1", {})], _insp())
    assert st is Status.FAIL
    st, _ = chk.evaluate([("S_ZZA", {"n": 3}, "sha1", None, None)], _insp())
    assert st is Status.FAIL


def test_primary_run_extra_keys_ignored_and_json_string_config():
    import json
    row = ("S_ZZA", '{"n": 3}', "sha1", "r1",
           json.dumps({"strategy_params": {"n": 3.0, "p": 0.9}}))
    st, _ = chk.evaluate([row], _insp())
    assert st is Status.PASS


def test_warn_code_changed():
    st, d = chk.evaluate([_row({"n": 3}, code_sha="old")], _insp(sha="new"))
    assert st is Status.WARN and "S_ZZA" in d
    st, _ = chk.evaluate([_row({"n": 3}, code_sha=None)], _insp(sha="new"))
    assert st is Status.PASS


def test_fail_when_class_or_space_unloadable():
    st, d = chk.evaluate([_row({"n": 3})], _insp(space=None, sha=None, err="no implementation file"))
    assert st is Status.FAIL and "no implementation file" in d


def test_check_skips_when_db_unreadable(monkeypatch):
    def boom():
        raise RuntimeError("no db")
    monkeypatch.setattr(chk, "_query", boom)
    st, _ = chk._tuned_params_consistency()
    assert st is Status.SKIP


def test_check_uses_query_and_registered(monkeypatch):
    monkeypatch.setattr(chk, "_query", lambda: [])
    st, d = chk._tuned_params_consistency()
    assert st is Status.PASS and d == "no tuned rows"
    from src.system_checks import checks  # noqa: F401
    import src.system_checks.checks as pkg
    assert "tuned_params_consistency" in open(pkg.__file__).read()
