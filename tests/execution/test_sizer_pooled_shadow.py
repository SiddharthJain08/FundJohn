"""Crypto engine Phase 3, Task 7 — per-class regime-of-record inside
_sharpe_cadence_path. Harness extended from test_sizer_benchmark_hurdle_wiring.py
with crypto signals, a crypto regime (CRISIS) and its own weights rows / S_m.
No DB / Redis / broker: every touchpoint is stubbed."""
import sys
from datetime import date
from pathlib import Path
import unittest.mock as _mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / 'src'))

import pytest  # noqa: E402

import execution.regime_blended_sizer as _sizer  # noqa: E402
from execution import benchmark_sizing as bz      # noqa: E402

NAV, LAM = 100_000.0, 2.0
EQ_REGIME, CR_REGIME = 'LOW_VOL', 'CRISIS'
POOL_ENV = 'OPENCLAW_CRYPTO_POOLED_SIZING'


def _account(nmbp=None):
    a = {'equity': NAV, 'regt_buying_power': 2 * NAV, 'long_market_value': 0, 'cash': NAV}
    if nmbp is not None:
        a['non_marginable_buying_power'] = nmbp
    return a


def _params(min_acting=1, liq=1.0):
    return {'liquidity_param': liq, 'min_signal_notional_usd': 1, 'min_signal_notional_pct': 0.00001,
            'position_circuit_breaker_pct': 0.02, 'min_cumulative_sharpe': 3.0,
            'min_acting_strategies': min_acting}


def _carried(sid, ticker, direction='LONG'):
    return {'strategy_id': sid, 'ticker': ticker, 'direction': direction,
            'signal_date': date(2026, 11, 9), 'entry_price': 100.0, 'stop_loss': 95.0,
            'target_1': 110.0, 'target_2': 120.0, 'signal_params': {}}


def _row(sid, eff):
    return {'strategy_id': sid, 'daily_weight': eff, 'effective_sharpe': eff, 'cadence_days': 21.0, 'bt_n': 600}


EQ_ROWS = [_row('S_beta_spy', 2.0), _row('S_hi', 2.6), _row('S_lo', 1.5),
           _row('S_cr_a', 9.0)]       # a crypto id's EQUITY-regime row: must never size crypto
CR_ROWS = [_row('S_beta_btc', 1.0), _row('S_cr_a', 2.0), _row('S_cr_b', 0.5),
           _row('S_hi', 7.0)]         # an equity id's crypto-regime row: ignored
EQ_CARRIED = [_carried('S_beta_spy', 'SPY'), _carried('S_hi', 'ZZTA'), _carried('S_lo', 'ZZTB')]
CR_CARRIED = [_carried('S_beta_btc', 'BTC-USD'), _carried('S_cr_a', 'ETH-USD'),
              _carried('S_cr_b', 'SOL-USD'), _carried('S_cr_a', 'USDC-USD')]
CLASSES = {'S_beta_btc': 'crypto', 'S_cr_a': 'crypto', 'S_cr_b': 'crypto',
           'S_beta_spy': 'equity', 'S_hi': 'equity', 'S_lo': 'equity'}
CRYPTO_TKRS = {'BTC-USD', 'ETH-USD', 'SOL-USD', 'USDC-USD'}


class H:
    """Per-run capture."""
    def __init__(self):
        self.lines, self.written, self.load_current, self.loader_calls, self.flatten = [], [], [], [], []
        self.snapshots = []


def run(monkeypatch, *, crypto=True, pooled=False, bench_flag=False, s_m_eq=2.0, s_m_cr=0.8,
        broker=None, nmbp=None, hold=None, eq_frac=10.0, btc_frac=0.25, gross_frac=0.50,
        eq_carried=None, cr_params=None, eq_params=None, lane='eod', eq_rows=None, cr_carried=None,
        sigs=None, scalars=None, h=None, cr_rows=None, min_frac=0.10, cr_budget='1',
        bench_sleeves=None):
    h = h if h is not None else H()
    monkeypatch.setenv('OPENCLAW_EOD_RECONCILE', '1')
    if lane == 'eod':
        monkeypatch.setenv('OPENCLAW_EOD_SIGNAL_REGISTER', '1')
    else:                                   # production same-day lane: active-window loader
        monkeypatch.delenv('OPENCLAW_EOD_SIGNAL_REGISTER', raising=False)
        monkeypatch.delenv('OPENCLAW_SAMEDAY_SIGNAL_TARGET', raising=False)
        monkeypatch.setattr(_sizer, '_check_force_fire_flag', lambda: False)
    for g in ('OPENCLAW_STRATEGY_FOLD', 'OPENCLAW_STRATEGY_CORR_WEIGHT', 'OPENCLAW_STRATEGY_ORTHO_SHADOW',
              'OPENCLAW_STRATEGY_BRACKET_STACK', 'OPENCLAW_OPTION_DELTA_HEDGE', 'OPENCLAW_TRADE_WEIGHT_FACTOR',
              'OPENCLAW_INTRADAY_REDEPLOY', 'OPENCLAW_STRATEGY_SIZE_SCALAR', 'OPENCLAW_QP_SHADOW',
              'OPENCLAW_STRATEGY_CADENCE_STOP_NORM', 'OPENCLAW_ASSET_CORR_CAP_SHADOW'):
        monkeypatch.delenv(g, raising=False)
    if pooled:
        monkeypatch.setenv(POOL_ENV, '1')
    else:
        monkeypatch.delenv(POOL_ENV, raising=False)
    monkeypatch.setenv(bz.BENCH_SIZING_ENV, '1' if bench_flag else '0')
    monkeypatch.setenv(bz.BETA_BUDGET_ENV, '0')          # SPY flag: must NOT gate the crypto pool
    monkeypatch.setenv(bz.CRYPTO_BETA_BUDGET_ENV, cr_budget)
    monkeypatch.setattr(bz, 'benchmark_min_nav_frac',
                        lambda conn=None, *, instrument_class='crypto': min_frac)

    def _max_frac(default=1.0, conn=None, *, instrument_class='equity'):
        return btc_frac if instrument_class == 'crypto' else eq_frac
    monkeypatch.setattr(bz, 'benchmark_max_nav_frac', _max_frac)
    monkeypatch.setattr(bz, 'crypto_gross_max_nav_frac', lambda default=0.5, conn=None: gross_frac)

    def _carried_loader(weight_by_strat, cadence_by_strat=None, regime_state=None, *,
                        strategy_ids=None, tradable_classes=None):
        h.loader_calls.append({'regime_state': regime_state, 'strategy_ids': strategy_ids,
                               'tradable_classes': tradable_classes, 'sids': set(weight_by_strat)})
        if strategy_ids is None:          # equity call: us_equity universe only
            return [dict(s) for s in (eq_carried if eq_carried is not None else EQ_CARRIED)]
        return [dict(s) for s in (cr_carried or CR_CARRIED) if s['strategy_id'] in strategy_ids]
    monkeypatch.setattr(_sizer, '_load_approved_carried_signals', _carried_loader)

    def _window_loader(regime_state, weight_by_strat, cadence_by_strat, *,
                       strategy_ids=None, tradable_classes=None):
        h.loader_calls.append({'regime_state': regime_state, 'strategy_ids': strategy_ids,
                               'tradable_classes': tradable_classes, 'sids': set(weight_by_strat),
                               'lane': 'window'})
        if strategy_ids is None:
            return [dict(s) for s in (eq_carried if eq_carried is not None else EQ_CARRIED)]
        return [dict(s) for s in (cr_carried or CR_CARRIED) if s['strategy_id'] in strategy_ids]
    monkeypatch.setattr(_sizer, '_load_active_window_signals', _window_loader)

    def _load_current(regime_state):
        h.load_current.append(regime_state)
        return [dict(r) for r in ((EQ_ROWS if eq_rows is None else eq_rows)
                                  if regime_state == EQ_REGIME
                                  else (CR_ROWS if cr_rows is None else cr_rows))]

    def _s_m(regime_state, run_date, *, benchmark='SPY', horizon=None, **_k):
        return s_m_cr if benchmark == 'BTC-USD' else s_m_eq

    # 2026-12-01 rule C ruling: the comparator is the ACTIVATION bench per class
    # (forward S_m is reporting-only) — pin it to the same per-class values.
    monkeypatch.setattr(bz, 'activation_bench_sharpe',
                        lambda regime_state, *, instrument_class='equity', conn=None:
                        s_m_cr if instrument_class == 'crypto' else s_m_eq)

    monkeypatch.setattr(_sizer, '_load_lambda', lambda default=2.0, *, intraday=False: LAM)
    monkeypatch.setattr(_sizer, '_load_broker_positions_usd', lambda: dict(broker or {}))
    monkeypatch.setattr(_sizer, '_load_broker_positions_usd_with_class',
                        lambda: (dict(broker or {}), {}))     # never the real CLI
    monkeypatch.setattr(_sizer, '_apply_asset_corr_cap', lambda t, *a, **k: t)
    monkeypatch.setattr(_sizer, '_apply_benchmark_corr_removal', lambda t, b, nav: t)
    monkeypatch.setattr(_sizer, '_post_corr_cumsharpe_log', lambda line: h.lines.append(line))
    monkeypatch.setattr(_sizer, '_post_crypto_sizing_line', lambda line: h.lines.append(line))
    monkeypatch.setattr(_sizer, '_write_crypto_sizing_last_line', lambda line: h.written.append(line))
    monkeypatch.setattr(_sizer, '_write_equity_conviction_snapshot',
                        lambda **kw: h.snapshots.append(dict(kw)) or dict(kw))
    monkeypatch.setattr(_sizer, '_load_crypto_hold_state', lambda: hold or {'sleeve': None, 'tickers': {}})
    monkeypatch.setattr(_sizer, '_strategy_classes', lambda: dict(CLASSES))
    monkeypatch.setattr(_sizer, '_load_trade_factor_anchor', lambda default=None: 1000)

    def _flat(*a, **k):
        h.flatten.append(k.get('instrument_class'))
        return None
    monkeypatch.setattr(_sizer, '_maybe_flatten_zero_conviction', _flat)
    monkeypatch.setattr(_sizer, 'PER_TICKER_CAP_SHARPE_FRAC', 10.0)
    import execution.regime_param_resolver as _rpr
    monkeypatch.setattr(_rpr, 'size_scalars_for_regime', lambda r: dict((scalars or {}).get(r, {})))
    if scalars:
        monkeypatch.setenv('OPENCLAW_STRATEGY_SIZE_SCALAR', '1')
    import execution.strategy_similarity as _ss
    monkeypatch.setattr(_ss, 'load_groups', lambda r: None)
    kw = {}
    if crypto:
        kw = {'crypto_regime_state': CR_REGIME, 'crypto_params': cr_params or _params()}
    with _mock.patch('execution.strategy_weights.load_current', side_effect=_load_current), \
         _mock.patch('execution.benchmark_sleeve.load_benchmark_sleeve_ids',
                     return_value=(bench_sleeves if bench_sleeves is not None
                                   else {'S_beta_spy', 'S_beta_btc'})), \
         _mock.patch('execution.benchmark_sizing.regime_benchmark_sharpe_for_sizing', side_effect=_s_m):
        if sigs is None:
            sigs = [] if lane == 'eod' else [dict(x) for x in EQ_CARRIED]
        orders = _sizer.size_positions(signals=sigs, account_state=_account(nmbp), regime={'state': EQ_REGIME},
                                       run_date=date(2026, 11, 10), strategy_state={},
                                       regime_params=eq_params or _params(), confirmer=lambda p: {}, **kw)
    return orders, h


