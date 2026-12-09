"""snapshot_bars_stale: partial-day 'alpaca-snapshot' rows must not outlive
their session. Pure evaluate() + a temp calendar — no master, no DB."""
from datetime import datetime, timezone

import pandas as pd

from src.system_checks.checks import snapshot_bars_stale as chk
from src.system_checks.types import Status


def test_pass_when_none():
    st, d = chk.evaluate({}, '2026-12-08')
    assert st is Status.PASS and 'no alpaca-snapshot rows' in d


def test_pass_rows_only_on_latest_completed_session_or_today():
    st, d = chk.evaluate({'2026-12-08': ['A', 'B'], '2026-12-09': ['A']}, '2026-12-08')
    assert st is Status.PASS and '3' in d


def test_fail_reports_count_and_oldest_date():
    by_date = {'2026-06-10': ['A', 'B'], '2026-12-07': ['A'], '2026-12-08': ['A']}
    st, d = chk.evaluate(by_date, '2026-12-08')
    assert st is Status.FAIL
    assert '3 alpaca-snapshot row(s)' in d and 'oldest 2026-06-10' in d and '2 date(s)' in d


def _cal(tmp_path):
    p = tmp_path / 'trading_calendar.parquet'
    pd.DataFrame({
        'date': [pd.Timestamp(x).date() for x in
                 ('2026-12-04', '2026-12-07', '2026-12-08', '2026-12-09', '2026-12-24')],
        'close': ['16:00', '16:00', '16:00', '16:00', '13:00'],
        'active': [True, True, True, True, True],
    }).to_parquet(p, index=False)
    return p


def test_latest_completed_session_intraday_is_previous_session(tmp_path):
    now = datetime(2026, 12, 9, 18, 30, tzinfo=timezone.utc)   # 13:30 ET
    assert chk.latest_completed_session(now, _cal(tmp_path)) == '2026-12-08'


def test_latest_completed_session_after_close_is_today(tmp_path):
    now = datetime(2026, 12, 9, 21, 5, tzinfo=timezone.utc)    # 16:05 ET
    assert chk.latest_completed_session(now, _cal(tmp_path)) == '2026-12-09'


def test_latest_completed_session_half_day_close(tmp_path):
    now = datetime(2026, 12, 24, 18, 30, tzinfo=timezone.utc)  # 13:30 ET, closed 13:00
    assert chk.latest_completed_session(now, _cal(tmp_path)) == '2026-12-24'


def test_latest_completed_session_weekend_and_missing_calendar(tmp_path):
    now = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)    # Sunday
    assert chk.latest_completed_session(now, _cal(tmp_path)) == '2026-12-04'
    assert chk.latest_completed_session(now, tmp_path / 'absent.parquet') == '2026-12-04'


def test_check_runs_on_a_temp_master(tmp_path, monkeypatch):
    pd.DataFrame([
        {'ticker': 'AAA', 'date': '2026-12-07', 'close': 1.0, 'source': 'alpaca-snapshot'},
        {'ticker': 'AAA', 'date': '2026-12-08', 'close': 1.0, 'source': 'alpaca'},
    ]).to_parquet(tmp_path / 'prices.parquet', index=False)
    _cal(tmp_path)
    monkeypatch.setattr(chk, '_MASTER_DIR', tmp_path)
    monkeypatch.setattr(chk, '_EXCEPTIONS', tmp_path / 'exceptions.json')
    monkeypatch.setattr(chk, '_now', lambda: datetime(2026, 12, 9, 18, 30, tzinfo=timezone.utc))
    st, d = chk._snapshot_bars_stale()
    assert st is Status.FAIL and 'oldest 2026-12-07' in d
    # the same row, recorded as a legitimate exception by the repair -> PASS, counted apart
    (tmp_path / 'exceptions.json').write_text(
        '{"version": 1, "keys": {"AAA|2026-12-07": {"reason": "no_bar"}}}')
    st, d = chk._snapshot_bars_stale()
    assert st is Status.PASS and '1 more keep their snapshot row by recorded exception (no_bar 1)' in d
    # an unreadable file excuses nothing
    (tmp_path / 'exceptions.json').write_text('{broken')
    st, d = chk._snapshot_bars_stale()
    assert st is Status.FAIL and 'nothing excused' in d


def test_check_skips_without_a_master(tmp_path, monkeypatch):
    monkeypatch.setattr(chk, '_MASTER_DIR', tmp_path)
    st, _ = chk._snapshot_bars_stale()
    assert st is Status.SKIP


def test_exceptions_are_subtracted_and_counted_apart_but_other_stale_rows_still_fail():
    by_date = {'2026-06-09': ['SNDK', 'AAA'], '2026-08-05': ['SUPN', 'NOB'], '2026-12-08': ['ZZZ']}
    exc = {'SNDK|2026-06-09': 'split_held', 'SUPN|2026-08-05': 'basis_held', 'NOB|2026-08-05': 'no_bar',
           'ZZZ|2026-12-08': 'no_bar', 'GONE|2026-07-01': 'no_bar'}
    st, d = chk.evaluate(by_date, '2026-12-08', exc)
    assert st is Status.FAIL
    assert d.startswith('1 alpaca-snapshot row(s) on 1 date(s)') and 'oldest 2026-06-09' in d
    assert '3 more keep their snapshot row by recorded exception (basis_held 1, no_bar 1, split_held 1)' in d
    st, d = chk.evaluate({k: [t for t in v if t != 'AAA'] for k, v in by_date.items()}, '2026-12-08', exc)
    assert st is Status.PASS and '3 more keep their snapshot row' in d
    # an exception never excuses a different date of the same ticker
    st, _ = chk.evaluate({'2026-06-10': ['SNDK']}, '2026-12-08', exc)
    assert st is Status.FAIL


def test_load_exceptions_missing_file_is_empty(tmp_path):
    assert chk.load_exceptions(tmp_path / 'nope.json') == ({}, '')
