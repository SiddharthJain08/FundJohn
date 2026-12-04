"""Benchmark tickers in the asset-correlation cluster cap (operator ruling
2026-12-04): SPY stays IN the clustering as a pinned member — never trimmed or
released, its gross charged against the cluster cap first (anchor_counted) or
not at all (anchor_only) — so alpha names highly correlated with SPY are capped
like any other correlated cluster. `excluded` keeps the legacy D6 behaviour."""
import os
import sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))
import pytest

from execution import asset_correlation_filter as acf
from execution import asset_correlation as ac
from execution import regime_blended_sizer as rbs


def _corr(pairs, tickers):
    m = {a: {b: (1.0 if a == b else 0.0) for b in tickers} for a in tickers}
    for (a, b), v in pairs.items():
        m[a][b] = m[b][a] = v
    return m


def _beta_cluster(spy, a=30.0, b=30.0):
    tgt = {'SPY': spy, 'A': a, 'B': b, 'XLF': 20.0}
    conv = {'SPY': 0.9, 'A': 3.0, 'B': 2.0, 'XLF': 1.0}
    corr = _corr({('SPY', 'A'): 0.9, ('SPY', 'B'): 0.9, ('A', 'B'): 0.9}, list(tgt))
    return tgt, conv, corr


# ---------------- filter: pinned semantics ----------------

def test_pinned_counted_spy_consumes_the_cap_first_and_is_never_trimmed():
    # cap = 0.22 * 100 = 22; SPY 10 pinned ⇒ 12 left for A (3.0) then B (2.0)
    tgt, conv, corr = _beta_cluster(spy=10.0)
    out, audit = acf.cap_correlated_clusters(tgt, conv, corr, nav=100.0, cap_pct=0.22,
                                             corr_thr=0.70, pinned={'SPY'})
    assert out['SPY'] == 10.0                       # pinned: untouched
    assert abs(out['A'] - 12.0) < 1e-9              # boundary trimmed to fill
    assert out['B'] == 0.0                          # released
    assert out['XLF'] == 20.0                       # uncorrelated singleton
    cl = [c for c in audit['clusters'] if 'SPY' in c['members']][0]
    assert cl['pinned'] == ['SPY'] and abs(cl['gross_after'] - 22.0) < 1e-9


def test_pinned_counted_spy_at_or_above_the_cap_releases_every_correlated_alpha():
    # SPY 60 > cap 22 ⇒ redundant beta: A and B released, SPY kept whole
    tgt, conv, corr = _beta_cluster(spy=60.0)
    out, audit = acf.cap_correlated_clusters(tgt, conv, corr, nav=100.0, cap_pct=0.22,
                                             corr_thr=0.70, pinned={'SPY'})
    assert out == {'SPY': 60.0, 'A': 0.0, 'B': 0.0, 'XLF': 20.0}
    assert audit['released_usd'] == 60.0


def test_pinned_not_counted_caps_the_alpha_members_alone():
    tgt, conv, corr = _beta_cluster(spy=60.0)
    out, _ = acf.cap_correlated_clusters(tgt, conv, corr, nav=100.0, cap_pct=0.22,
                                         corr_thr=0.70, pinned={'SPY'}, pinned_counts=False)
    assert out['SPY'] == 60.0
    assert abs(out['A'] - 22.0) < 1e-9 and out['B'] == 0.0


def test_pinned_is_never_released_even_with_the_lowest_conviction():
    # SPY's conviction (0.9) is the lowest in the cluster; legacy ranking would
    # have released it — pinned keeps it whole and trims the alpha instead
    tgt, conv, corr = _beta_cluster(spy=5.0)
    out_legacy, _ = acf.cap_correlated_clusters(tgt, conv, corr, nav=100.0, cap_pct=0.22,
                                                corr_thr=0.70)
    out_pinned, _ = acf.cap_correlated_clusters(tgt, conv, corr, nav=100.0, cap_pct=0.22,
                                                corr_thr=0.70, pinned={'SPY'})
    assert out_legacy['SPY'] == 0.0                 # legacy: lowest conviction released
    assert out_pinned['SPY'] == 5.0                 # pinned: kept whole
    assert abs(out_pinned['A'] - 17.0) < 1e-9 and out_pinned['B'] == 0.0