def targets(orders):
    return {o['ticker']: o['target_usd'] for o in orders if o['action'] not in ('close_long', 'close_short')}


def eq_t(orders):
    return {t: v for t, v in targets(orders).items() if t not in CRYPTO_TKRS}


def cr_t(orders):
    return {o['ticker']: o['target_usd'] for o in orders if o['ticker'] in CRYPTO_TKRS}


def shadow_lines(h, mode='shadow'):
    return [l for l in h.lines if l.startswith('crypto_sizing.%s[' % mode)]


# ── Review Focus 1 ───────────────────────────────────────────────────────────

def test_pooled_shadow_leaves_equity_targets_identical(monkeypatch):
    broker = {'BTC-USD': 5_000.0, 'ZZTA': 1_000.0}     # a held crypto position, flag unset
    base, h0 = run(monkeypatch, crypto=False, broker=broker)
    shadow, h1 = run(monkeypatch, crypto=True, broker=broker)
    assert base and shadow == base                       # full order dicts, not just targets
    assert not any(o['ticker'] in CRYPTO_TKRS for o in shadow)
    gross = LAM * NAV
    assert abs(targets(shadow)['ZZTA'] - gross * 2.6 / 6.1) < 1e-6
    assert shadow_lines(h0) == [] and h0.written == []
    lines = shadow_lines(h1)
    assert len(lines) == 1 and h1.written == lines
    ln = lines[0]
    assert ln.startswith('crypto_sizing.shadow[CRISIS]: S_m=0.80 n=2 ')
    assert 'stable_excluded=1' in ln and 'dropped=1' in ln and "bench=['BTC-USD']" in ln
    assert 'gross=0 ' not in ln and 'funding_bind=unknown' in ln
    # shadow loads crypto inputs EXPLICITLY (crypto universe) while the equity call is untouched
    eq_calls = [c for c in h1.loader_calls if c['strategy_ids'] is None]
    cr_calls = [c for c in h1.loader_calls if c['strategy_ids'] is not None]
    assert len(eq_calls) == 1 and eq_calls[0]['tradable_classes'] is None
    assert len(cr_calls) == 1 and cr_calls[0]['tradable_classes'] == ('crypto',)


def test_pooled_shadow_block_failure_is_fail_open(monkeypatch):
    base, _ = run(monkeypatch, crypto=False)
    monkeypatch.setattr(_sizer, '_crypto_pooled_block',
                        lambda **k: (_ for _ in ()).throw(RuntimeError('boom')))
    out, h = run(monkeypatch, crypto=True)
    assert out == base and shadow_lines(h) == []


def test_pooled_apply_emits_crypto_targets(monkeypatch):
    orders, h = run(monkeypatch, pooled=True, gross_frac=10.0, cr_budget='0')  # crypto beta budget OFF: pins the pre-11-18 geometry
    gross = LAM * NAV
    # pooled normaliser: Σ|w| = 6.1 (equity, rule C shadow) + 1.0 BTC + 1.2 ETH (hurdled 2.0-0.8)
    G = 6.1 + 2.2
    e, c = eq_t(orders), cr_t(orders)
    assert abs(e['ZZTA'] - gross * 2.6 / G) < 1e-6 and abs(e['SPY'] - gross * 2.0 / G) < 1e-6
    assert set(c) == {'BTC-USD', 'ETH-USD'}                  # SOL hurdled out, USDC excluded
    assert abs(c['BTC-USD'] - gross * 1.0 / G) < 1e-6
    assert abs(c['ETH-USD'] - gross * 1.2 / G) < 1e-6
    assert len(shadow_lines(h, 'apply')) == 1 and shadow_lines(h) == []
    # real emit path: the retired placeholder fields are no longer stamped
    assert orders
    assert all('ev' not in o and 'p_t1' not in o for o in orders)


def test_crypto_weights_read_crypto_regime_row(monkeypatch):
    orders, h = run(monkeypatch, pooled=True, s_m_cr=None, gross_frac=10.0)
    assert EQ_REGIME in h.load_current and CR_REGIME in h.load_current
    c = cr_t(orders)
    # S_cr_a's crypto row (2.0) sizes ETH, not its equity row (9.0); no hurdle (S_m None)
    assert abs(c['ETH-USD'] / c['BTC-USD'] - 2.0) < 1e-9
    assert abs(c['SOL-USD'] / c['BTC-USD'] - 0.5) < 1e-9
    cr_call = [x for x in h.loader_calls if x['strategy_ids'] is not None][0]
    assert cr_call['sids'] == {'S_beta_btc', 'S_cr_a', 'S_cr_b'}   # S_hi's crypto row ignored
    assert cr_call['strategy_ids'] == {'S_beta_btc', 'S_cr_a', 'S_cr_b'}


def test_crypto_min_acting_and_liquidity_from_crypto_params(monkeypatch):
    orders, h = run(monkeypatch, pooled=True, gross_frac=10.0, cr_params=_params(min_acting=2, liq=0.5))
    c = cr_t(orders)
    assert set(c) == {'BTC-USD'}          # ETH has one acting strategy < 2; the sleeve is exempt
    G = 6.1 + 1.0
    assert abs(c['BTC-USD'] - LAM * 0.5 * NAV * 1.0 / G) < 1e-6
    assert abs(eq_t(orders)['ZZTA'] - LAM * NAV * 2.6 / G) < 1e-6   # equity keeps its own liq/min_acting


# ── Review Focus 3 (per-class hurdle) ───────────────────────────────────────

