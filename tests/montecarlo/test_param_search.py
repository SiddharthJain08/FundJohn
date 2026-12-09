"""Stage 3 param search core on synthetic series (no DB, no backtests)."""
import numpy as np
import pandas as pd
import pytest

from backtest import risk_free
from montecarlo import param_search as ps


@pytest.fixture(autouse=True)
def _const_rf(monkeypatch):
    monkeypatch.setenv("OPENCLAW_RF_SOURCE", "const")
    risk_free.clear_cache()
    yield
    risk_free.clear_cache()


def _cls(space, defaults):
    class S:
        PARAM_SPACE = space

        def default_parameters(self):
            return dict(defaults)
    return S


def test_parse_space_ok_and_typing():
    c = _cls({"a": (1, 10), "b": (0.1, 0.9), "c": ["x", "y"], "d": (1.0, 5.0)},
             {"a": 3, "b": 0.5, "c": "x", "d": 2})
    sp, pr = ps.parse_space(c)
    assert pr == []
    assert sp["a"] == ("int", 1, 10) and sp["b"] == ("float", 0.1, 0.9)
    assert sp["c"] == ("choice", ["x", "y"]) and sp["d"][0] == "float"


def test_parse_space_int_bounds_float_default_is_float():
    sp, pr = ps.parse_space(_cls({"a": (1, 10)}, {"a": 2.5}))
    assert pr == [] and sp["a"][0] == "float"


@pytest.mark.parametrize("space,defaults,reason", [
    (None, {"a": 1}, "no_param_space"),
    ([1, 2], {"a": 1}, "not_a_dict"),
    ({"z": (1, 2)}, {"a": 1}, "unknown_key:z"),
    ({"a": (5, 5)}, {"a": 5}, "bad_bounds:a"),
    ({"a": (9, 1)}, {"a": 5}, "bad_bounds:a"),
    ({"a": ("x", "y")}, {"a": 5}, "bad_bounds:a"),
    ({"a": (True, 5)}, {"a": 3}, "bad_bounds:a"),
    ({"a": []}, {"a": 5}, "empty_choices:a"),
    ({"a": (1, 4)}, {"a": 9}, "default_outside:a"),
    ({"a": (1, 4)}, {"a": True}, "default_outside:a"),
    ({"a": ["x", "y"]}, {"a": "q"}, "default_outside:a"),
])
def test_parse_space_problems(space, defaults, reason):
    sp, pr = ps.parse_space(_cls(space, defaults))
    assert reason in pr


def test_parse_space_missing_attribute():
    class S:
        def default_parameters(self):
            return {}
    assert ps.parse_space(S) == ({}, ["no_param_space"])


SPACE = {"a": ("int", 1, 20), "b": ("float", 0.0, 1.0), "c": ("choice", ["x", "y", "z"])}
DEF = {"a": 5, "b": 0.5, "c": "y", "extra": 1}


def test_draw_variants_properties():
    v = ps.draw_variants(SPACE, DEF, 16, 7)
    assert v[0] == {"a": 5, "b": 0.5, "c": "y"}
    assert v == ps.draw_variants(SPACE, DEF, 16, 7)
    assert v != ps.draw_variants(SPACE, DEF, 16, 8)
    assert len(v) == 16 and len({ps.variant_key(x) for x in v}) == 16
    for p in v:
        assert isinstance(p["a"], int) and 1 <= p["a"] <= 20
        assert 0.0 <= p["b"] <= 1.0 and p["c"] in "xyz"


def test_draw_variants_small_space():
    v = ps.draw_variants({"c": ("choice", ["x", "y", "z"])}, {"c": "x"}, 16, 1)
    assert len(v) == 3 and v[0] == {"c": "x"}
    v = ps.draw_variants({"a": ("int", 1, 3)}, {"a": 2}, 16, 1)
    assert len(v) <= 3


def test_keys_stable():
    assert ps.variant_key({"a": np.int64(3), "b": np.float64(0.1 + 0.2)}) == \
        ps.variant_key({"b": 0.3, "a": 3})
    assert ps.space_fingerprint(SPACE, DEF) == ps.space_fingerprint(dict(SPACE), dict(DEF))
    assert ps.space_fingerprint(SPACE, DEF) != ps.space_fingerprint(SPACE, {**DEF, "a": 6})