def test_pinned_singleton_is_untouched_even_under_single_name_cap():
    tgt = {'SPY': 60.0, 'XLF': 20.0}
    corr = _corr({}, list(tgt))
    out, _ = acf.cap_correlated_clusters(tgt, {'SPY': 1.0, 'XLF': 1.0}, corr, nav=100.0,
                                         cap_pct=0.22, corr_thr=0.70, single_name_cap_pct=0.10,
                                         pinned={'SPY'})
    assert out['SPY'] == 60.0 and out['XLF'] == 10.0


def test_pinned_long_does_not_touch_the_short_cluster():
    # a SPY long never joins (or charges) a cluster of correlated shorts
    tgt = {'SPY': 60.0, 'A': -30.0, 'B': -30.0}
    conv = {'SPY': 0.9, 'A': 3.0, 'B': 2.0}
    corr = _corr({('SPY', 'A'): 0.9, ('SPY', 'B'): 0.9, ('A', 'B'): 0.9}, list(tgt))
    out, _ = acf.cap_correlated_clusters(tgt, conv, corr, nav=100.0, cap_pct=0.22,
                                         corr_thr=0.70, pinned={'SPY'})
    assert out['SPY'] == 60.0
    assert abs(out['A'] + 22.0) < 1e-9 and out['B'] == 0.0


def test_empty_pinned_is_byte_identical_to_legacy():
    tgt, conv, corr = _beta_cluster(spy=10.0)
    a, aud_a = acf.cap_correlated_clusters(tgt, conv, corr, nav=100.0, cap_pct=0.22, corr_thr=0.70)
    b, aud_b = acf.cap_correlated_clusters(tgt, conv, corr, nav=100.0, cap_pct=0.22, corr_thr=0.70,
                                           pinned=set())
    assert a == b and aud_a['released_usd'] == aud_b['released_usd']
    assert all(c['pinned'] == [] for c in aud_b['clusters'])


def test_pinned_ticker_absent_from_targets_is_ignored():
    tgt, conv, corr = _beta_cluster(spy=10.0)
    tgt.pop('SPY'); conv.pop('SPY')
    corr = _corr({('A', 'B'): 0.9}, list(tgt))
    out, _ = acf.cap_correlated_clusters(tgt, conv, corr, nav=100.0, cap_pct=0.22,
                                         corr_thr=0.70, pinned={'SPY'})
    assert abs(out['A'] - 22.0) < 1e-9 and out['B'] == 0.0


# ---------------- sizer wiring ----------------

@pytest.fixture(autouse=True)
def _env_only_cfg(monkeypatch):
    """Pin the prod-state gates (this box's DB has asset_corr_cap_enabled=1)."""
    monkeypatch.setattr(rbs, '_load_asset_corr_cfg',
                        lambda *a, **k: (os.environ.get('OPENCLAW_ASSET_CORR_CAP') == '1', 0.70, 0.22))
    monkeypatch.setenv('OPENCLAW_ASSET_CORR_CAP', '1')
    monkeypatch.delenv('OPENCLAW_ASSET_CORR_CAP_SHADOW', raising=False)


def _fake_corr(monkeypatch):
    def fake(tickers, window=63, as_of=None):
        pairs = {}
        for x in ('A', 'B'):
            if 'SPY' in tickers and x in tickers:
                pairs[('SPY', x)] = 0.9
        if 'A' in tickers and 'B' in tickers:
            pairs[('A', 'B')] = 0.9
        return _corr(pairs, list(tickers))
    monkeypatch.setattr(ac, 'price_return_corr', fake)


def test_apply_with_pinned_spy_caps_the_beta_cluster_and_logs_the_tokens(monkeypatch, caplog):
    _fake_corr(monkeypatch)
    tgt, conv, _ = _beta_cluster(spy=10.0)
    with caplog.at_level('INFO', logger='execution.regime_blended_sizer'):
        out = rbs._apply_asset_corr_cap(dict(tgt), conv, nav=100.0, lam=1.0, pinned={'SPY'})
    assert out['SPY'] == 10.0 and abs(out['A'] - 12.0) < 1e-9 and out['B'] == 0.0
    line = [r.getMessage() for r in caplog.records if 'asset_corr_cap.apply' in r.getMessage()][0]
    assert "pinned=['SPY'] counted=True" in line
    assert 'corr_n=4 pairs>=thr=3' in line and 'clusters>=2=1' in line