def test_per_class_hurdle_uses_each_s_m(monkeypatch):
    orders, h = run(monkeypatch, pooled=True, bench_flag=True, s_m_eq=2.0, s_m_cr=0.8, gross_frac=10.0,
                    cr_budget='0')  # crypto beta budget OFF: pins the pre-11-18 geometry
    e, c = eq_t(orders), cr_t(orders)
    G = (2.0 + 0.6) + (1.0 + 1.2)     # SPY + ZZTA(2.6-2.0) ; BTC + ETH(2.0-0.8)
    assert 'ZZTB' not in e and 'SOL-USD' not in c
    assert abs(e['ZZTA'] - LAM * NAV * 0.6 / G) < 1e-6
    assert abs(c['ETH-USD'] - LAM * NAV * 1.2 / G) < 1e-6


def test_negative_s_m_crypto_floors_hurdle_at_zero(monkeypatch):
    orders, h = run(monkeypatch, pooled=True, s_m_cr=-0.7, gross_frac=10.0)
    c = cr_t(orders)
    assert abs(c['ETH-USD'] / c['BTC-USD'] - 2.0) < 1e-9     # alts keep raw conviction, never boosted
    assert abs(c['SOL-USD'] / c['BTC-USD'] - 0.5) < 1e-9
    assert all(v >= 0 for v in c.values())
    assert 'S_m=-0.70' in shadow_lines(h, 'apply')[0]


# ── caps ────────────────────────────────────────────────────────────────────

def test_crypto_gross_cap_and_bench_cap(monkeypatch):
    orders, h = run(monkeypatch, pooled=True, btc_frac=0.10, gross_frac=0.30, cr_budget='0')  # crypto beta budget OFF: pins the pre-11-18 geometry
    c = cr_t(orders)
    G = 6.1 + 2.2
    eth_raw = LAM * NAV * 1.2 / G                    # 28.9k
    btc = 0.10 * NAV                                 # 24.1k raw -> 10k by the BTC D-4' clamp
    # gross cap after the clamp: the acting sleeve's BTC is PROTECTED, the alts
    # absorb the whole shave first (2026-11-18; was pro-rata)
    assert abs(c['BTC-USD'] - btc) < 1e-6 and abs(c['ETH-USD'] - (0.30 * NAV - btc)) < 1e-6
    assert abs(sum(abs(v) for v in c.values()) - 0.30 * NAV) < 1e-6
    ln = shadow_lines(h, 'apply')[0]
    assert 'cap_shaved=%.0f' % (btc + eth_raw - 0.30 * NAV) in ln


# ── Review Focus 5 ──────────────────────────────────────────────────────────

def test_hold_flat_zeroes_crypto_targets_only(monkeypatch):
    broker = {'BTC-USD': 5_000.0}
    ref, _ = run(monkeypatch, pooled=True, broker=broker, gross_frac=10.0)
    held, h = run(monkeypatch, pooled=True, broker=broker, gross_frac=10.0,
                  hold={'sleeve': {'since': '2026-11-10T00:00:00Z', 'reason': 'T4a'}, 'tickers': {}})
    assert eq_t(held) == eq_t(ref)                                  # equities unaffected
    cr = [o for o in held if o['ticker'] in CRYPTO_TKRS]
    assert all(o['target_usd'] == 0.0 for o in cr)                  # sleeve included
    assert any(o['ticker'] == 'BTC-USD' for o in cr)                # held BTC is brought to 0
    assert not any(o['ticker'] == 'ETH-USD' and o['target_usd'] for o in held)
    assert 'hold=1' in shadow_lines(h, 'apply')[0]


# ── Review Focus 4 ──────────────────────────────────────────────────────────

def test_funding_pass_scales_crypto_only(monkeypatch):
    ref, _ = run(monkeypatch, pooled=True, gross_frac=10.0, btc_frac=10.0)
    bound, h = run(monkeypatch, pooled=True, gross_frac=10.0, btc_frac=10.0, nmbp=20_000.0)
    assert eq_t(bound) == eq_t(ref)
    c0, c1 = cr_t(ref), cr_t(bound)
    g0 = sum(abs(v) for v in c0.values())
    assert abs(sum(abs(v) for v in c1.values()) - 20_000.0) < 1e-6
    for t in c0:
        assert abs(c1[t] - c0[t] * 20_000.0 / g0) < 1e-6
    assert 'funding_bind=%.0f' % (g0 - 20_000.0) in shadow_lines(h, 'apply')[0]


# ── zero-conviction flatten per class ───────────────────────────────────────

def test_zero_conviction_flatten_per_class(monkeypatch):
    monkeypatch.setenv('OPENCLAW_EOD_RECONCILE', '1')
    monkeypatch.setenv('OPENCLAW_EOD_SIGNAL_REGISTER', '1')
    monkeypatch.setenv('OPENCLAW_FLATTEN_ON_ZERO_CONVICTION', '1')
    monkeypatch.delenv('OPENCLAW_INTRADAY_REDEPLOY', raising=False)
    monkeypatch.setattr(_sizer, '_load_broker_positions_usd',
                        lambda: {'AAPL': 1_000.0, 'BTC-USD': 500.0})
    monkeypatch.setattr(_sizer, '_post_flatten_alert', lambda *a, **k: None)
    seen = []
    monkeypatch.setattr(_sizer, '_emit_orders_from_targets',
                        lambda *a, broker=None, **k: seen.append(dict(broker)) or ['x'])
    active = [{'strategy_id': 's', 'ticker': 'T%d' % i} for i in range(_sizer.SIGNAL_SET_MIN_FLOOR)]
    args = (active, EQ_REGIME, {}, NAV, None, None, {}, {}, {}, _account(), [])
    monkeypatch.delenv(POOL_ENV, raising=False)
    assert _sizer._maybe_flatten_zero_conviction(*args, instrument_class='equity') == ['x']
    assert seen[-1] == {'AAPL': 1_000.0}
    assert _sizer._maybe_flatten_zero_conviction(*args, instrument_class='crypto') is None  # legacy lane owns it
    assert _sizer._maybe_flatten_zero_conviction(*args) == ['x']                           # None = today
    assert seen[-1] == {'AAPL': 1_000.0, 'BTC-USD': 500.0}
    monkeypatch.setenv(POOL_ENV, '1')
    assert _sizer._maybe_flatten_zero_conviction(*args, instrument_class='crypto') == ['x']
    assert seen[-1] == {'BTC-USD': 500.0}


def test_equity_empty_apply_emits_crypto_and_holds_equity(monkeypatch):
    # the lone equity name fails the EQUITY acting gate (min_acting=2); crypto keeps min_acting=1
    broker = {'ZZTB': 2_000.0, 'BTC-USD': 1_000.0}
    orders, h = run(monkeypatch, pooled=True, gross_frac=10.0, eq_params=_params(min_acting=2),
                    eq_carried=[_carried('S_lo', 'ZZTB')], broker=broker, cr_budget='0')  # crypto beta budget OFF: pins the pre-11-18 geometry
    assert h.flatten == ['equity']                                   # per-class equity flatten asked
    assert not any(o['ticker'] == 'ZZTB' for o in orders)            # equity HELD (flatten not armed)
    c = cr_t(orders)
    assert set(c) == {'BTC-USD', 'ETH-USD'}
    G = 2.2                                                          # crypto absorbs the whole normaliser
    assert abs(c['ETH-USD'] - LAM * NAV * 1.2 / G) < 1e-6
    assert abs(c['BTC-USD'] - 0.25 * NAV) < 1e-6                     # BTC D-4' clamp (raw 90.9k)


def test_shadow_equity_empty_still_logs_crypto_line(monkeypatch):
    kw = dict(eq_params=_params(min_acting=2), eq_carried=[_carried('S_lo', 'ZZTB')],
              broker={'ZZTB': 2_000.0, 'BTC-USD': 1_000.0})
    base, _ = run(monkeypatch, crypto=False, **kw)
    out, h = run(monkeypatch, crypto=True, **kw)
    assert out == base == []
    assert len(shadow_lines(h)) == 1
    assert h.flatten == [None]                                        # today's whole-book call, unchanged
    assert 'n=2' in shadow_lines(h)[0]


# ── loader scoping ─────────────────────────────────────────────────────────

class _Cur:
    def __init__(self, log): self.log = log
    def execute(self, sql, args=None): self.log.append((sql, args))
    def fetchall(self): return []
    def __enter__(self): return self
    def __exit__(self, *a): return False


