"""Panel pre-filter from the declared / bounded universe (operator 2026-12-01).
`--universe-cap` bounded the resolver but the price panel still read all
12 988 tickers unless the manifest carried backtest_tickers — staging
candidates burned the 900 s approval budget on the read. The pre-filter
narrows the read to the union over the window of what the resolver can
return (superset ⇒ signals unchanged for capped runs) and, for non-live
strategies, to their module-declared universe intersected per bar."""
import json
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'src'))

from backtest import unified_backtest as ub  # noqa: E402
from backtest.precomputed_resolver import PrecomputedResolver  # noqa: E402

TODAY = date(2026, 12, 1)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Artifact with two monthly snapshots; tier_liquid wide, sp500 narrow and
    changing over time; a strategy file declaring sp500; a manifest."""
    art = tmp_path / 'universe_tier_membership_shrink-20261124.parquet'
    rows = []
    for snap, liquid, sp in (('2026-09-30', ['AAA', 'BBB', 'CCC', 'DDD'], ['AAA', 'BBB']),
                             ('2026-10-31', ['AAA', 'BBB', 'CCC', 'EEE'], ['BBB', 'CCC'])):
        rows.append({'tier': 'tier_liquid', 'snapshot_date': snap, 'symbols': liquid})
        rows.append({'tier': 'sp500', 'snapshot_date': snap, 'symbols': sp})
    pd.DataFrame(rows).to_parquet(art)
    strat = tmp_path / 'S_x.py'
    strat.write_text('from src.strategies.universe_default import sp500 as universe_filter\n')
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps({'strategies': {'S_x': {'state': 'staging'}, 'S_live': {'state': 'live'}}}))
    monkeypatch.delenv(ub.PANEL_PREFILTER_ENV, raising=False)
    monkeypatch.delenv(ub.DECLARED_UNIVERSE_ENV, raising=False)
    cap = PrecomputedResolver(art, 'tier_liquid', today_fn=lambda: TODAY)
    monkeypatch.setattr(ub, 'PrecomputedResolver',
                        lambda a, t: PrecomputedResolver(a, t, today_fn=lambda: TODAY), raising=False)
    return dict(dir=tmp_path, art=art, strat=strat, manifest=manifest, cap=cap)


def _run(w, sid='S_x', resolver='cap', bound=None, filepath='strat'):
    res = w['cap'] if resolver == 'cap' else resolver
    bound = bound if bound is not None else ({'universe_bound_source': 'cap', 'universe_bound_tier': 'tier_liquid'}
                                             if res is not None else {'universe_bound_source': 'none', 'universe_bound_tier': None})
    return ub._declared_panel_tickers(sid, w['strat'] if filepath == 'strat' else filepath, res, bound,
                                      '2026-09-01', '2026-11-15', 'equity',
                                      manifest_path=w['manifest'], data_dir=w['dir'], today=TODAY)


def test_staging_strategy_panel_is_cap_intersect_declared_union_plus_spy(world):
    tickers, resolver, info = _run(world)
    # per-bar ∩ over the two snapshots: {AAA,BBB} ∪ {BBB,CCC} = {AAA,BBB,CCC}, + SPY
    assert tickers == ['AAA', 'BBB', 'CCC', 'SPY']
    assert isinstance(resolver, ub._IntersectResolver)
    assert info['panel_prefilter_source'] == 'cap:tier_liquid∩declared:sp500'
    assert info['panel_prefilter_n'] == 4 and info['panel_prefilter_dates'] >= 3
    # point-in-time exact: October bar sees only what BOTH held in October
    assert resolver.resolve('S_x', date(2026, 11, 10)) == ['BBB', 'CCC']
    assert resolver.resolve('S_x', date(2026, 10, 5)) == ['AAA', 'BBB']


def test_live_strategy_keeps_cap_only_superset(world):
    tickers, resolver, info = _run(world, sid='S_live')
    assert tickers == ['AAA', 'BBB', 'CCC', 'DDD', 'EEE', 'SPY']   # union of tier_liquid over time
    assert resolver is world['cap']                                 # resolver untouched
    assert info['panel_prefilter_source'] == 'cap:tier_liquid'


def test_declared_flag_one_applies_to_live_and_zero_never(world, monkeypatch):
    monkeypatch.setenv(ub.DECLARED_UNIVERSE_ENV, '1')
    tickers, resolver, _ = _run(world, sid='S_live')
    assert tickers == ['AAA', 'BBB', 'CCC', 'SPY'] and isinstance(resolver, ub._IntersectResolver)
    monkeypatch.setenv(ub.DECLARED_UNIVERSE_ENV, '0')
    tickers, resolver, info = _run(world)
    assert tickers == ['AAA', 'BBB', 'CCC', 'DDD', 'EEE', 'SPY'] and info['panel_prefilter_source'] == 'cap:tier_liquid'


def test_no_cap_uses_declared_universe_alone(world):
    tickers, resolver, info = _run(world, resolver=None)
    assert tickers == ['AAA', 'BBB', 'CCC', 'SPY']
    assert isinstance(resolver, PrecomputedResolver) and info['panel_prefilter_source'] == 'declared:sp500'


def test_nothing_to_bound_is_full_panel(world, tmp_path):
    plain = tmp_path / 'S_plain.py'; plain.write_text('X = 1\n')
    tickers, resolver, info = _run(world, resolver=None, filepath=plain)
    assert tickers is None and resolver is None and info['panel_prefilter_source'] is None


def test_kill_switch_and_explicit_resolver_and_crypto_skip(world, monkeypatch):
    monkeypatch.setenv(ub.PANEL_PREFILTER_ENV, '0')
    assert _run(world)[0] is None
    monkeypatch.delenv(ub.PANEL_PREFILTER_ENV)
    assert _run(world, bound={'universe_bound_source': 'explicit', 'universe_bound_tier': None})[0] is None
    assert ub._declared_panel_tickers('S_x', world['strat'], world['cap'],
                                      {'universe_bound_source': 'cap', 'universe_bound_tier': 'tier_liquid'},
                                      '2026-09-01', None, 'crypto', manifest_path=world['manifest'],
                                      data_dir=world['dir'], today=TODAY)[0] is None


def test_unknown_declared_predicate_falls_back_to_cap(world, tmp_path):
    other = tmp_path / 'S_otc.py'
    other.write_text('from src.strategies.universe_default import no_otc as universe_filter\n')
    tickers, resolver, info = _run(world, filepath=other)
    assert info['panel_prefilter_source'] == 'cap:tier_liquid' and resolver is world['cap']
    assert 'DDD' in tickers


def test_sample_dates_monthly_clamped_to_today():
    d = ub._panel_sample_dates('2026-09-15', '2027-03-01', today=TODAY)
    assert d[0] == date(2026, 9, 15) and d[-1] == TODAY
    assert date(2026, 10, 1) in d and date(2026, 11, 1) in d and all(x <= TODAY for x in d)
