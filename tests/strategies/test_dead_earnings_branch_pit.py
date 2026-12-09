"""aux_data['earnings'] is supplied by NO loader today (engine.py
_AUX_LAZY_GATED_KINDS note); these two strategies still read it. 2026-12-09:
the branch is point-in-time guarded (reports dated strictly before the bar
only) so it is safe if ever wired. Synthetic frames only."""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / 'src'))

from strategies.implementations.s_price_earnings_momentum_drift import PriceEarningsMomentumDrift  # noqa: E402
from strategies.implementations.S_reversal_momentum_transition_earnings import (  # noqa: E402
    ReversalMomentumTransitionEarnings)

ASOF = pd.Timestamp('2026-03-12')


def _earn(last_date, last_actual):
    return pd.DataFrame({
        'ticker': ['ZZA'] * 3,
        'date': ['2025-09-10', '2025-12-10', last_date],
        'eps_actual': [1.0, 1.2, last_actual],
        'eps_estimate': [1.0, 1.0, 1.0],
    })


def test_compute_sue_ignores_reports_dated_on_or_after_the_bar():
    s = PriceEarningsMomentumDrift()
    past = s._compute_sue(_earn('2026-03-11', 3.0), ['ZZA'], asof=ASOF)
    same_day = s._compute_sue(_earn('2026-03-12', 3.0), ['ZZA'], asof=ASOF)
    future = s._compute_sue(_earn('2026-06-10', 3.0), ['ZZA'], asof=ASOF)
    assert past['ZZA'] > 1.0                               # the 03-11 surprise is used
    # with the same-day/future report hidden only 2 past reports remain: last surprise 0.2
    assert same_day['ZZA'] == future['ZZA']
    assert same_day['ZZA'] < past['ZZA']


def test_compute_sue_orders_by_report_date_not_row_order():
    s = PriceEarningsMomentumDrift()
    df = _earn('2026-03-11', 3.0)
    assert s._compute_sue(df.iloc[::-1], ['ZZA'], asof=ASOF)['ZZA'] == \
        s._compute_sue(df, ['ZZA'], asof=ASOF)['ZZA']


def test_compute_sue_without_asof_or_date_column_is_empty():
    s = PriceEarningsMomentumDrift()
    assert s._compute_sue(_earn('2026-03-11', 3.0), ['ZZA']).empty
    assert s._compute_sue(_earn('2026-03-11', 3.0).drop(columns=['date']), ['ZZA'], asof=ASOF).empty


def _panel(n=520, k=30):
    idx = pd.bdate_range(end=ASOF, periods=n)
    rng = np.random.default_rng(1)
    return pd.DataFrame({f'ZZ{i:02d}': 50 * np.exp(np.cumsum(rng.normal(0, 0.02, n))) for i in range(k)},
                        index=idx)


def _sig(strategy, panel, earnings):
    out = strategy.generate_signals(panel, {'state': 'LOW_VOL'}, list(panel.columns),
                                    aux_data={'earnings': earnings} if earnings is not None else {})
    return sorted((s.ticker, s.direction) for s in out)


def test_reversal_attenuation_ignores_announcements_dated_on_the_bar():
    s = ReversalMomentumTransitionEarnings()
    p = _panel()
    base = _sig(s, p, None)
    assert base
    picked = [t for t, _ in base]
    on_bar = pd.DataFrame({'ticker': picked, 'date': [str(ASOF.date())] * len(picked)})
    day_before = pd.DataFrame({'ticker': picked, 'date': ['2026-03-11'] * len(picked)})
    before = on_bar.copy()
    assert _sig(s, p, on_bar) == base                     # same-day report: not yet known
    assert on_bar.equals(before)                          # caller's frame not mutated
    assert _sig(s, p, day_before) != base                 # yesterday's report attenuates