class _Conn:
    def __init__(self, log): self.log = log
    def cursor(self, *a, **k): return _Cur(self.log)
    def __enter__(self): return self
    def __exit__(self, *a): return False


def test_carried_loader_strategy_ids_scope_query_and_gap_audit(monkeypatch):
    import psycopg2
    log, classes = [], []
    monkeypatch.setenv('POSTGRES_URI', 'postgresql://fake/fake')
    monkeypatch.setattr(psycopg2, 'connect', lambda *a, **k: _Conn(log))
    def classes_append(c):
        classes.append(c); return set()
    monkeypatch.setattr(_sizer, 'load_tradable_symbols', lambda c, classes=None: classes_append(classes))
    w = {'S_beta_btc': 1.0, 'S_cr_a': 2.0, 'S_hi': 3.0}
    _sizer._load_approved_carried_signals(w, {}, regime_state=CR_REGIME,
                                          strategy_ids={'S_beta_btc', 'S_cr_a', 'S_cr_x'},
                                          tradable_classes=('crypto',))
    main_sql, main_args = log[0]
    assert sorted(main_args[2]) == ['S_beta_btc', 'S_cr_a']          # S_hi filtered out
    gap_sql, gap_args = log[1]
    assert 'AND es.strategy_id = ANY(%s)' in gap_sql
    assert gap_args[-1] == ['S_beta_btc', 'S_cr_a', 'S_cr_x']
    assert classes == [('crypto',)]
    log.clear(); classes.clear()
    _sizer._load_approved_carried_signals(w, {}, regime_state=EQ_REGIME)   # equity: unscoped, as today
    assert 'AND es.strategy_id = ANY(%s)' not in log[1][0] and len(log[1][1]) == 5
    assert classes == [('us_equity',)]


# ── production same-day lane (active-window loader) ─────────────────────────

def test_sameday_lane_shadow_identical_and_apply_emits(monkeypatch):
    broker = {'BTC-USD': 5_000.0, 'ZZTA': 1_000.0}
    base, _ = run(monkeypatch, crypto=False, broker=broker, lane='sameday')
    shadow, h = run(monkeypatch, crypto=True, broker=broker, lane='sameday')
    assert base and shadow == base
    assert not any(o['ticker'] in CRYPTO_TKRS for o in shadow)
    assert all(c.get('lane') == 'window' for c in h.loader_calls)
    cr_calls = [c for c in h.loader_calls if c['strategy_ids'] is not None]
    assert len(cr_calls) == 1 and cr_calls[0]['tradable_classes'] == ('crypto',)
    assert cr_calls[0]['regime_state'] is None          # rows carry the equity stamp (engine.write_signals)
    assert len(shadow_lines(h)) == 1 and 'n=2' in shadow_lines(h)[0]
    applied, h2 = run(monkeypatch, crypto=True, pooled=True, gross_frac=10.0, broker=broker, lane='sameday')
    assert set(cr_t(applied)) == {'BTC-USD', 'ETH-USD'}
    assert len(shadow_lines(h2, 'apply')) == 1


# ── fix round 1 ─────────────────────────────────────────────────────────────

def test_funding_pass_constrains_net_new_buying_only(monkeypatch):
    # held BTC 10k; pooled BTC target clamped to 25k by the D-4' cap (raw 24.1k ⇒ use btc_frac 0.12)
    broker = {'BTC-USD': 10_000.0}
    ref, _ = run(monkeypatch, pooled=True, gross_frac=10.0, btc_frac=0.12, broker=broker)
    c0 = cr_t(ref)                                     # BTC 12k (clamped), ETH ~28.9k new
    bound, h = run(monkeypatch, pooled=True, gross_frac=10.0, btc_frac=0.12, broker=broker, nmbp=1_000.0)
    c1 = cr_t(bound)
    demand = (c0['BTC-USD'] - 10_000.0) + c0['ETH-USD']
    k = 1_000.0 / demand
    assert abs(c1['BTC-USD'] - (10_000.0 + (c0['BTC-USD'] - 10_000.0) * k)) < 1e-6
    assert abs(c1['ETH-USD'] - c0['ETH-USD'] * k) < 1e-6
    assert c1['BTC-USD'] > 10_000.0                    # never sells a position the book grows
    assert eq_t(bound) == eq_t(ref)
    assert 'funding_bind=%.0f' % (demand - 1_000.0) in shadow_lines(h, 'apply')[0]


def test_crypto_targets_long_only(monkeypatch):
    cr = [_carried('S_beta_btc', 'BTC-USD'), _carried('S_cr_a', 'ETH-USD'),
          _carried('S_cr_b', 'SOL-USD', direction='SHORT')]
    orders, h = run(monkeypatch, pooled=True, s_m_cr=None, gross_frac=10.0, cr_carried=cr)
    c = cr_t(orders)
    assert c.get('SOL-USD', 0.0) == 0.0 and all(v >= 0 for v in c.values())
    assert 'short_clamped=1' in shadow_lines(h, 'apply')[0]
    # equity shorts untouched: an equity SHORT keeps its sign
    eqc = [_carried('S_beta_spy', 'SPY'), _carried('S_hi', 'ZZTA', direction='SHORT')]
    orders2, _ = run(monkeypatch, pooled=True, s_m_cr=None, gross_frac=10.0, cr_carried=cr, eq_carried=eqc)
    assert eq_t(orders2)['ZZTA'] < 0


@pytest.mark.parametrize('case', ['no_weights', 'no_approved', 'sameday_empty_handoff'])
def test_equity_early_returns_still_run_the_crypto_block(monkeypatch, case):
    kw = {'no_weights': dict(eq_rows=[]),
          'no_approved': dict(eq_carried=[]),
          'sameday_empty_handoff': dict(lane='sameday', sigs=[])}[case]
    base, h0 = run(monkeypatch, crypto=False, **kw)
    assert base == [] and shadow_lines(h0) == []            # crypto None ⇒ identical early return
    shadow, h1 = run(monkeypatch, crypto=True, **kw)
    assert shadow == [] and len(shadow_lines(h1)) == 1 and 'n=2' in shadow_lines(h1)[0]
    applied, h2 = run(monkeypatch, crypto=True, pooled=True, gross_frac=10.0,
                      broker={'ZZTA': 1_000.0}, **kw)
    assert set(cr_t(applied)) == {'BTC-USD', 'ETH-USD'}
    assert not any(o['ticker'] == 'ZZTA' for o in applied)  # equities HELD on a data-absent day
    assert len(shadow_lines(h2, 'apply')) == 1


class _LCur:
    def __init__(self, regime_row): self.q, self.regime_row = '', regime_row
    def execute(self, sql, args=None): self.q = sql
    def fetchone(self): return self.regime_row if 'market_regime' in self.q else None
    def fetchall(self): return []
    def close(self): pass


class _LConn:
    def __init__(self, regime_row): self.regime_row = regime_row
    def cursor(self, *a, **k): return _LCur(self.regime_row)
    def close(self): pass
    def rollback(self): pass


def _live_env(monkeypatch, *, account='ok', regime_row=None, crypto=(CR_REGIME, {'liquidity_param': 1.0}),
              sizer=None):
    """Same-day live wrapper on an EMPTY handoff; returns (drv, size calls, posts)."""
    import execution.regime_blended_sizer_live as drv
    import execution.pooled_sizing as _ps
    import execution.alpaca_trader as _at
    import execution.pipeline_orchestrator as _po
    monkeypatch.setenv('POSTGRES_URI', 'postgresql://test/test')
    monkeypatch.delenv('OPENCLAW_EOD_SIGNAL_REGISTER', raising=False)
    monkeypatch.delenv('OPENCLAW_SAMEDAY_SIGNAL_TARGET', raising=False)
    monkeypatch.setattr(drv.psycopg2, 'connect', lambda *a, **k: _LConn(regime_row))
    monkeypatch.setattr(_at, '_alpaca_session', lambda: object(), raising=False)
    acct = {'equity': NAV, 'regt_buying_power': 2 * NAV, 'long_market_value': 0.0, 'cash': NAV}
    if account == 'violation':
        acct['trading_blocked'] = True

    def _fetch(sess):
        if account == 'fail':
            raise RuntimeError('alpaca down')
        return dict(acct)
    monkeypatch.setattr(_at, '_fetch_account_state', _fetch, raising=False)
    monkeypatch.setattr(drv, '_account_state_violations',
                        lambda a, params=None: ['trading_blocked=true'] if a.get('trading_blocked') else [])
    posts = []
    monkeypatch.setattr(_po, 'post_channel', lambda *a, **k: posts.append(a))
    monkeypatch.setattr(drv, 'read_handoff', lambda *a, **k: {'regime': {'state': 'LOW_VOL'}, 'signals': []})
    monkeypatch.setattr(sys, 'argv', ['regime_blended_sizer_live', '--date', '2026-11-10'])
    calls = []
    monkeypatch.setattr(drv, 'size_positions', sizer or (lambda **k: calls.append(k) or []))
    monkeypatch.setattr(_ps, 'load_crypto_regime_and_params', lambda conn=None: crypto)
    return drv, calls, posts


