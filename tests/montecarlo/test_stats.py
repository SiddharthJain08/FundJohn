import numpy as np

from montecarlo import exit_search, stats


def test_bh_basic():
    p = np.array([0.001, 0.008, 0.039, 0.041, 0.6])
    qv, crit = stats.benjamini_hochberg(p, 0.10)
    assert np.all(qv[:4] <= 0.10)
    assert qv[4] > 0.10
    assert crit == 0.041


def test_bh_none_significant():
    qv, crit = stats.benjamini_hochberg(np.ones(6), 0.10)
    assert crit == 0.0
    assert np.all(qv == 1.0)


def test_bh_nan_passthrough_and_order():
    p = np.array([0.6, np.nan, 0.001, 0.041, 0.008, 0.039])
    qv, crit = stats.benjamini_hochberg(p, 0.10)
    assert np.isnan(qv[1])
    assert crit == 0.041
    assert qv[2] <= 0.10 and qv[4] <= 0.10 and qv[0] > 0.10
    assert np.isclose(qv[2], 0.001 * 5 / 1)


def test_q_against_critical():
    assert stats.q_against_critical(0.03, 0.05, 0.10) == 0.10
    assert stats.q_against_critical(0.05, 0.05, 0.10) == 0.10
    assert stats.q_against_critical(0.06, 0.05, 0.10) == 1.0
    assert stats.q_against_critical(0.001, 0.0, 0.10) == 1.0


def test_dsr_single_trial_high_and_deflated_lower():
    d1 = stats.deflated_sharpe(2.0, 1000, 0.0, 3.0, 1, 0.0)
    d2 = stats.deflated_sharpe(2.0, 1000, 0.0, 3.0, 350, 1.0)
    assert 0.95 < d1 <= 1.0
    assert 0.0 <= d2 < d1


def test_politis_white_noise_returns_floor():
    x = np.random.default_rng(1).standard_normal(2000)
    assert stats.politis_white_block(x) == 5


def test_politis_white_ar1_larger():
    rng = np.random.default_rng(2)
    e = rng.standard_normal(2000)
    x = np.zeros(2000)
    for i in range(1, 2000):
        x[i] = 0.8 * x[i - 1] + e[i]
    assert stats.politis_white_block(x) > 5


def test_politis_white_short_series_floor():
    assert stats.politis_white_block(np.arange(5.0)) == 5


# Generic CSCV calibration width — deliberately NOT tied to the exit grid:
# these tests check cscv_pbo on noise, and a different width redraws the noise.
K = 36


def _noise(seed=0, days=1500, k=K):
    return np.random.default_rng(seed).normal(0, 0.01, (days, k))


def test_cscv_noise_pbo_near_half():
    r = stats.cscv_pbo(_noise(), np.zeros(1500))
    assert r["n_splits"] == 252
    assert 0.30 <= r["pbo"] <= 0.70
    assert r["oos_rank"].shape == (252, K)
    assert np.all((r["oos_rank"] > 0) & (r["oos_rank"] < 1))


def test_cscv_real_edge_low_pbo():
    M = _noise() * 0.5  # 50 bp daily noise so +8 bp/day is a real edge
    M[:, 7] += 0.0008
    r = stats.cscv_pbo(M, np.zeros(1500))
    assert r["pbo"] < 0.10
    assert int(np.argmax(np.median(r["oos_rank"], axis=0))) == 7


def test_cscv_all_nan_column_never_best():
    M = _noise()
    M[:, 3] = np.nan
    r = stats.cscv_pbo(M, np.zeros(1500))
    assert not np.any(r["is_best"] == 3)


def test_cscv_skips_split_with_unrankable_oos_half():
    M = _noise()
    M[750:, :] = np.nan            # blocks 5..9 empty: OOS-all-(-inf) split must not count
    r = stats.cscv_pbo(M, np.zeros(1500))
    assert r["n_splits"] == 250    # IS = 5..9 (old rule) and IS = 0..4 (new rule) skipped
    assert r["oos_rank"].shape == (250, K)


def test_cscv_rankdata_imported_once():
    import inspect
    assert "import" not in inspect.getsource(stats.cscv_pbo).split("for comb in", 1)[1]
    assert stats.rankdata is not None


def test_plateau_spike_below_broad_plateau():
    shape = exit_search.GRID_SHAPE
    mr = np.full(shape, 0.3)
    mr[1, 1] = 0.95
    mr[3:6, 3:6] = 0.85
    s = stats.plateau_scores(mr.ravel(), shape).reshape(shape)
    assert s[4, 4] > s[1, 1]


def test_plateau_corner_mean():
    shape = exit_search.GRID_SHAPE
    mr = np.arange(shape[0] * shape[1], dtype=float).reshape(shape)
    s = stats.plateau_scores(mr.ravel(), shape).reshape(shape)
    assert np.isclose(s[0, 0], (0 + 1 + shape[1]) / 3)
