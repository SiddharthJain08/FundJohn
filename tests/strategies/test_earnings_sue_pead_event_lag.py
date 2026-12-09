"""S_earnings_sue_pead entry timing (2026-12-09 look-ahead fix): an event
dated D is acted on at the first equity bar strictly AFTER D, exactly once.
Synthetic panel + a temp earnings parquet — never reads data/master."""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / 'src'))

from strategies.implementations import S_earnings_sue_pead as mod  # noqa: E402

TICKERS = [f'ZZ{c}' for c in 'ABCDEFGHIJKLMN']


def _panel(end='2026-03-20', n=60, drop=()):
    idx = pd.bdate_range(end=end, periods=n)
    idx = idx[~idx.isin(pd.to_datetime(list(drop)))]
    rng = np.random.default_rng(0)
    data = {t: 50 * np.exp(np.cumsum(rng.normal(0, 0.01, len(idx)))) for t in TICKERS}
    return pd.DataFrame(data, index=idx)


def _install(monkeypatch, tmp_path, rows):
    """rows: (ticker, date, eps_actual, eps_estimated). Goes through the real
    _load_earnings (NaN actuals are dropped there, as in production)."""
    p = tmp_path / 'earnings.parquet'
    pd.DataFrame(rows, columns=['ticker', 'date', 'eps_actual', 'eps_estimated']).to_parquet(p, index=False)
    monkeypatch.setattr(mod, 'EARNINGS_PARQUET', str(p))
    monkeypatch.setattr(mod, '_EARNINGS_CACHE', None)


def _fire(panel, day):
    """Tickers signalled on bar `day` (the panel a bar-`day` compute sees)."""
    sub = panel.loc[:pd.Timestamp(day)]
    assert sub.index[-1] == pd.Timestamp(day), f'{day} is not a bar'
    out = mod.EarningsSuePead().generate_signals(sub, {'state': 'LOW_VOL'}, TICKERS)
    return sorted(s.ticker for s in out)


def test_event_does_not_fire_on_its_own_date_and_fires_once_next_bar(monkeypatch, tmp_path):
    _install(monkeypatch, tmp_path, [('ZZA', '2026-03-11', 1.5, 1.0)])      # Wednesday, after close
    p = _panel()
    assert _fire(p, '2026-03-10') == []
    assert _fire(p, '2026-03-11') == []          # D: not public at the 15:00 ET compute
    assert _fire(p, '2026-03-12') == ['ZZA']     # D+1: actual on file -> fires (live and backtest)
    assert _fire(p, '2026-03-13') == []
    assert _fire(p, '2026-03-16') == []


def test_signal_enters_at_the_firing_bar_close_and_keeps_direction(monkeypatch, tmp_path):
    _install(monkeypatch, tmp_path, [('ZZA', '2026-03-11', 1.5, 1.0), ('ZZB', '2026-03-11', 0.5, 1.0)])
    p = _panel()
    sub = p.loc[:'2026-03-12']
    out = {s.ticker: s for s in mod.EarningsSuePead().generate_signals(sub, {'state': 'LOW_VOL'}, TICKERS)}
    assert out['ZZA'].direction == 'LONG' and out['ZZB'].direction == 'SHORT'
    assert out['ZZA'].entry_price == pytest.approx(float(sub['ZZA'].iloc[-1]))
    assert out['ZZA'].signal_params['sue'] == 0.5


def test_friday_and_weekend_events_fire_monday(monkeypatch, tmp_path):
    _install(monkeypatch, tmp_path, [('ZZA', '2026-03-13', 1.5, 1.0),       # Friday
                                     ('ZZB', '2026-03-14', 1.5, 1.0),       # Saturday
                                     ('ZZC', '2026-03-15', 1.5, 1.0)])      # Sunday
    p = _panel()
    assert _fire(p, '2026-03-13') == []
    assert _fire(p, '2026-03-16') == ['ZZA', 'ZZB', 'ZZC']
    assert _fire(p, '2026-03-17') == []


def test_event_before_a_market_holiday_fires_on_the_next_session(monkeypatch, tmp_path):
    _install(monkeypatch, tmp_path, [('ZZA', '2026-03-13', 1.5, 1.0)])
    p = _panel(drop=['2026-03-16'])              # Monday closed
    assert _fire(p, '2026-03-13') == []
    assert _fire(p, '2026-03-17') == ['ZZA']
    assert _fire(p, '2026-03-18') == []


def test_every_calendar_date_fires_exactly_once(monkeypatch, tmp_path):
    days = pd.date_range('2026-03-02', '2026-03-15')          # 14 consecutive calendar days
    _install(monkeypatch, tmp_path, [(t, str(d.date()), 1.5, 1.0) for t, d in zip(TICKERS, days)])
    p = _panel()
    fired: list = []
    for bar in p.index[p.index >= '2026-02-25']:
        fired += _fire(p, bar)
    assert sorted(fired) == TICKERS                            # none skipped, none twice


def test_actual_missing_on_the_first_bar_never_fires_later(monkeypatch, tmp_path):
    """Chosen rule (same live and backtest): the event's only chance is the
    first bar after D. Live at 15:00 ET on D+1 with no eps_actual on file ->
    no signal; when the actual is stamped later the window has moved on."""
    p = _panel()
    _install(monkeypatch, tmp_path, [('ZZA', '2026-03-11', np.nan, 1.0)])   # file as of D+1 15:00 ET
    assert _fire(p, '2026-03-12') == []
    _install(monkeypatch, tmp_path, [('ZZA', '2026-03-11', 1.5, 1.0)])      # stamped late
    assert _fire(p, '2026-03-13') == []
    assert _fire(p, '2026-03-16') == []