def test_live_empty_handoff_without_crypto_regime_is_todays_return(monkeypatch):
    drv, calls, posts = _live_env(monkeypatch, crypto=(None, None))
    monkeypatch.delenv(POOL_ENV, raising=False)
    assert drv.main() == 0 and calls == [] and posts == []


def test_live_empty_handoff_shadow_sizes_crypto_only(monkeypatch, capsys):
    monkeypatch.delenv(POOL_ENV, raising=False)
    drv, calls, posts = _live_env(monkeypatch)         # NO market_regime row: pre-change this day exited 0
    assert drv.main() == 0 and posts == []
    assert len(calls) == 1 and calls[0]['signals'] == [] and calls[0]['crypto_regime_state'] == CR_REGIME


@pytest.mark.parametrize('account,reason', [('fail', 'account_fetch'), ('violation', 'account_state')])
def test_live_empty_handoff_shadow_failures_are_silent(monkeypatch, capsys, account, reason):
    monkeypatch.delenv(POOL_ENV, raising=False)
    drv, calls, posts = _live_env(monkeypatch, account=account)
    assert drv.main() == 0
    assert posts == [] and calls == []
    assert 'crypto_sizing.shadow: skipped (reason=%s)' % reason in capsys.readouterr().out


def test_live_empty_handoff_shadow_sizer_error_is_silent(monkeypatch, capsys):
    monkeypatch.delenv(POOL_ENV, raising=False)
    def boom(**k): raise RuntimeError('x')
    drv, _, posts = _live_env(monkeypatch, sizer=boom)
    assert drv.main() == 0 and posts == []
    assert 'crypto_sizing.shadow: skipped (reason=error:RuntimeError)' in capsys.readouterr().out


def test_live_empty_handoff_apply_runs_full_path_with_alerts(monkeypatch):
    monkeypatch.setenv(POOL_ENV, '1')
    drv, calls, posts = _live_env(monkeypatch, regime_row={'state': 'LOW_VOL'})
    assert drv.main() == 0 and len(calls) == 1 and calls[0]['crypto_regime_state'] == CR_REGIME
    drv, calls, posts = _live_env(monkeypatch, regime_row={'state': 'LOW_VOL'}, account='fail')
    drv.main()
    assert calls == [] and len(posts) == 1 and 'ABORT' in posts[0][1]   # crypto orders need the account


def test_empty_signals_with_crypto_regime_never_consumes_force_fire_key(monkeypatch):
    fired = []
    monkeypatch.delenv('OPENCLAW_EOD_SIGNAL_REGISTER', raising=False)
    monkeypatch.delenv('OPENCLAW_SAMEDAY_SIGNAL_TARGET', raising=False)
    monkeypatch.delenv(POOL_ENV, raising=False)
    monkeypatch.setattr(_sizer, '_check_force_fire_flag', lambda: fired.append(1) or False)
    alone = []
    monkeypatch.setattr(_sizer, '_crypto_alone_orders', lambda *a, **k: alone.append(a) or [])
    out = _sizer.size_positions(signals=[], account_state=_account(), regime={'state': EQ_REGIME},
                                run_date=date(2026, 11, 10), strategy_state={}, regime_params=_params(),
                                crypto_regime_state=CR_REGIME, crypto_params=_params())
    assert out == [] and fired == [] and len(alone) == 1
    # no crypto regime ⇒ today's behaviour (the check runs, then the empty return)
    out = _sizer.size_positions(signals=[], account_state=_account(), regime={'state': EQ_REGIME},
                                run_date=date(2026, 11, 10), strategy_state={}, regime_params=_params())
    assert out == [] and fired == [1] and len(alone) == 1


# ── fix round 2 ─────────────────────────────────────────────────────────────

BROKER_MIX = {'BTC-USD': 5_000.0, 'ETH-USD': 2_000.0, 'ZZTA': 1_000.0}


def test_flag_on_block_failure_holds_crypto(monkeypatch, caplog):
    import logging
    base, _ = run(monkeypatch, crypto=False, broker=BROKER_MIX)          # flag unset, equity-only
    monkeypatch.setattr(_sizer, '_crypto_pooled_block',
                        lambda **k: (_ for _ in ()).throw(RuntimeError('boom')))
    with caplog.at_level(logging.WARNING, logger='execution.regime_blended_sizer'):
        out, _ = run(monkeypatch, crypto=True, pooled=True, broker=BROKER_MIX)
    assert not any(o['ticker'] in CRYPTO_TKRS for o in out)                # no orphan close of crypto
    assert out == base
    assert 'crypto_sizing: block unavailable (reason=block_failed) — crypto HELD' in caplog.text


def test_flag_on_without_crypto_regime_holds_crypto(monkeypatch, caplog):
    import logging
    base, _ = run(monkeypatch, crypto=False, broker=BROKER_MIX)
    with caplog.at_level(logging.WARNING, logger='execution.regime_blended_sizer'):
        out, _ = run(monkeypatch, crypto=False, pooled=True, broker=BROKER_MIX)
    assert not any(o['ticker'] in CRYPTO_TKRS for o in out) and out == base
    assert 'reason=no_crypto_regime' in caplog.text


def test_flag_on_without_crypto_regime_flatten_is_equity_scoped(monkeypatch):
    kw = dict(eq_params=_params(min_acting=2), eq_carried=[_carried('S_lo', 'ZZTB')], broker=BROKER_MIX)
    _, h0 = run(monkeypatch, crypto=False, **kw)
    assert h0.flatten == [None]                                           # flag unset: unchanged call
    _, h1 = run(monkeypatch, crypto=False, pooled=True, **kw)
    assert h1.flatten == ['equity']


def test_stable_excluded_counts_tickers(monkeypatch):
    cr = CR_CARRIED + [_carried('S_cr_b', 'USDC-USD'), _carried('S_beta_btc', 'USDT-USD')]
    _, h = run(monkeypatch, cr_carried=cr)
    assert 'stable_excluded=2' in shadow_lines(h)[0]                      # USDC (2 rows) + USDT


def test_shadow_line_eq_scale_ratio(monkeypatch):
    _, h = run(monkeypatch, cr_budget='0')
    assert 'eq_scale_ratio=%.4f' % (6.1 / (6.1 + 2.2)) in shadow_lines(h)[0]
    _, h1 = run(monkeypatch)                          # budget ON: BTC +1.30 pool, Σ crypto conserved = 3.5
    assert 'eq_scale_ratio=%.4f' % (6.1 / (6.1 + 3.5)) in shadow_lines(h1)[0]


def test_pooled_attribution_uses_size_scalar_adjusted_weights(monkeypatch):
    orders, _ = run(monkeypatch, pooled=True, s_m_cr=None, gross_frac=10.0,
                    scalars={CR_REGIME: {'S_cr_a': 0.5}})
    eth = [o for o in orders if o['ticker'] == 'ETH-USD'][0]
    contrib = {c['strategy_id']: c['contribution'] for c in eth['contributions']}
    assert abs(contrib['S_cr_a'] - 1.0) < 1e-9                            # 2.0 × 0.5, what sized it


# ── final-review fix wave ───────────────────────────────────────────────────

def test_account_breaker_halt_passes_crypto_targets_through(monkeypatch):
    out = _sizer._apply_account_breaker_gate({'BTC-USD': 1_000.0, 'ZZTA': 500.0}, {}, halted=True)
    assert out['BTC-USD'] == 1_000.0                  # crypto: own Phase 2 breaker
    assert 'ZZTA' not in out                          # equity open still refused


def test_macro_event_gate_skips_crypto(monkeypatch):
    monkeypatch.setenv('OPENCLAW_EVENT_GATE', '1')
    out = _sizer._apply_macro_event_gate({'BTC-USD': 1_000.0, 'ZZTA': 500.0}, {},
                                         session=date(2026, 11, 12), events='FOMC_DECISION')
    assert out.get('BTC-USD') == 1_000.0 and 'ZZTA' not in out