def _ser(r, start="2020-01-01", n_trades=100):
    d = pd.bdate_range(start, periods=len(r))
    return {"dates": list(d), "returns": np.asarray(r, float), "n_trades": n_trades, "sharpe": 0.0}


def test_build_matrix():
    s0 = _ser([0.01, 0.0, 0.02], "2020-01-01")
    s1 = _ser([0.5, 0.5], "2020-01-02")
    s2 = _ser([0.1] * 3, n_trades=ps.MIN_VARIANT_TRADES - 1)
    b = ps.build_matrix([s0, None, s1, s2])
    M = b["M"]
    assert M.shape == (3, 4) and list(b["dates"]) == sorted(b["dates"])
    assert np.isnan(M[:, 1]).all() and np.isnan(M[:, 3]).all()
    assert np.isnan(M[0, 2]) and M[1, 0] == 0.0 and M[2, 2] == 0.5
    assert M[1, 2] == 0.5


def _line(n, rng, means, T=1500, sd=0.01):
    return [_ser(rng.normal(m, sd, T)) for m in means]


def _vars(n):
    return [{"a": i / (n - 1)} for i in range(n)]


def test_select_noise_never_candidate():
    for seed in range(20):
        rng = np.random.default_rng(seed)
        ser = _line(16, rng, [0.0] * 16)
        r = ps.select(_vars(16), ser, seed=seed, n_bootstrap=400, n_reality=300)
        assert r["decision"] != "candidate", seed


def test_select_planted_plateau_candidate():
    rng = np.random.default_rng(3)
    means = [0.0] * 10
    means[5], means[4], means[6] = 0.002, 0.0015, 0.0015
    vs = _vars(10)
    vs = [vs[0]] + vs[1:]  # variant 0 is the defaults (a=0)
    r = ps.select(vs, _line(10, rng, means), seed=1, n_bootstrap=800, n_reality=500)
    assert r["decision"] == "candidate", r["reasons"]
    assert r["candidate_idx"] == 5 and r["candidate"] == vs[5]
    assert r["pbo"] < ps.PBO_MAX and r["p_improve"] >= ps.P_IMPROVE_MIN
    assert r["p_reality"] <= ps.P_REALITY_MAX
    assert len(r["grid"]) == 10 and all(g["usable"] for g in r["grid"])


def test_select_defaults_unusable():
    rng = np.random.default_rng(0)
    ser = _line(8, rng, [0.0] * 8)
    ser[0] = None
    r = ps.select(_vars(8), ser, seed=1, n_bootstrap=100, n_reality=100)
    assert r["decision"] == "insufficient" and "defaults_unusable" in r["reasons"]


def test_select_too_few_variants():
    rng = np.random.default_rng(0)
    ser = _line(8, rng, [0.0] * 8)
    for i in (5, 6, 7):
        ser[i] = None
    r = ps.select(_vars(8), ser, seed=1, n_bootstrap=100, n_reality=100)
    assert r["decision"] == "insufficient" and r["reasons"] == ["too_few_variants"]


def test_select_plateau_beats_lone_spike():
    rng = np.random.default_rng(11)
    means = [0.0] * 14
    means[3] = 0.0022                       # lone spike, neighbours flat
    for i in (9, 10, 11):
        means[i] = 0.0018                   # broad plateau
    vs = _vars(14)
    r = ps.select(vs, _line(14, rng, means), seed=2, n_bootstrap=400, n_reality=300)
    assert r["candidate_idx"] == 10


def test_select_defaults_best_keeps_defaults():
    rng = np.random.default_rng(5)
    means = [0.002, 0.0015] + [0.0] * 8
    r = ps.select(_vars(10), _line(10, rng, means), seed=2, n_bootstrap=100, n_reality=100)
    assert r["decision"] == "keep_defaults" and r["reasons"] == ["defaults_are_best"]
    assert r["candidate_idx"] is None


