"""Crypto engine Phase 3, Task 8 — the crypto redeploy runs the POOLED sizer's
crypto block (OPENCLAW_CRYPTO_POOLED_SIZING=1) against the equity conviction
SNAPSHOT of the last equity deploy (operator ruling 2026-12-02) and keeps the
legacy budget model when the flag is unset. No DB / Redis / broker."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / 'src'))

from execution import crypto_redeploy_sizer as crs  # noqa: E402

NAV = 100_000.0
NO_HOLD = {'sleeve': None, 'tickers': {}}
SNAP = {'eq_gross': 10.0, 'liq_eq': 1.0, 'lam_global': 2.0, 'nav': NAV, 'regime_state': 'LOW_VOL',
        'n_tickers': 50, 'lane': 'daily_cycle', 'written_at': '2026-11-11T20:03:00+00:00'}


def _raw(ticker, sid, direction, usd, *, bracket=True, current=0.0, target=None):
    """Order dict shaped exactly as regime_blended_sizer._emit_orders_from_targets
    builds it (bracket-less ⇒ close/reduce, close_only set by the adapter)."""
    b = {'entry': 100.0, 'stop': 90.0, 't1': 120.0, 't2': 130.0} if bracket else {}
    return {
        'ticker': ticker, 'strategy_id': sid, 'direction': direction,
        'notional_usd': abs(usd), 'pct_nav': abs(usd) / NAV, 'shares': 0,
        'entry': b.get('entry'), 'stop': b.get('stop'), 't1': b.get('t1'), 't2': b.get('t2'),
        'kelly_final': abs(usd) / NAV, 'source_mode': 'sharpe_cadence',
        'target_usd': usd if target is None else target, 'current_usd': current,
        'contributing_strategies': [sid], 'contributions': [{'strategy_id': sid,
                                                             'attribution_weight': 1.0}],
        'corr_cum_sharpe': 1.0, 'acting_strategies': 1, 'flip_action': None, 'action': 'open_long',
    }


BOOK = [
    _raw('SPY', 'S_beta_spy', 'long', 30_000.0),
    _raw('AAPL', '__close_orphan__', 'short', 5_000.0, bracket=False, current=5_000.0, target=0.0),
    _raw('BTC-USD', 'S_beta_btc', 'long', 12_000.0),
    _raw('ETH-USD', '__close_orphan__', 'short', 3_000.0, bracket=False, current=3_000.0, target=0.0),
]


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv('OPENCLAW_CRYPTO_HOLD_DISABLE', '1')
    monkeypatch.delenv('OPENCLAW_INSTRUMENT_CLASS_ROUTING', raising=False)
    monkeypatch.setenv('OPENCLAW_CRYPTO_POOLED_SIZING', '1')


def _pooled(runner=None, hold=NO_HOLD, snapshot=SNAP):
    calls = []

    def _runner(acct, snap, cr_state, cr_params):
        calls.append((snap, cr_state, cr_params))
        return [dict(o) for o in BOOK]
    out = crs.size_crypto_positions(
        {'equity': NAV}, {'state': 'HIGH_VOL'},
        pooled_runner=runner or _runner,
        snapshot_loader=lambda: snapshot,
        crypto_loader=lambda: ('HIGH_VOL', {'liquidity_param': 0.8}),
        hold_state=hold)
    return out, calls


def test_pooled_keeps_only_crypto_orders_and_counts_discards(capsys):
    orders, calls = _pooled()
    assert calls == [(SNAP, 'HIGH_VOL', {'liquidity_param': 0.8})]
    assert sorted(o['ticker'] for o in orders) == ['BTC-USD', 'ETH-USD']
    out = capsys.readouterr().out
    assert ('crypto_redeploy: equity_orders_discarded=2 crypto_orders=2 eq_gross=10.0000 liq_eq=1.00 '
            'snapshot_lane=daily_cycle snapshot_regime=LOW_VOL snapshot_at=2026-11-11T20:03:00+00:00') in out


def test_pooled_orders_meet_the_executor_contract():
    by = {o['ticker']: o for o in _pooled()[0]}
    btc, eth = by['BTC-USD'], by['ETH-USD']
    assert not btc.get('close_only') and btc['direction'] == 'long'
    assert btc['pct_nav'] == pytest.approx(0.12) and btc['notional_usd'] == 12_000.0
    assert btc['strategy_id'] == 'S_beta_btc'
    assert 'ev' not in btc and 'p_t1' not in btc
    assert eth['close_only'] is True and eth['direction'] == 'short'
    assert eth['notional_usd'] == 3_000.0


def test_pooled_with_class_routing_on_still_emits_crypto(monkeypatch):
    monkeypatch.setenv('OPENCLAW_INSTRUMENT_CLASS_ROUTING', '1')
    import execution.regime_blended_sizer_live as _live
    monkeypatch.setattr(_live, 'instrument_class_for',
                        lambda sid: 'crypto' if sid == 'S_beta_btc' else 'equity')
    by = {o['ticker']: o for o in _pooled()[0]}
    assert set(by) == {'BTC-USD', 'ETH-USD'} and by['BTC-USD']['pct_nav'] > 0


def test_pooled_sleeve_hold_drops_buys_keeps_closes():
    orders, _ = _pooled(hold={'sleeve': {'since': 'x'}, 'tickers': {}})
    assert [o['ticker'] for o in orders] == ['ETH-USD'] and orders[0]['close_only']


def test_pooled_ticker_hold_drops_that_ticker_buy_only():
    orders, _ = _pooled(hold={'sleeve': None, 'tickers': {'BTC/USD': {}}})
    assert [o['ticker'] for o in orders] == ['ETH-USD']
    orders, _ = _pooled(hold={'sleeve': None, 'tickers': {'SOL-USD': {}}})
    assert sorted(o['ticker'] for o in orders) == ['BTC-USD', 'ETH-USD']


def test_pooled_no_snapshot_holds_crypto(capsys):
    def _never(*a):
        raise AssertionError('runner must not run without an equity conviction snapshot')
    orders, _ = _pooled(runner=_never, snapshot=None)
    assert orders == []
    assert 'crypto_redeploy: HELD (no usable equity conviction snapshot)' in capsys.readouterr().out


def test_pooled_no_crypto_regime_no_orders():
    def _never(*a):
        raise AssertionError('runner must not run without a crypto regime')
    out = crs.size_crypto_positions({'equity': NAV}, {'state': None}, pooled_runner=_never,
                                    snapshot_loader=lambda: SNAP,
                                    crypto_loader=lambda: (None, None), hold_state=NO_HOLD)
    assert out == []


def test_default_runner_sizes_the_crypto_block_against_the_snapshot(monkeypatch, capsys):
    """The lane runs the crypto block ALONE with the snapshot's equity term: no
    equity path (no signal load, no force-fire key), the crypto line printed."""
    import execution.regime_blended_sizer as _rbs
    monkeypatch.setattr(_rbs, '_check_force_fire_flag',
                        lambda: (_ for _ in ()).throw(AssertionError('force-fire key consumed')))
    monkeypatch.setattr(_rbs, '_sharpe_cadence_path',
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError('equity path ran')))
    seen = {}
    fake_cb = {'targets': {'BTC-USD': 1.0}, 'line': 'crypto_sizing.apply[HIGH_VOL]: S_m=x', 'bench_ids': set(),
               'bench_tkrs': set()}
    monkeypatch.setattr(_rbs, '_crypto_book', lambda cr, cp, **kw: seen.update(cr=cr, cp=cp, **kw) or fake_cb)
    monkeypatch.setattr(_rbs, '_crypto_only_orders',
                        lambda cb, fl, **kw: seen.update(cb=cb, tail=kw) or [dict(o) for o in BOOK if 'USD' in o['ticker']])
    orders = crs._default_pooled_runner({'equity': NAV, 'non_marginable_buying_power': 5.0}, SNAP,
                                        'HIGH_VOL', {'liquidity_param': 0.8})
    assert [o['ticker'] for o in orders] == ['BTC-USD', 'ETH-USD']
    assert seen['cr'] == 'HIGH_VOL' and seen['cp'] == {'liquidity_param': 0.8}
    assert seen['nav'] == NAV and seen['lam_global'] == 2.0 and seen['eq_gross'] == 10.0 and seen['liq_eq'] == 1.0
    assert seen['account_state']['non_marginable_buying_power'] == 5.0
    assert seen['cb'] is fake_cb and seen['tail']['crypto_regime_state'] == 'HIGH_VOL'
    assert 'crypto_sizing.apply[HIGH_VOL]: S_m=x' in capsys.readouterr().out
    assert _rbs._REDEPLOY_QUIET is False


def test_flag_unset_runs_the_legacy_budget_model(monkeypatch):
    monkeypatch.delenv('OPENCLAW_CRYPTO_POOLED_SIZING', raising=False)

    def _never(*a):
        raise AssertionError('pooled runner must not run with the flag unset')
    orders = crs.size_crypto_positions(
        {'equity': NAV}, {'state': 'LOW_VOL'},
        broker_loader=lambda: {'SPY': 1.0},
        weights_loader=lambda rg: [{'strategy_id': 'S_c', 'daily_weight': 1.0}],
        signals_loader=lambda rg, w: [{'strategy_id': 'S_c', 'ticker': 'BTC-USD',
                                       'direction': 'long'}],
        crypto_strategy_ids={'S_c'}, all_live_weight_sum=2.0, hold_state=NO_HOLD,
        pooled_runner=_never)
    assert orders == [{'ticker': 'BTC-USD', 'direction': 'long', 'notional_usd': 100_000.0,
                       'pct_nav': 1.0, 'strategy_id': 'crypto_redeploy', 'close_only': False}]


# ── scripts/redeploy_crypto.py wiring ────────────────────────────────────────

_seen_accounts: list = []


def _run_script(monkeypatch, orders):
    sys.path.insert(0, str(ROOT / 'scripts'))
    import redeploy_crypto as rc
    import execution.crypto_redeploy_sizer as _crs
    import execution.alpaca_executor as ae
    monkeypatch.setenv('OPENCLAW_CRYPTO_REDEPLOY', '1')
    monkeypatch.setattr(rc, '_redis', lambda: None)
    monkeypatch.setattr(rc, '_load_account_state', lambda: {'equity': NAV})
    monkeypatch.setattr(rc, '_load_pooled_account_state',
                        lambda: {'equity': NAV, 'non_marginable_buying_power': 7_000.0, 'fetched': True})
    import regime.crypto_regime as _cr
    monkeypatch.setattr(_cr, 'load_crypto_regime_state', lambda: {'state': 'HIGH_VOL'})
    _seen_accounts.clear()
    monkeypatch.setattr(_crs, 'size_crypto_positions',
                        lambda acct, *a, **k: _seen_accounts.append(acct) or [dict(o) for o in orders])
    sent = []
    monkeypatch.setattr(ae, 'execute_single',
                        lambda sess, equity, order, run_date: sent.append(order) or {'status': 'submitted'})
    assert rc.main(['--reason', 'CRYPTO_HMM_A_B', '--date', '2026-11-11']) == 0
    return sent


def test_script_pooled_tags_a_wave_for_unique_coids(monkeypatch, capsys):
    sent = _run_script(monkeypatch, [{'ticker': 'BTC-USD', 'direction': 'long',
                                      'pct_nav': 0.1, 'strategy_id': 'S_beta_btc'}])
    assert len(sent) == 1 and len(sent[0]['_wave']) == 6 and sent[0]['_wave'].isdigit()
    assert 'sizing mode: pooled' in capsys.readouterr().out


def test_script_legacy_mode_unchanged(monkeypatch, capsys):
    monkeypatch.delenv('OPENCLAW_CRYPTO_POOLED_SIZING', raising=False)
    sent = _run_script(monkeypatch, [{'ticker': 'BTC-USD', 'direction': 'long',
                                      'pct_nav': 0.1, 'strategy_id': 'crypto_redeploy'}])
    assert len(sent) == 1 and '_wave' not in sent[0]
    assert 'sizing mode: legacy_budget' in capsys.readouterr().out


# ── fix round 1: the pooled redeploy pass is QUIET on the equity side ────────

def _harness():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        '_pooled_shadow_harness', ROOT / 'tests' / 'execution' / 'test_sizer_pooled_shadow.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _record_posts(monkeypatch, h):
    import execution.regime_blended_sizer as _rbs
    import execution.qp_shadow_sizer as _qps
    h.ops, h.qp = [], []
    monkeypatch.setattr(_rbs, '_post_ops_alert', lambda line: h.ops.append(line))
    monkeypatch.setenv('OPENCLAW_QP_SHADOW', '1')
    monkeypatch.setattr(_qps, 'qp_shadow_enabled', lambda: True)
    monkeypatch.setattr(_qps, 'build_caps', lambda *a, **k: {})
    monkeypatch.setattr(_qps, 'run_qp_shadow', lambda *a, **k: h.qp.append(1))


def _drive(monkeypatch, *, via_redeploy, **run_kw):
    hm = _harness()
    import execution.regime_blended_sizer as _rbs
    h = hm.H()
    _record_posts(monkeypatch, h)
    if via_redeploy:
        def _as_redeploy(*, signals, account_state, regime, run_date, strategy_state,
                         regime_params, confirmer=None, crypto_regime_state=None, crypto_params=None):
            snap = dict(SNAP, eq_gross=6.1, lam_global=hm.LAM)
            return crs._default_pooled_runner(account_state, snap, crypto_regime_state, crypto_params)
        monkeypatch.setattr(_rbs, 'size_positions', _as_redeploy)
    # run() deletes OPENCLAW_QP_SHADOW; qp_shadow_enabled is patched True above.
    orders, h = hm.run(monkeypatch, pooled=True, lane='sameday', bench_flag=True, h=h, **run_kw)
    return orders, h, hm


def test_redeploy_closes_held_btc_without_a_sleeve_row_when_the_bench_is_non_positive(monkeypatch):
    # 2026-12-07: the 24/7 lane runs on weekends / before the 15:00 ET signals
    # step, when no sleeve row exists for today. With the crypto bench ≤ 0 the
    # registered sleeve has no conviction ⇒ the held BTC is CLOSED from the lane
    # (12-06 06:00Z HIGH_VOL flip left it HELD until the next daily cycle).
    import execution.regime_blended_sizer as _rbs
    hm0 = _harness()
    orders, h, hm = _drive(monkeypatch, via_redeploy=True, cr_rows=[], s_m_cr=-0.49,
                           min_frac=0.0, cr_budget='0',
                           broker={'SPY': 5_000.0, 'BTC-USD': 1_000.0},
                           cr_carried=[hm0._carried('S_cr_a', 'ETH-USD')])
    btc = [o for o in orders if o['ticker'] == 'BTC-USD']
    assert len(btc) == 1 and btc[0]['strategy_id'] == '__close_orphan__'
    assert btc[0]['target_usd'] == 0.0 and btc[0]['action'] == 'close_long'
    assert not hm.eq_t(orders)                               # crypto-only lane: no equity orders
    assert _rbs._REDEPLOY_QUIET is False
    line = hm.shadow_lines(h, 'apply')[0]
    assert "zero_conviction=['BTC-USD']" in line and 'S_m=-0.49' in line


def test_redeploy_holds_btc_without_a_sleeve_row_when_the_bench_is_positive(monkeypatch):
    hm0 = _harness()
    orders, h, hm = _drive(monkeypatch, via_redeploy=True, cr_rows=[], s_m_cr=0.6,
                           min_frac=0.0, cr_budget='0',
                           broker={'SPY': 5_000.0, 'BTC-USD': 1_000.0},
                           cr_carried=[hm0._carried('S_cr_a', 'ETH-USD')])
    assert not any(o['ticker'] == 'BTC-USD' for o in orders)


def test_redeploy_pass_posts_no_equity_lines_but_the_crypto_line(monkeypatch):
    import execution.regime_blended_sizer as _rbs
    orders, h, hm = _drive(monkeypatch, via_redeploy=True)
    assert _rbs._REDEPLOY_QUIET is False                     # restored by try/finally
    assert hm.cr_t(orders), 'crypto targets must still be sized'
    assert h.lines and all(l.startswith('crypto_sizing.apply[') for l in h.lines), h.lines
    assert h.written and h.written[-1].startswith('crypto_sizing.apply[')
    assert h.ops == [] and h.qp == []
    assert h.snapshots == []                                 # the crypto lane never writes the snapshot
    assert h.load_current == ['CRISIS']                      # only the crypto regime's weights were read


def test_daily_pass_still_posts_equity_lines(monkeypatch):
    # control: the same book through the daily entry point posts the equity
    # lines + runs the QP shadow (so the quiet assertion above is not vacuous).
    _, h, _ = _drive(monkeypatch, via_redeploy=False)
    assert any(not l.startswith('crypto_sizing.') for l in h.lines)
    assert h.qp


def test_quiet_flag_restored_when_the_pass_raises(monkeypatch):
    import execution.regime_blended_sizer as _rbs

    def _boom(*a, **k):
        assert _rbs._REDEPLOY_QUIET is True
        raise RuntimeError('x')
    monkeypatch.setattr(_rbs, '_crypto_book', _boom)
    with pytest.raises(RuntimeError):
        crs._default_pooled_runner({'equity': NAV}, SNAP, 'HIGH_VOL', {})
    assert _rbs._REDEPLOY_QUIET is False


def test_quiet_silences_equity_flatten_alert_only(monkeypatch):
    import execution.regime_blended_sizer as _rbs
    monkeypatch.setenv('OPENCLAW_EOD_RECONCILE', '1')
    monkeypatch.setenv('OPENCLAW_EOD_SIGNAL_REGISTER', '1')
    monkeypatch.setenv('OPENCLAW_FLATTEN_ON_ZERO_CONVICTION', '1')
    monkeypatch.delenv('OPENCLAW_INTRADAY_REDEPLOY', raising=False)
    monkeypatch.setattr(_rbs, '_load_broker_positions_usd', lambda: {'AAPL': 1e3, 'BTC-USD': 5e2})
    alerts = []
    monkeypatch.setattr(_rbs, '_post_flatten_alert', lambda *a, **k: alerts.append(a))
    monkeypatch.setattr(_rbs, '_emit_orders_from_targets', lambda *a, **k: ['x'])
    active = [{'strategy_id': 's', 'ticker': 'T%d' % i} for i in range(_rbs.SIGNAL_SET_MIN_FLOOR)]
    args = (active, 'LOW_VOL', {}, NAV, None, None, {}, {}, {}, {'equity': NAV}, [])
    monkeypatch.setattr(_rbs, '_REDEPLOY_QUIET', True)
    _rbs._maybe_flatten_zero_conviction(*args, instrument_class='equity')
    assert alerts == []
    _rbs._maybe_flatten_zero_conviction(*args, instrument_class='crypto')
    assert len(alerts) == 1                                  # crypto flatten alert still posts
    monkeypatch.setattr(_rbs, '_REDEPLOY_QUIET', False)
    _rbs._maybe_flatten_zero_conviction(*args, instrument_class='equity')
    assert len(alerts) == 2                                  # daily lane unchanged


# ── 2026-12-02: the lane reads the equity conviction snapshot of the last equity deploy ──

class _SCur:
    def __init__(self, row):
        self.row, self.sql = row, []

    def execute(self, sql, params=None):
        self.sql.append((sql, params))

    def fetchone(self):
        return self.row


class _SConn:
    def __init__(self, cur):
        self.c = cur

    def cursor(self, **k):
        return self.c


def _snap_row(hours_ago, **over):
    from datetime import datetime, timedelta, timezone
    import json
    ts = datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc) - timedelta(hours=hours_ago)
    d = dict(SNAP, written_at=ts.isoformat(timespec='seconds'))
    d.update(over)
    return (json.dumps(d), ts)


_NOW = __import__('datetime').datetime(2026, 12, 2, 20, 0, tzinfo=__import__('datetime').timezone.utc)


def test_snapshot_fresh_row_is_returned_with_floats_and_age():
    cur = _SCur(_snap_row(5))
    snap = crs._load_equity_conviction_snapshot(conn=_SConn(cur), now=_NOW)
    assert snap['eq_gross'] == 10.0 and snap['liq_eq'] == 1.0 and snap['lam_global'] == 2.0
    assert snap['age_h'] == 5.0 and snap['lane'] == 'daily_cycle'
    import execution.regime_blended_sizer as _rbs
    assert cur.sql[0][1] == (_rbs.EQUITY_CONVICTION_SNAPSHOT_KEY,)


def test_snapshot_stale_missing_or_malformed_fails_closed(monkeypatch):
    assert crs._load_equity_conviction_snapshot(conn=_SConn(_SCur(_snap_row(121))), now=_NOW) is None
    assert crs._load_equity_conviction_snapshot(conn=_SConn(_SCur(None)), now=_NOW) is None
    assert crs._load_equity_conviction_snapshot(conn=_SConn(_SCur(('{not json', _NOW))), now=_NOW) is None
    assert crs._load_equity_conviction_snapshot(
        conn=_SConn(_SCur(('{"eq_gross": "abc", "liq_eq": 1, "lam_global": 2}', _NOW))), now=_NOW) is None

    class _Bad:
        def cursor(self, **k):
            raise OSError('db down')
    assert crs._load_equity_conviction_snapshot(conn=_Bad(), now=_NOW) is None


def test_snapshot_max_age_env_override_and_default(monkeypatch):
    monkeypatch.delenv(crs.SNAPSHOT_MAX_AGE_H_ENV, raising=False)
    assert crs._snapshot_max_age_h() == 120.0
    assert crs._load_equity_conviction_snapshot(conn=_SConn(_SCur(_snap_row(119))), now=_NOW) is not None
    monkeypatch.setenv(crs.SNAPSHOT_MAX_AGE_H_ENV, '1')
    assert crs._load_equity_conviction_snapshot(conn=_SConn(_SCur(_snap_row(2))), now=_NOW) is None
    monkeypatch.setenv(crs.SNAPSHOT_MAX_AGE_H_ENV, 'junk')
    assert crs._snapshot_max_age_h() == 120.0


def test_snapshot_without_written_at_uses_the_row_timestamp():
    import json
    from datetime import timedelta
    raw = json.dumps({k: v for k, v in SNAP.items() if k != 'written_at'})
    assert crs._load_equity_conviction_snapshot(conn=_SConn(_SCur((raw, _NOW - timedelta(hours=1)))),
                                                now=_NOW)['age_h'] == 1.0
    assert crs._load_equity_conviction_snapshot(conn=_SConn(_SCur((raw, None))), now=_NOW) is None


# ── final-review fix wave: pooled redeploy gets the full account snapshot ────

def test_script_pooled_passes_full_account_snapshot(monkeypatch):
    monkeypatch.setenv('OPENCLAW_CRYPTO_POOLED_SIZING', '1')
    _run_script(monkeypatch, [])
    assert _seen_accounts and _seen_accounts[-1]['non_marginable_buying_power'] == 7_000.0


def test_script_legacy_passes_equity_only_account(monkeypatch):
    monkeypatch.delenv('OPENCLAW_CRYPTO_POOLED_SIZING', raising=False)
    _run_script(monkeypatch, [])
    assert _seen_accounts[-1] == {'equity': NAV}


def test_load_pooled_account_state_reads_the_trade_step_snapshot(monkeypatch):
    sys.path.insert(0, str(ROOT / 'scripts'))
    import redeploy_crypto as rc
    import execution.alpaca_trader as _at
    monkeypatch.setattr(_at, '_alpaca_session', lambda: object(), raising=False)
    monkeypatch.setattr(_at, '_fetch_account_state',
                        lambda sess: {'equity': NAV, 'non_marginable_buying_power': 3_000.0,
                                      'buying_power': 2 * NAV, 'multiplier': 2.0, 'fetched': True},
                        raising=False)
    acct = rc._load_pooled_account_state()
    assert acct['non_marginable_buying_power'] == 3_000.0 and acct['multiplier'] == 2.0
    monkeypatch.setattr(_at, '_fetch_account_state', lambda sess: {'equity': 0.0, 'fetched': False},
                        raising=False)
    monkeypatch.setattr(rc, '_load_account_state', lambda: {'equity': NAV})
    assert rc._load_pooled_account_state() == {'equity': NAV}       # fetch failed ⇒ legacy dict