def test_entry_hygiene_skips_crypto(monkeypatch):
    monkeypatch.setenv('OPENCLAW_ENTRY_HYGIENE', '1')
    out = _sizer._apply_entry_hygiene_gate(
        {'BTC-USD': 1_000.0, 'ZZTA': 500.0}, {}, stopouts={}, liq={}, params={},
        premarket_vetoes={'BTC-USD', 'ZZTA'}, risk_exits={},
        ownership_blocked=set(), ownership_cycle_date=None, ownership_enforcing=False)
    assert out.get('BTC-USD') == 1_000.0 and not out.get('ZZTA')


def test_btc_clamped_by_ticker_without_the_sleeve(monkeypatch):
    cr = [_carried('S_cr_a', 'BTC-USD')]            # alpha-only BTC, no S_beta_btc contributor
    orders, h = run(monkeypatch, pooled=True, s_m_cr=None, gross_frac=10.0, cr_carried=cr)
    raw = LAM * NAV * 2.0 / (6.1 + 2.0)                # 49.4k ≈ 0.49·NAV
    assert abs(cr_t(orders)['BTC-USD'] - 0.25 * NAV) < 1e-6
    assert 'btc_clamped_usd=%.0f' % (raw - 0.25 * NAV) in shadow_lines(h, 'apply')[0]


class _PCur:
    def __init__(self): self.q = ''
    def execute(self, sql, args=None): self.q = sql
    def fetchone(self):
        if 'corr_cumsharpe_log_until' in self.q:
            return ('2026-09-12',)                     # gate EXPIRED
        if 'botjohn-log' in self.q:
            return ('https://discord.example/webhook',)
        return None
    def __enter__(self): return self
    def __exit__(self, *a): return False


class _PConn:
    def cursor(self, *a, **k): return _PCur()
    def __enter__(self): return self
    def __exit__(self, *a): return False


def test_crypto_line_posts_with_the_corr_cumsharpe_gate_expired(monkeypatch):
    import psycopg2
    import urllib.request as _ur
    monkeypatch.setenv('POSTGRES_URI', 'postgresql://fake/fake')
    monkeypatch.setattr(psycopg2, 'connect', lambda *a, **k: _PConn())
    sent = []

    class _Resp:
        def read(self): return b''
    monkeypatch.setattr(_ur, 'urlopen', lambda req, timeout=None: sent.append(req) or _Resp())
    _sizer._post_corr_cumsharpe_log('corr_cumsharpe.live[X]: ...')
    assert sent == []                                  # the equity diag line is gated off
    _sizer._post_crypto_sizing_line('crypto_sizing.shadow[CRISIS]: S_m=0.10 n=1')
    assert len(sent) == 1 and b'crypto_sizing.shadow[CRISIS]' in sent[0].data
    assert sent[0].get_header('User-agent') == 'fundjohn-sizer/1.0'


# ── BTC sleeve floor + crypto beta budget (2026-11-18) ─────────────────────

def _top_usd(line, ticker):
    """USD of `ticker` in the line's top=[...] list (0.0 when absent)."""
    import ast
    body = line.split(' top=', 1)[1]
    lst = body[:body.index(']') + 1]
    return float(dict(ast.literal_eval(lst)).get(ticker, 0.0))


def _block_res(monkeypatch, **kw):
    """Run the harness and capture the crypto block's return dict."""
    seen = []
    real = _sizer._crypto_pooled_block
    monkeypatch.setattr(_sizer, '_crypto_pooled_block',
                        lambda **k: seen.append(real(**k)) or seen[-1])
    orders, h = run(monkeypatch, **kw)
    return orders, h, seen[-1]


def test_floor_applies_with_negative_s_m_and_no_weight_row(monkeypatch):
    # sleeve weight row absent (S_m<0 -> weight 0), only the sleeve signal present
    _, h, res = _block_res(monkeypatch, s_m_cr=-0.4, cr_rows=[_row('S_cr_a', 2.0)],
                           cr_carried=[_carried('S_beta_btc', 'BTC-USD')])
    line = h.written[-1]
    assert 'floor_usd=' in line and " top=[('BTC-USD', " in line
    btc = _top_usd(line, 'BTC-USD')
    assert abs(btc - 0.10 * NAV) < 1.0
    assert abs(res['floor_usd'] - btc) < 1.0 and 'floor_usd=%.0f' % res['floor_usd'] in line
    assert res['sleeve_acting'] is True and res['empty_reason'] is None
    # the production loaders query by the weight-map KEYS: the weightless
    # sleeve id must be handed to them (the stub itself ignores the map)
    cr_call = [c for c in h.loader_calls if c['strategy_ids'] is not None][-1]
    assert 'S_beta_btc' in cr_call['sids'] and 'lane' not in cr_call


def test_floor_applies_with_no_weight_row_on_the_window_lane(monkeypatch):
    _, h, res = _block_res(monkeypatch, lane='window', s_m_cr=-0.4, cr_rows=[_row('S_cr_a', 2.0)],
                           cr_carried=[_carried('S_beta_btc', 'BTC-USD')])
    cr_call = [c for c in h.loader_calls if c['strategy_ids'] is not None][-1]
    assert cr_call.get('lane') == 'window' and 'S_beta_btc' in cr_call['sids']
    btc = _top_usd(h.written[-1], 'BTC-USD')
    assert abs(btc - 0.10 * NAV) < 1.0 and abs(res['floor_usd'] - btc) < 1.0
    assert res['sleeve_acting'] is True and res['empty_reason'] is None


def test_floor_conserves_lambda_nav_under_pooling(monkeypatch):
    orders, h = run(monkeypatch, pooled=True, s_m_cr=0.8, btc_frac=10.0, gross_frac=10.0)
    eq_gross = sum(abs(o['target_usd']) for o in orders if o['ticker'] not in CRYPTO_TKRS)
    cr_gross = sum(abs(o['target_usd']) for o in orders if o['ticker'] in CRYPTO_TKRS)
    assert abs(eq_gross + cr_gross - LAM * NAV) < 1.0
    assert _top_usd(h.written[-1], 'BTC-USD') >= 0.10 * NAV - 1.0


def test_floor_is_independent_of_the_crypto_liquidity_dampener(monkeypatch):
    # The floor leg is a beta allocation: with the sleeve as the only crypto row it lands
    # at exactly 0.10·NAV whether crypto liq is 1.0 or 0.5, the pool stays λ·NAV, and
    # equity keeps 1 − f/(λ·liq_eq) = 0.95 of its weight (LAM=2). Before the fix the
    # 11-20 live line showed eq_scale_ratio=0.8000 under crypto CRISIS liq 0.5.
    for liq in (1.0, 0.5):
        rows = [_row('S_beta_btc', 0.05)]
        orders, h, res = _block_res(monkeypatch, pooled=True, s_m_cr=0.8, cr_rows=rows,
                                    btc_frac=10.0, gross_frac=10.0, cr_budget='0',
                                    cr_params=_params(liq=liq))
        assert abs(cr_t(orders)['BTC-USD'] - 0.10 * NAV) < 1.0, liq
        eq_gross = sum(abs(v) for t, v in targets(orders).items() if t not in CRYPTO_TKRS)
        assert abs(eq_gross + cr_t(orders)['BTC-USD'] - LAM * NAV) < 1.0, liq
        assert 'eq_scale_ratio=0.9500' in h.written[-1], (liq, h.written[-1])
        assert 0.05 * NAV < res['floor_usd'] < 0.10 * NAV   # top-up over ~1.6k own conviction


def test_floor_no_cliff_when_own_conviction_sits_between_floor_weight_and_boundary(monkeypatch):
    # crypto liq 0.5: own BTC conviction priced at the crypto scale lands between 5 and
    # 10 % NAV ⇒ the floor still binds at exactly 0.10·NAV; above the boundary own wins
    # and BTC follows own dollars (> 0.10·NAV). Before this fix the band landed at 5–10 %.
    # harness LAM=2, E≈6.1: w_f≈0.32; own dollars w/(E+w) cross 0.10·NAV at w≈0.68
    seen = {}
    for wt in (0.3, 0.6, 1.4):
        rows = [_row('S_beta_btc', wt)]
        orders, h, res = _block_res(monkeypatch, pooled=True, s_m_cr=0.8, cr_rows=rows,
                                    btc_frac=50.0, gross_frac=50.0, cr_budget='0',
                                    cr_params=_params(liq=0.5))
        seen[wt] = (cr_t(orders)['BTC-USD'], res['floor_usd'])
    assert abs(seen[0.3][0] - 0.10 * NAV) < 1.0 and seen[0.3][1] > 0   # below w_f: injected
    assert abs(seen[0.6][0] - 0.10 * NAV) < 1.0 and seen[0.6][1] > 0   # between w_f and boundary: still 10 %
    assert seen[1.4][0] > 0.10 * NAV + 1.0 and seen[1.4][1] == 0.0      # own conviction wins


