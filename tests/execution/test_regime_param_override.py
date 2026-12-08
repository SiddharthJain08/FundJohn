import os
import pytest
from execution import regime_param_override as rpo


@pytest.fixture(autouse=True)
def _fresh_warn_dedupe():
    rpo._WARNED.clear()
    yield
    rpo._WARNED.clear()

def test_direction_sign_mapping():
    from execution import regime_param_override as rpo
    assert rpo.direction_sign('LONG') == 1
    assert rpo.direction_sign('BUY') == 1
    assert rpo.direction_sign('BUY_VOL') == 1
    assert rpo.direction_sign('SHORT') == -1
    assert rpo.direction_sign('SELL') == -1
    assert rpo.direction_sign('SELL_VOL') == -1
    assert rpo.direction_sign('FLAT') == 0
    assert rpo.direction_sign('whatever') == 0

def test_apply_override_long_replaces_bracket():
    stop, target = rpo.apply_override(
        entry_price=100.0, direction=1, stop_loss=98.0, target_1=104.0,
        override={'stop_pct': 0.05, 'target_pct': 0.10})
    assert stop == pytest.approx(95.0)
    assert target == pytest.approx(110.0)

def test_apply_override_short_replaces_bracket():
    stop, target = rpo.apply_override(
        entry_price=100.0, direction=-1, stop_loss=102.0, target_1=96.0,
        override={'stop_pct': 0.05, 'target_pct': 0.10})
    assert stop == pytest.approx(105.0)
    assert target == pytest.approx(90.0)

def test_apply_override_none_passthrough():
    stop, target = rpo.apply_override(
        entry_price=100.0, direction=1, stop_loss=98.0, target_1=104.0, override=None)
    assert stop == 98.0 and target == 104.0

def test_apply_override_partial_keeps_other_leg():
    stop, target = rpo.apply_override(
        entry_price=100.0, direction=1, stop_loss=98.0, target_1=104.0,
        override={'stop_pct': 0.05})
    assert stop == pytest.approx(95.0)
    assert target == 104.0

def test_resolve_override_gate_off_returns_none(monkeypatch):
    monkeypatch.delenv('OPENCLAW_BACKTEST_COUPLED_RECS', raising=False)
    assert rpo.resolve_override('S_x', 'LOW_VOL', injected=None) is None

def test_resolve_override_injected_map_used(monkeypatch):
    monkeypatch.setenv('OPENCLAW_BACKTEST_COUPLED_RECS', '1')
    inj = {'LOW_VOL': {'stop_pct': 0.06, 'target_pct': 0.09}}
    assert rpo.resolve_override('S_x', 'LOW_VOL', injected=inj) == {'stop_pct': 0.06, 'target_pct': 0.09}
    assert rpo.resolve_override('S_x', 'HIGH_VOL', injected=inj) is None


@pytest.mark.skipif(not os.environ.get('POSTGRES_URI')
                    or os.environ.get('OPENCLAW_RUN_REAL_BACKTEST_TESTS') != '1',
                    reason='runs real backtests: needs DB + prices and OPENCLAW_RUN_REAL_BACKTEST_TESTS=1')
def test_injected_override_changes_backtest(monkeypatch):
    monkeypatch.setenv('OPENCLAW_BACKTEST_COUPLED_RECS', '1')
    from backtest import unified_backtest as ub
    import json, pathlib
    man = json.loads(pathlib.Path('src/strategies/manifest.json').read_text())
    strats = man.get('strategies', {})
    live = [sid for sid, e in strats.items() if e.get('state') == 'live'] if isinstance(strats, dict) \
           else [s['id'] for s in strats if s.get('state') == 'live']
    if not live:
        pytest.skip('no live strategies')
    sid = live[0]
    _b, base_m = ub.run_backtest(sid, commit=False, return_metrics=True)
    _t, tight_m = ub.run_backtest(sid, commit=False, return_metrics=True, param_override={
        r: {'stop_pct': 0.01, 'target_pct': 0.50} for r in
        ('LOW_VOL', 'TRANSITIONING', 'HIGH_VOL', 'CRISIS')})
    assert 'sharpe' in base_m and 'sharpe' in tight_m
    assert (base_m['sharpe'] != tight_m['sharpe']) or (base_m['total_trades'] != tight_m['total_trades'])


# ── Task 3 (mc-stage2): multiplicative stop_scale / target_scale ──────────

# Pinned from the UNMODIFIED apply_override (HEAD 6f8af435) — scales None
# must stay byte-identical (exact ==, not approx).
_BYTE_IDENTITY_CASES = [
    ((100.0, 1, 98.0, 104.0, None), (98.0, 104.0)),
    ((100.0, 1, 98.0, 104.0, {'stop_pct': 0.05, 'target_pct': 0.10}), (95.0, 110.00000000000001)),
    ((100.0, -1, 102.0, 96.0, {'stop_pct': 0.05, 'target_pct': 0.10}), (105.0, 90.0)),
    ((37.13, 1, 35.9, 39.77, {'stop_pct': 0.037}), (35.756190000000004, 39.77)),
    ((37.13, -1, 38.2, 33.1, {'target_pct': 0.083}), (38.2, 34.048210000000005)),
    ((251.7, -1, 260.0, 240.0, {}), (260.0, 240.0)),
    ((0.4321, 1, 0.41, 0.47, {'stop_pct': 0.15, 'target_pct': 0.3}), (0.367285, 0.56173)),
]


