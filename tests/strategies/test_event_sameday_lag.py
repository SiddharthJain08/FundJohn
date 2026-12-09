"""Event-timing look-ahead fix (2026-12-09): insider filings, financial
statements and news sentiment dated D are visible on the first bar strictly
AFTER D; OPENCLAW_EVENT_SAMEDAY_VISIBLE=1 restores the old same-day rule.
Synthetic temp files only — never reads data/master or the DB."""
from __future__ import annotations

import pandas as pd
import pytest

from strategies import aux_data_loader as adl

KEY = 'OPENCLAW_EVENT_SAMEDAY_VISIBLE'


# ── insider ─────────────────────────────────────────────────────────────────
@pytest.fixture
def insider(monkeypatch, tmp_path):
    df = pd.DataFrame({
        'ticker': ['ZZA', 'ZZA', 'ZZB'],
        'date': ['2026-03-04', '2026-03-06', '2026-03-06'],      # Wed, Fri, Fri
        'transaction_type': ['P-Purchase'] * 3,
        'insider_name': ['a', 'b', 'c'],
        'net_value': [1e5, 2e5, 3e5],
        'shares': [10.0, 20.0, 30.0],
    })
    p = tmp_path / 'insider.parquet'
    df.to_parquet(p, index=False)
    monkeypatch.setattr(adl, 'INSIDER_PATH', p)
    monkeypatch.setattr(adl, '_INSIDER_DATE_INDEX', None)
    monkeypatch.setattr(adl, '_INSIDER_BY_DATE', None)
    adl._insider_slice.cache_clear()
    adl._insider_long_slice.cache_clear()
    yield
    adl._insider_slice.cache_clear()
    adl._insider_long_slice.cache_clear()


def _names(slice_):
    return sorted(t['reportingName'] for txns in slice_.values() for t in txns)


@pytest.mark.parametrize('fn', ['_insider_slice', '_insider_long_slice'])
def test_insider_filing_not_visible_on_its_own_date(insider, monkeypatch, fn):
    monkeypatch.delenv(KEY, raising=False)
    f = getattr(adl, fn)
    assert _names(f('2026-03-06')) == ['a']              # Friday filings hidden on Friday
    assert _names(f('2026-03-09')) == ['a', 'b', 'c']    # … visible Monday
    assert _names(f('2026-03-04')) == []


@pytest.mark.parametrize('fn', ['_insider_slice', '_insider_long_slice'])
def test_insider_kill_switch_restores_same_day(insider, monkeypatch, fn):
    monkeypatch.setenv(KEY, '1')
    assert _names(getattr(adl, fn)('2026-03-06')) == ['a', 'b', 'c']


# ── financials ──────────────────────────────────────────────────────────────
FIN = pd.DataFrame({
    'ticker': ['ZZA'], 'period': ['2026Q1'], 'date': ['2026-03-31'],
    'roe': [1.40], 'total_assets': [3.6e11],
})
EARN = pd.DataFrame({'ticker': ['ZZA'], 'date': ['2026-05-05']})


@pytest.fixture
def fin(monkeypatch, tmp_path):
    fp, ep = tmp_path / 'financials.parquet', tmp_path / 'earnings.parquet'
    FIN.to_parquet(fp, index=False)
    EARN.to_parquet(ep, index=False)
    monkeypatch.setattr(adl, 'FINANCIALS_PATH', fp)
    monkeypatch.setattr(adl, 'EARNINGS_PATH', ep)
    adl._reset_financials_caches()
    yield
    adl._reset_financials_caches()


def test_statement_not_visible_on_its_report_date(fin, monkeypatch):
    monkeypatch.setenv('OPENCLAW_FINANCIALS_PIT', '1')
    monkeypatch.delenv(KEY, raising=False)
    assert adl._financials_slice('2026-05-05') == {}
    assert set(adl._financials_slice('2026-05-06')) == {'ZZA'}


def test_statement_kill_switch_restores_report_date(fin, monkeypatch):
    monkeypatch.setenv('OPENCLAW_FINANCIALS_PIT', '1')
    monkeypatch.setenv(KEY, '1')
    assert set(adl._financials_slice('2026-05-05')) == {'ZZA'}


def test_legacy_period_end_slice_is_strict_too(fin, monkeypatch):
    monkeypatch.delenv('OPENCLAW_FINANCIALS_PIT', raising=False)
    monkeypatch.delenv(KEY, raising=False)
    assert adl._financials_slice('2026-03-31') == {}
    assert set(adl._financials_slice('2026-04-01')) == {'ZZA'}
    monkeypatch.setenv(KEY, '1')
    assert set(adl._financials_slice('2026-03-31')) == {'ZZA'}


def test_financials_visible_is_the_shared_rule(monkeypatch):
    monkeypatch.delenv(KEY, raising=False)
    df = adl.attach_available_at(FIN, EARN)
    assert df['available_at'].iloc[0] == pd.Timestamp('2026-05-05')
    assert adl.financials_visible(df, '2026-05-05', pit=True).empty
    assert len(adl.financials_visible(df, '2026-05-06', pit=True)) == 1
    assert len(adl.financials_visible(df, '2026-04-01', pit=False)) == 1


# ── sentiment ───────────────────────────────────────────────────────────────
@pytest.fixture
def sent(monkeypatch):
    df = pd.DataFrame({
        'ticker': ['ZZA', 'ZZA'],
        'date': pd.to_datetime(['2026-03-05', '2026-03-06']),
        'news_count_24h': [2, 5], 'news_mean_score': [0.1, 0.9],
        'news_finbert_pos': [1, 5], 'news_finbert_neu': [1, 0], 'news_finbert_neg': [0, 0],
    })
    monkeypatch.setattr(adl, '_SENT_DF', df)


def test_sentiment_row_not_visible_on_its_own_date(sent, monkeypatch):
    monkeypatch.delenv(KEY, raising=False)
    assert adl._sentiment_day_slice('2026-03-06')['ZZA']['news_mean_score'] == 0.1
    assert adl._sentiment_day_slice('2026-03-09')['ZZA']['news_mean_score'] == 0.9   # Monday
    assert adl._sentiment_day_slice('2026-03-05') == {}
    # staleness cap unchanged: 03-06 row is 8 days old on 03-14
    assert adl._sentiment_day_slice('2026-03-13') != {}
    assert adl._sentiment_day_slice('2026-03-14') == {}


def test_sentiment_kill_switch_restores_same_day(sent, monkeypatch):
    monkeypatch.setenv(KEY, '1')
    assert adl._sentiment_day_slice('2026-03-06')['ZZA']['news_mean_score'] == 0.9