def test_floor_injected_when_own_conviction_is_below_frac(monkeypatch):
    # tiny sleeve weight: own BTC ≈ 1.2k, floor lifts it to exactly 0.10·NAV in apply mode
    rows = [_row('S_beta_btc', 0.05), _row('S_cr_a', 2.0), _row('S_cr_b', 0.5)]
    orders, h, res = _block_res(monkeypatch, pooled=True, s_m_cr=0.8, cr_rows=rows,
                                btc_frac=10.0, gross_frac=10.0, cr_budget='0')
    assert abs(cr_t(orders)['BTC-USD'] - 0.10 * NAV) < 1.0
    assert res['floor_usd'] > 0 and 'floor_usd=%.0f' % res['floor_usd'] in h.written[-1]
    eq_gross = sum(abs(v) for t, v in targets(orders).items() if t not in CRYPTO_TKRS)
    assert abs(eq_gross + sum(cr_t(orders).values()) - LAM * NAV) < 1.0


def test_floor_inactive_without_sleeve_signal(monkeypatch):
    _, h, res = _block_res(monkeypatch, cr_carried=[_carried('S_cr_a', 'ETH-USD')])
    assert ' floor_usd=0 ' in h.written[-1] + ' '
    assert res['sleeve_acting'] is False and res['floor_usd'] == 0.0


def test_floor_bounded_by_btc_clamp_and_hold_flat(monkeypatch):
    _, h = run(monkeypatch, min_frac=0.25, btc_frac=0.25)
    assert _top_usd(h.written[-1], 'BTC-USD') <= 0.25 * NAV + 1.0
    _, h2 = run(monkeypatch, hold={'sleeve': {'since': 1}, 'tickers': {}})
    assert 'hold=1' in h2.written[-1] and "('BTC-USD'" not in h2.written[-1].split('top=')[1]


def test_floor_scaled_by_funding_pass(monkeypatch):
    _, h = run(monkeypatch, nmbp=2_000.0)
    assert _top_usd(h.written[-1], 'BTC-USD') <= 2_000.0 + 1.0 and 'funding_bind=' in h.written[-1]


def test_gross_cap_shaves_alts_before_btc(monkeypatch):
    _, h = run(monkeypatch, gross_frac=0.12, min_frac=0.10, cr_budget='0',
               cr_rows=[_row('S_beta_btc', 0.05), _row('S_cr_a', 2.0), _row('S_cr_b', 0.5)])
    assert abs(_top_usd(h.written[-1], 'BTC-USD') - 0.10 * NAV) < 1.0


def test_crypto_beta_budget_flag_and_pool_on_line(monkeypatch):
    s_m = 0.8
    # pool = Σ over non-bench crypto tickers of min(|S_adj|, S_m); with no
    # similarity matrix (load_groups stubbed None) S_adj = the raw crypto-regime
    # weights of the loaded, non-stable tickers: ETH (S_cr_a) and SOL (S_cr_b)
    w = {r['strategy_id']: r['daily_weight'] for r in CR_ROWS}
    expected = min(abs(w['S_cr_a']), s_m) + min(abs(w['S_cr_b']), s_m)
    assert '%.2f' % expected == '1.30'
    _, h, res = _block_res(monkeypatch, s_m_cr=s_m, cr_budget='1')
    assert 'pool=%.2f' % expected in h.written[-1] and abs(res['pool'] - expected) < 1e-9
    _, h0 = run(monkeypatch, s_m_cr=s_m, cr_budget='0')
    assert 'pool=0.00' in h0.written[-1]
    monkeypatch.setenv(bz.BETA_BUDGET_ENV, '0')                  # SPY flag off must not disable the crypto budget
    assert 'pool=%.2f' % expected in run(monkeypatch, s_m_cr=s_m, cr_budget='1')[1].written[-1]


def test_equity_empty_floor_is_capped_not_nan(monkeypatch):
    _, h = run(monkeypatch, eq_carried=[], s_m_cr=-0.4, cr_rows=[_row('S_cr_a', 2.0)],
               cr_carried=[_carried('S_beta_btc', 'BTC-USD')])
    btc = _top_usd(h.written[-1], 'BTC-USD')
    assert 0 < btc <= 0.25 * NAV + 1.0


# ── fix wave C1: the floored BTC order carries the sleeve's attribution and bracket ──

def _sleeve_btc():
    """The sleeve's own buy-and-hold bracket (-40 % / +400 %), distinct from any alpha's."""
    return dict(_carried('S_beta_btc', 'BTC-USD'), stop_loss=60.0, target_1=500.0, target_2=500.0)


def _alpha_btc():
    return dict(_carried('S_cr_a', 'BTC-USD'), stop_loss=97.0, target_1=104.0, target_2=108.0)


def _btc_orders(orders):
    return [o for o in orders if o['ticker'] == 'BTC-USD'
            and o['action'] not in ('close_long', 'close_short')]


def _assert_sleeve_attributed(o):
    assert 'S_beta_btc' in o['strategy_id'].split('|')
    assert 'S_beta_btc' in o['contributing_strategies']
    assert o['stop'] == 60.0 and o['t1'] == 500.0          # the sleeve's bracket, never None


@pytest.mark.parametrize('lane', ['eod', 'window'])
def test_floor_no_weight_row_apply_emits_attributed_order(monkeypatch, lane):
    orders, _ = run(monkeypatch, pooled=True, lane=lane, s_m_cr=-0.4, gross_frac=10.0,
                    cr_rows=[_row('S_cr_a', 2.0)], cr_carried=[_sleeve_btc()])
    btc = _btc_orders(orders)
    assert len(btc) == 1
    _assert_sleeve_attributed(btc[0])
    assert btc[0]['strategy_id'] == 'S_beta_btc'
    assert abs(btc[0]['target_usd'] - 0.10 * NAV) < 1.0


def test_floor_no_weight_row_equity_empty_apply_cannot_raise(monkeypatch):
    orders, _ = run(monkeypatch, pooled=True, eq_carried=[], s_m_cr=-0.4, gross_frac=10.0,
                    cr_rows=[_row('S_cr_a', 2.0)], cr_carried=[_sleeve_btc()])
    btc = _btc_orders(orders)
    assert len(btc) == 1
    _assert_sleeve_attributed(btc[0])
    assert 0 < btc[0]['target_usd'] <= 0.25 * NAV + 1.0


def test_floor_no_weight_row_takes_sleeve_bracket_over_alpha(monkeypatch):
    # alpha BTC conviction present, sleeve weightless: the floored BTC rides the
    # sleeve's -40 % stop, not the alpha's ATR stop
    orders, _ = run(monkeypatch, pooled=True, s_m_cr=-0.4, gross_frac=10.0,
                    cr_rows=[_row('S_cr_a', 2.0)], cr_carried=[_sleeve_btc(), _alpha_btc()])
    btc = _btc_orders(orders)
    assert len(btc) == 1
    _assert_sleeve_attributed(btc[0])
    assert 'S_cr_a' in btc[0]['contributing_strategies']


def test_crypto_only_orders_tolerates_ticker_missing_from_meta(monkeypatch):
    monkeypatch.setattr(_sizer, '_load_broker_positions_usd', lambda: {})
    cb = {'rows': [], 'eff_by': {}, 'targets': {'BTC-USD': 5_000.0}, 'ticker_meta': {},
          'gate_net_sharpe': {}, 'bench_ids': set(), 'bench_tkrs': set(), 'empty_reason': None,
          'active': []}
    out = _sizer._crypto_only_orders(cb, [], crypto_regime_state=CR_REGIME, nav=NAV,
                                     confirmer=None, ortho_groups=None, account_state=_account())
    assert [o['ticker'] for o in out] == ['BTC-USD']


def test_floor_usd_not_inflated_by_net_short_alpha_btc(monkeypatch):
    # M1: a net-short alpha BTC weight is not own conviction; floor_usd is the
    # whole pre-cap BTC target, never more
    short = dict(_alpha_btc(), direction='SHORT')
    _, h, res = _block_res(monkeypatch, s_m_cr=-0.4, btc_frac=10.0, gross_frac=10.0,
                           cr_rows=[_row('S_cr_a', 2.0)], cr_carried=[_sleeve_btc(), short])
    btc = _top_usd(h.written[-1], 'BTC-USD')
    assert btc > 0 and abs(res['floor_usd'] - btc) < 1.0