@pytest.mark.parametrize('case,expected', _BYTE_IDENTITY_CASES)
@pytest.mark.parametrize('explicit_none', [False, True])
def test_apply_override_scales_none_byte_identical(case, expected, explicit_none):
    entry, d, s, t, ov = case
    if explicit_none:
        ov = dict(ov or {}, stop_scale=None, target_scale=None)
    out = rpo.apply_override(entry_price=entry, direction=d, stop_loss=s,
                             target_1=t, override=ov)
    assert out == expected


def test_scale_on_own_distance_long():
    s, t = rpo.apply_override(entry_price=100.0, direction=1, stop_loss=96.0,
                              target_1=104.0, override={'stop_scale': 2.0})
    assert s == pytest.approx(92.0) and s < 100.0
    assert t == 104.0


def test_scale_on_own_distance_short():
    s, t = rpo.apply_override(entry_price=100.0, direction=-1, stop_loss=104.0,
                              target_1=96.0, override={'stop_scale': 2.0,
                                                       'target_scale': 0.5})
    assert s == pytest.approx(108.0) and s > 100.0
    assert t == pytest.approx(98.0) and t < 100.0


def test_scale_multiplies_absolute_override():
    s, t = rpo.apply_override(entry_price=100.0, direction=1, stop_loss=98.0,
                              target_1=104.0,
                              override={'stop_pct': 0.05, 'stop_scale': 1.5,
                                        'target_pct': 0.10, 'target_scale': 2.0})
    assert s == pytest.approx(92.5)
    assert t == pytest.approx(120.0)
    s, t = rpo.apply_override(entry_price=100.0, direction=-1, stop_loss=102.0,
                              target_1=96.0,
                              override={'stop_pct': 0.05, 'stop_scale': 1.5})
    assert s == pytest.approx(107.5)
    assert t == 96.0


@pytest.mark.parametrize('bad', [float('nan'), float('inf'), 0.0, -1.5, 'abc'])
def test_bad_scale_ignored_with_one_log_line(bad, caplog):
    import logging
    caplog.set_level(logging.WARNING, logger=rpo.__name__)
    out = rpo.apply_override(entry_price=100.0, direction=1, stop_loss=96.0,
                             target_1=104.0, override={'stop_scale': bad})
    assert out == (96.0, 104.0)
    recs = [r for r in caplog.records if r.name == rpo.__name__]
    assert len(recs) == 1 and 'stop_scale' in recs[0].getMessage()


def test_bad_scale_with_absolute_keeps_absolute():
    out = rpo.apply_override(entry_price=100.0, direction=1, stop_loss=98.0,
                             target_1=104.0,
                             override={'stop_pct': 0.05, 'stop_scale': float('nan')})
    assert out == (95.0, 104.0)


def test_scale_skips_missing_own_level():
    # engine passes float(sig.stop_loss or 0): a missing level is never scaled
    out = rpo.apply_override(entry_price=100.0, direction=1, stop_loss=0.0,
                             target_1=0.0, override={'stop_scale': 2.0,
                                                     'target_scale': 2.0})
    assert out == (0.0, 0.0)


def test_scale_preserves_wrong_side_own_stop():
    # a wrong-side signal stop stays wrong-side so the backtest guard still skips it
    s, _ = rpo.apply_override(entry_price=100.0, direction=1, stop_loss=101.0,
                              target_1=104.0, override={'stop_scale': 2.0})
    assert s >= 100.0


def test_resolve_override_injected_scales(monkeypatch):
    monkeypatch.setenv('OPENCLAW_BACKTEST_COUPLED_RECS', '1')
    from execution import regime_param_resolver as rpr
    def _boom(*a, **k):
        raise AssertionError('injected map must not read the DB')
    monkeypatch.setattr(rpr, 'get_row', _boom)
    inj = {'LOW_VOL': {'stop_scale': 1.5}}
    assert rpo.resolve_override('S_x', 'LOW_VOL', injected=inj) == {'stop_scale': 1.5}
    # existing injected-map rule: regime absent from the map gets NO override
    assert rpo.resolve_override('S_x', 'HIGH_VOL', injected=inj) is None


