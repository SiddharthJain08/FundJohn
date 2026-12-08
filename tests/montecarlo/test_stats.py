import numpy as np

from montecarlo import stats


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