# ── 2026-12-02 operator ruling: BTC bound to its conviction in every lane ─────
# (1) every equity lane snapshots the equity conviction it hands the crypto block;
# (2) a HELD BTC with a live sleeve signal and no conviction is CLOSED, not HELD.

def test_equity_lane_writes_the_conviction_snapshot(monkeypatch):
    orders, h = run(monkeypatch, pooled=True, cr_budget='0')
    assert len(h.snapshots) == 1
    snap = h.snapshots[0]
    assert snap['lam_global'] == LAM and snap['liq_eq'] == 1.0 and snap['nav'] == NAV
    assert snap['regime_state'] == EQ_REGIME
    assert snap['n_tickers'] == len(eq_t(orders)) > 0
    assert snap['eq_gross'] > 0


def test_equity_empty_cycle_snapshots_zero_gross(monkeypatch):
    # the lone equity name fails the EQUITY acting gate ⇒ the block ran with eq_gross=0 ⇒ snapshot 0
    orders, h = run(monkeypatch, pooled=True, gross_frac=10.0, eq_params=_params(min_acting=2),
                    eq_carried=[_carried('S_lo', 'ZZTB')], broker={'ZZTB': 2_000.0}, cr_budget='0')
    assert [s['eq_gross'] for s in h.snapshots] == [0.0]
    assert h.snapshots[0]['n_tickers'] == 0 and h.snapshots[0]['regime_state'] == EQ_REGIME


def test_snapshot_writer_persists_json_under_the_key_and_tags_the_lane(monkeypatch):
    import psycopg2 as _pg
    import json as _json
    writes = []

    class _Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params): writes.append((sql, params))

    class _Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def cursor(self): return _Cur()
    monkeypatch.setattr(_pg, 'connect', lambda *a, **k: _Conn())
    monkeypatch.setenv('POSTGRES_URI', 'postgresql://stub')
    monkeypatch.setenv('OPENCLAW_INTRADAY_REDEPLOY', '1')
    snap = _sizer._write_equity_conviction_snapshot(eq_gross=6.1, liq_eq=0.8, lam_global=LAM, nav=NAV,
                                                    regime_state='TRANSITIONING', n_tickers=57)
    assert snap['lane'] == 'equity_redeploy' and snap['eq_gross'] == 6.1 and snap['written_at']
    (sql, params), = writes
    assert 'pipeline_config' in sql and params[0] == _sizer.EQUITY_CONVICTION_SNAPSHOT_KEY
    assert _json.loads(params[1])['regime_state'] == 'TRANSITIONING'
    monkeypatch.delenv('OPENCLAW_INTRADAY_REDEPLOY', raising=False)
    assert _sizer._write_equity_conviction_snapshot(eq_gross=0, liq_eq=1, lam_global=LAM, nav=NAV,
                                                    regime_state='LOW_VOL', n_tickers=0)['lane'] == 'daily_cycle'


def test_snapshot_write_failure_never_reaches_equity_sizing(monkeypatch):
    def _boom(**kw):
        raise RuntimeError('db down')
    monkeypatch.setattr(_sizer, '_write_equity_conviction_snapshot', _boom)
    orders, h = run(monkeypatch, pooled=True, cr_budget='0')
    assert eq_t(orders) and cr_t(orders)                 # both books still sized


def _zero_conviction_cell(monkeypatch, **kw):
    """Crypto cell where the sleeve has NO weight row (its in-regime bench ≤ 0) and no
    other crypto strategy is weighted ⇒ the block has no targets; the sleeve's BTC
    signal is still minted (live in the window)."""
    base = dict(pooled=True, cr_rows=[], min_frac=0.0, cr_budget='0')
    base.update(kw)
    return run(monkeypatch, **base)


def test_held_btc_with_live_sleeve_signal_and_no_conviction_is_closed(monkeypatch):
    broker = {'SPY': 5_000.0, 'BTC-USD': 12_000.0}
    orders, h = _zero_conviction_cell(monkeypatch, broker=broker)
    btc = [o for o in orders if o['ticker'] == 'BTC-USD']
    assert len(btc) == 1
    assert btc[0]['strategy_id'] == '__close_orphan__' and btc[0]['target_usd'] == 0.0
    assert btc[0]['current_usd'] == 12_000.0 and btc[0]['action'] == 'close_long'
    assert eq_t(orders)                                      # equity book sized as usual
    line = shadow_lines(h, 'apply')[0]
    assert 'n=0' in line and "zero_conviction=['BTC-USD']" in line


def test_held_btc_without_a_live_sleeve_signal_is_held(monkeypatch):
    # data absence (no sleeve signal in the window) with a POSITIVE bench ⇒ HOLD,
    # never a close: the sleeve would size BTC if its row were there
    broker = {'SPY': 5_000.0, 'BTC-USD': 12_000.0}
    orders, h = _zero_conviction_cell(monkeypatch, broker=broker,
                                      cr_carried=[_carried('S_cr_a', 'ETH-USD')])
    assert not any(o['ticker'] == 'BTC-USD' for o in orders)
    assert 'zero_conviction' not in shadow_lines(h, 'apply')[0]


def test_held_btc_without_sleeve_row_but_non_positive_bench_is_closed(monkeypatch):
    # 2026-12-07: the 24/7 lane runs before today's sleeve row exists (weekend /
    # pre-20:00Z); a registered sleeve with bench ≤ 0 is zero conviction anyway ⇒ close
    broker = {'SPY': 5_000.0, 'BTC-USD': 1_000.0}
    orders, h = _zero_conviction_cell(monkeypatch, broker=broker, s_m_cr=-0.49,
                                      cr_carried=[_carried('S_cr_a', 'ETH-USD')])
    btc = [o for o in orders if o['ticker'] == 'BTC-USD']
    assert len(btc) == 1
    assert btc[0]['strategy_id'] == '__close_orphan__' and btc[0]['target_usd'] == 0.0
    assert btc[0]['current_usd'] == 1_000.0 and btc[0]['action'] == 'close_long'
    line = shadow_lines(h, 'apply')[0]
    assert "zero_conviction=['BTC-USD']" in line and 'S_m=-0.49' in line


def test_held_btc_without_sleeve_row_and_unresolvable_bench_is_held(monkeypatch):
    # comparator missing (None) ⇒ cannot say the sleeve has no conviction ⇒ HOLD
    broker = {'SPY': 5_000.0, 'BTC-USD': 1_000.0}
    orders, h = _zero_conviction_cell(monkeypatch, broker=broker, s_m_cr=None,
                                      cr_carried=[_carried('S_cr_a', 'ETH-USD')])
    assert not any(o['ticker'] == 'BTC-USD' for o in orders)
    assert 'zero_conviction' not in shadow_lines(h, 'apply')[0]


def test_no_sleeve_registered_never_closes_held_btc(monkeypatch):
    # without the sleeve among bench_ids there is nothing to bind BTC to ⇒ untouched
    broker = {'SPY': 5_000.0, 'BTC-USD': 1_000.0}
    orders, h = _zero_conviction_cell(monkeypatch, broker=broker, s_m_cr=-0.49,
                                      cr_carried=[_carried('S_cr_a', 'ETH-USD')],
                                      bench_sleeves={'S_beta_spy'})
    assert not any(o['ticker'] == 'BTC-USD' for o in orders)


def test_hold_flat_keeps_a_zero_conviction_btc(monkeypatch):
    broker = {'SPY': 5_000.0, 'BTC-USD': 12_000.0}
    orders, h = _zero_conviction_cell(monkeypatch, broker=broker,
                                      hold={'sleeve': {'since': 'x'}, 'tickers': {}})
    assert not any(o['ticker'] == 'BTC-USD' for o in orders)


def test_no_btc_held_means_no_zero_conviction_close(monkeypatch):
    orders, h = _zero_conviction_cell(monkeypatch, broker={'SPY': 5_000.0})
    assert not any(o['ticker'] == 'BTC-USD' for o in orders)
    assert 'zero_conviction' not in shadow_lines(h, 'apply')[0]


def test_sized_btc_is_never_zero_targeted(monkeypatch):
    # control: with the sleeve weighted (CR_ROWS) BTC carries a target ⇒ no zero_conviction token
    orders, h = run(monkeypatch, pooled=True, cr_budget='0', broker={'BTC-USD': 1_000.0})
    assert cr_t(orders).get('BTC-USD', 0) > 0
    assert 'zero_conviction' not in shadow_lines(h, 'apply')[0]
