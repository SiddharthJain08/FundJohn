"""Live twin of the event-timing rule (2026-12-09): engine.load_aux_data's
insider / financials cut and sentiment_aux — identical to the backtest loader
(tests/strategies/test_event_sameday_lag.py). Synthetic frames only; the
engine helpers are pure (no DB, no master file — earnings is stubbed)."""
from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from execution import engine
from execution.sentiment_aux import build_sentiment_aux
from strategies import aux_data_loader as adl

KEY = 'OPENCLAW_EVENT_SAMEDAY_VISIBLE'
AS_OF = pd.Timestamp('2026-05-05')


def test_insider_rows_dated_today_are_dropped(monkeypatch):
    monkeypatch.delenv(KEY, raising=False)
    ins = pd.DataFrame({'ticker': ['ZZA', 'ZZA', 'ZZA', 'ZZA'],
                        'date': ['2026-05-04', '2026-05-05', '2026-05-06', 'garbage']})
    assert engine._event_lag_rows(ins, AS_OF)['date'].tolist() == ['2026-05-04']
    monkeypatch.setenv(KEY, '1')
    assert len(engine._event_lag_rows(ins, AS_OF)) == 4          # kill switch = untouched


FIN = pd.DataFrame({
    'ticker': ['ZZA', 'ZZA', 'ZZB'], 'period': ['2025Q4', '2026Q1', '2026Q1'],
    'date': ['2025-12-31', '2026-03-31', '2026-03-31'], 'roe': [1.0, 1.4, 0.2],
})
EARN = pd.DataFrame({'ticker': ['ZZA', 'ZZA'],
                     'date': pd.to_datetime(['2026-02-03', '2026-05-05'])})


@pytest.fixture
def earn(monkeypatch):
    monkeypatch.setattr(adl, '_EARNINGS_DF', EARN)


def test_financials_reported_today_hidden_until_tomorrow(earn, monkeypatch):
    monkeypatch.setenv('OPENCLAW_FINANCIALS_PIT', '1')
    monkeypatch.delenv(KEY, raising=False)
    out = engine._event_lag_financials(FIN, AS_OF)
    assert out[['ticker', 'period']].values.tolist() == [['ZZA', '2025Q4']]
    assert list(out.columns) == list(FIN.columns)                # original rows, no helper cols
    nxt = engine._event_lag_financials(FIN, AS_OF + pd.Timedelta(days=1))
    assert sorted(nxt['period'][nxt['ticker'] == 'ZZA']) == ['2025Q4', '2026Q1']
    # same answer as the backtest twin for the same frames
    bt = adl.financials_visible(adl.attach_available_at(FIN, EARN), AS_OF, pit=True)
    assert sorted(map(tuple, bt[['ticker', 'period']].values)) == \
        sorted(map(tuple, out[['ticker', 'period']].values))


def test_financials_kill_switch_and_legacy(earn, monkeypatch):
    monkeypatch.setenv('OPENCLAW_FINANCIALS_PIT', '1')
    monkeypatch.setenv(KEY, '1')
    assert engine._event_lag_financials(FIN, AS_OF) is FIN
    monkeypatch.delenv(KEY, raising=False)
    monkeypatch.delenv('OPENCLAW_FINANCIALS_PIT', raising=False)
    out = engine._event_lag_financials(FIN, pd.Timestamp('2026-03-31'))
    assert out['period'].tolist() == ['2025Q4']                  # period end strictly before


def _row(d, mean):
    return {'ticker': 'ZZA', 'date': d, 'alpaca_news_count_24h': 3, 'alpaca_news_mean_score': mean,
            'alpaca_news_finbert_pos': 1, 'alpaca_news_finbert_neu': 1, 'alpaca_news_finbert_neg': 1}


def test_sentiment_same_day_row_not_served(monkeypatch):
    monkeypatch.delenv(KEY, raising=False)
    rows = [_row(date(2026, 5, 4), 0.1), _row(date(2026, 5, 5), 0.9)]
    assert build_sentiment_aux(rows, as_of=date(2026, 5, 5))['ZZA']['news_mean_score'] == 0.1
    assert build_sentiment_aux(rows, as_of=date(2026, 5, 6))['ZZA']['news_mean_score'] == 0.9
    monkeypatch.setenv(KEY, '1')
    assert build_sentiment_aux(rows, as_of=date(2026, 5, 5))['ZZA']['news_mean_score'] == 0.9
    assert build_sentiment_aux(rows, as_of=date(2026, 5, 5),
                               sameday_visible=False)['ZZA']['news_mean_score'] == 0.1