def test_resolve_override_db_scales(monkeypatch):
    monkeypatch.setenv('OPENCLAW_BACKTEST_COUPLED_RECS', '1')
    from execution import regime_param_resolver as rpr
    rows = {
        ('S_x', 'LOW_VOL'): {'stop_pct': None, 'target_pct': None,
                             'stop_scale': 1.5, 'target_scale': None},
        ('S_x', 'HIGH_VOL'): {'stop_pct': None, 'target_pct': None,
                              'stop_scale': None, 'target_scale': None},
        # old cache entry / fake without the new keys
        ('S_x', 'CRISIS'): {'stop_pct': 0.04, 'target_pct': None},
    }
    monkeypatch.setattr(rpr, 'get_row', lambda sid, r: rows.get((sid, r)))
    assert rpo.resolve_override('S_x', 'LOW_VOL') == {'stop_scale': 1.5}
    assert rpo.resolve_override('S_x', 'HIGH_VOL') is None
    assert rpo.resolve_override('S_x', 'CRISIS') == {'stop_pct': 0.04}
    assert rpo.resolve_override('S_x', 'TRANSITIONING') is None


def test_resolve_override_gate_off_ignores_scales(monkeypatch):
    monkeypatch.delenv('OPENCLAW_BACKTEST_COUPLED_RECS', raising=False)
    inj = {'LOW_VOL': {'stop_scale': 1.5}}
    assert rpo.resolve_override('S_x', 'LOW_VOL', injected=inj) is None


# ── F8: a scale giving a non-positive level is ignored for that leg ────────
@pytest.mark.parametrize('override,want', [
    ({'stop_scale': 30.0}, (96.0, 104.0)),                       # own 4 % ×30 = 120 %
    ({'stop_scale': 25.0}, (96.0, 104.0)),                       # exactly 100 % ⇒ level 0
    ({'stop_pct': 0.05, 'stop_scale': 25.0}, (95.0, 104.0)),     # back to the absolute
    ({'stop_scale': 2.0, 'target_scale': 3.0}, (92.0, 112.0)),   # sane scales still apply
])
def test_long_scale_to_non_positive_level_ignored(override, want, caplog):
    import logging
    caplog.set_level(logging.WARNING, logger=rpo.__name__)
    out = rpo.apply_override(entry_price=100.0, direction=1, stop_loss=96.0,
                             target_1=104.0, override=override)
    assert out == pytest.approx(want)
    assert all(v > 0 for v in out)


def test_short_target_scale_to_non_positive_level_ignored(caplog):
    import logging
    caplog.set_level(logging.WARNING, logger=rpo.__name__)
    s, t = rpo.apply_override(entry_price=100.0, direction=-1, stop_loss=104.0,
                              target_1=60.0, override={'target_scale': 3.0, 'stop_scale': 2.0})
    assert (s, t) == pytest.approx((108.0, 60.0))     # target 40 % ×3 ⇒ −20: ignored
    recs = [r for r in caplog.records if r.name == rpo.__name__]
    assert len(recs) == 1 and 'target_scale' in recs[0].getMessage()
    s, t = rpo.apply_override(entry_price=100.0, direction=-1, stop_loss=104.0, target_1=90.0,
                              override={'target_pct': 0.4, 'target_scale': 3.0})
    assert t == pytest.approx(60.0)                   # absolute kept


def test_bad_scale_warning_deduplicated_per_key_value(caplog):
    import logging
    caplog.set_level(logging.WARNING, logger=rpo.__name__)
    for _ in range(5):
        rpo.apply_override(entry_price=100.0, direction=1, stop_loss=96.0, target_1=104.0,
                           override={'stop_scale': -1.0})
    rpo.apply_override(entry_price=100.0, direction=1, stop_loss=96.0, target_1=104.0,
                       override={'stop_scale': -2.0})
    rpo.apply_override(entry_price=100.0, direction=1, stop_loss=96.0, target_1=104.0,
                       override={'target_scale': -1.0})
    recs = [r.getMessage() for r in caplog.records if r.name == rpo.__name__]
    assert len(recs) == 3


# ── F7a: scaled levels have exactly k × the stored geometry ────────────────
@pytest.mark.parametrize('direction,entry,stop,target', [
    (1, 100.0, 96.0, 106.0), (1, 37.25, 35.1, 41.0),
    (-1, 100.0, 104.0, 94.0), (-1, 12.5, 13.4, 11.2)])
@pytest.mark.parametrize('k', [0.5, 0.75, 1.0, 1.5, 2.0, 3.0])
def test_scale_parity_with_kernel_geometry(direction, entry, stop, target, k):
    from montecarlo.kernel import geometry_of
    name = 'long' if direction > 0 else 'short'
    base = {'direction': name, 'entry_price': entry, 'signal_stop': stop,
            'signal_target': target}
    s, t = rpo.apply_override(entry_price=entry, direction=direction, stop_loss=stop,
                              target_1=target, override={'stop_scale': k, 'target_scale': k})
    sf0, tf0, _ = geometry_of(base, 10)
    sf, tf, _ = geometry_of(dict(base, signal_stop=s, signal_target=t), 10)
    assert sf == pytest.approx(sf0 * k, abs=1e-12)
    assert tf == pytest.approx(tf0 * k, abs=1e-12)
    # independent legs
    s2, t2 = rpo.apply_override(entry_price=entry, direction=direction, stop_loss=stop,
                                target_1=target, override={'stop_scale': k})
    assert t2 == target
    assert geometry_of(dict(base, signal_stop=s2), 10)[0] == pytest.approx(sf0 * k, abs=1e-12)