# ── F2: incumbent-aware selection ──────────────────────────────────────────
def test_select_incumbent_best_is_kept():
    rng = np.random.default_rng(3)
    means = [0.0] * 10
    means[5], means[4], means[6] = 0.002, 0.0015, 0.0015
    r = ps.select(_vars(10), _line(10, rng, means), seed=1, n_bootstrap=400, n_reality=300,
                  baseline_idx=5)
    assert r["decision"] == "keep_defaults" and r["reasons"] == ["incumbent_is_best"]
    assert r["baseline_idx"] == 5 and r["candidate_idx"] is None


def test_select_defaults_can_win_against_incumbent():
    rng = np.random.default_rng(3)
    means = [0.0] * 10
    means[0], means[1], means[2] = 0.0022, 0.0018, 0.0018
    vs = [{"a": 0.0}] + [{"a": 0.3 + 0.7 * i / 8} for i in range(9)]
    r = ps.select(vs, _line(10, rng, means), seed=1, n_bootstrap=800, n_reality=500,
                  baseline_idx=7)
    assert r["candidate_idx"] == 0, r
    assert r["decision"] == "candidate", r["reasons"]


def test_select_judges_against_the_baseline_column(monkeypatch):
    seen = {}
    real = ps.paired_bootstrap

    def spy(d1, r1, d2, r2, **kw):
        seen["bench"] = np.asarray(r2)
        return real(d1, r1, d2, r2, **kw)
    monkeypatch.setattr(ps, "paired_bootstrap", spy)
    rng = np.random.default_rng(3)
    means = [0.0] * 10
    means[5], means[4], means[6] = 0.002, 0.0015, 0.0015
    ser = _line(10, rng, means)
    r = ps.select(_vars(10), ser, seed=1, n_bootstrap=200, n_reality=200, baseline_idx=8)
    assert r["candidate_idx"] == 5
    assert np.allclose(seen["bench"], ser[8]["returns"])


def test_select_incumbent_unusable_is_insufficient():
    rng = np.random.default_rng(0)
    ser = _line(8, rng, [0.0] * 8)
    ser[1] = None
    r = ps.select(_vars(8), ser, seed=1, n_bootstrap=100, n_reality=100, baseline_idx=1)
    assert r["decision"] == "insufficient" and r["reasons"] == ["incumbent_unusable"]
    assert all(g["median_oos_rank"] is None for g in r["grid"])


# ── F8: parked minors ──────────────────────────────────────────────────────
@pytest.mark.parametrize("n", [-1, 0, 1])
def test_draw_variants_n_le_1_is_defaults_only(n):
    assert ps.draw_variants(SPACE, DEF, n, 7) == [{k: DEF[k] for k in sorted(SPACE)}]


def test_parse_space_bool_choices_for_numeric_default_rejected():
    sp, pr = ps.parse_space(_cls({"a": [True, False]}, {"a": 1}))
    assert pr == ["bad_choices:a"] and sp == {}
    sp, pr = ps.parse_space(_cls({"a": [1, 2]}, {"a": 1}))
    assert pr == [] and sp["a"] == ("choice", [1, 2])


def test_select_unusable_column_before_the_candidate():
    rng = np.random.default_rng(3)
    means = [0.0] * 11
    means[6], means[5], means[7] = 0.002, 0.0015, 0.0015
    ser = _line(11, rng, means)
    ser[2] = None                                   # unusable column BEFORE the winner
    vs = _vars(11)
    r = ps.select(vs, ser, seed=1, n_bootstrap=800, n_reality=500)
    assert r["candidate_idx"] == 6 and r["candidate"] == vs[6]
    assert r["grid"][2]["usable"] is False and r["grid"][2]["score"] is None
    assert r["decision"] == "candidate", r["reasons"]


def test_select_noise_mostly_keeps_defaults():
    keep = 0
    for seed in range(20):
        rng = np.random.default_rng(seed)
        r = ps.select(_vars(16), _line(16, rng, [0.0] * 16), seed=seed, n_bootstrap=400,
                      n_reality=300)
        assert r["decision"] in ("keep_defaults", "insufficient"), seed
        keep += r["decision"] == "keep_defaults"
    assert keep >= 18