def test_apply_with_exclude_keeps_the_legacy_d6_behaviour(monkeypatch, caplog):
    _fake_corr(monkeypatch)
    tgt, conv, _ = _beta_cluster(spy=10.0)
    with caplog.at_level('INFO', logger='execution.regime_blended_sizer'):
        out = rbs._apply_asset_corr_cap(dict(tgt), conv, nav=100.0, lam=1.0, exclude={'SPY'})
    assert out['SPY'] == 10.0 and abs(out['A'] - 22.0) < 1e-9 and out['B'] == 0.0
    line = [r.getMessage() for r in caplog.records if 'asset_corr_cap.apply' in r.getMessage()][0]
    assert "excluded=['SPY'] pinned=[] counted=-" in line


def test_apply_pinned_not_counted(monkeypatch):
    _fake_corr(monkeypatch)
    tgt, conv, _ = _beta_cluster(spy=60.0)
    out = rbs._apply_asset_corr_cap(dict(tgt), conv, nav=100.0, lam=1.0, pinned={'SPY'},
                                    pinned_counts=False)
    assert out['SPY'] == 60.0 and abs(out['A'] - 22.0) < 1e-9 and out['B'] == 0.0


def test_apply_shadow_with_pinned_never_changes_targets(monkeypatch):
    _fake_corr(monkeypatch)
    monkeypatch.setenv('OPENCLAW_ASSET_CORR_CAP', '0')
    monkeypatch.setenv('OPENCLAW_ASSET_CORR_CAP_SHADOW', '1')
    tgt, conv, _ = _beta_cluster(spy=60.0)
    assert rbs._apply_asset_corr_cap(dict(tgt), conv, nav=100.0, lam=1.0, pinned={'SPY'}) == tgt


# ---------------- mode reader ----------------

class _Cur:
    def __init__(self, row): self.row = row
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def execute(self, *a, **k): pass
    def fetchone(self): return self.row


class _Conn:
    def __init__(self, row): self.row = row
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def cursor(self): return _Cur(self.row)


def _fake_db(monkeypatch, row):
    import psycopg2
    monkeypatch.setenv('POSTGRES_URI', 'postgresql://x')
    monkeypatch.setattr(psycopg2, 'connect', lambda *a, **k: _Conn(row))


def test_mode_default_is_anchor_counted(monkeypatch):
    monkeypatch.delenv('OPENCLAW_ASSET_CORR_BENCH_MODE', raising=False)
    _fake_db(monkeypatch, None)
    assert rbs._asset_corr_bench_mode() == 'anchor_counted'


def test_mode_env_fallback_and_db_precedence(monkeypatch):
    monkeypatch.setenv('OPENCLAW_ASSET_CORR_BENCH_MODE', 'excluded')
    _fake_db(monkeypatch, None)
    assert rbs._asset_corr_bench_mode() == 'excluded'
    _fake_db(monkeypatch, (' Anchor_Only ',))
    assert rbs._asset_corr_bench_mode() == 'anchor_only'


def test_mode_unknown_values_fall_through(monkeypatch):
    monkeypatch.setenv('OPENCLAW_ASSET_CORR_BENCH_MODE', 'junk')
    _fake_db(monkeypatch, ('also_junk',))
    assert rbs._asset_corr_bench_mode() == 'anchor_counted'


def test_mode_db_error_falls_to_env(monkeypatch):
    import psycopg2
    monkeypatch.setenv('OPENCLAW_ASSET_CORR_BENCH_MODE', 'anchor_only')
    monkeypatch.setenv('POSTGRES_URI', 'postgresql://x')
    def boom(*a, **k): raise RuntimeError('db down')
    monkeypatch.setattr(psycopg2, 'connect', boom)
    assert rbs._asset_corr_bench_mode() == 'anchor_only'
