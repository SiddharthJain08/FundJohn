import sys, math
from pathlib import Path
import pandas as pd
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'src'))
from backtest.backtest_panel import classify_trades_oue


def test_oue_counts_invariant_and_classification():
    def hv(ticker, entry_date):
        return 0.20
    trades = [
        {'ticker':'AAA','entry_date':'2025-01-02','pnl_pct': 0.20,'holding_days':21,'entry_regime':'LOW_VOL'},
        {'ticker':'AAA','entry_date':'2025-01-02','pnl_pct':-0.20,'holding_days':21,'entry_regime':'LOW_VOL'},
        {'ticker':'AAA','entry_date':'2025-01-02','pnl_pct': 0.02,'holding_days':21,'entry_regime':'CRISIS'},
    ]
    overall, by_regime = classify_trades_oue(trades, hv, sigma_gate=2.0)
    assert overall == {'over':1,'under':1,'expected':1}
    assert sum(overall.values()) == len(trades)
    assert by_regime['LOW_VOL'] == {'over':1,'under':1,'expected':0}
    assert by_regime['CRISIS']  == {'over':0,'under':0,'expected':1}


def test_oue_missing_hv_falls_back_to_expected():
    def hv(ticker, entry_date):
        return None
    trades = [{'ticker':'X','entry_date':'2025-01-02','pnl_pct':0.5,'holding_days':10,'entry_regime':'HIGH_VOL'}]
    overall, by_regime = classify_trades_oue(trades, hv, sigma_gate=2.0)
    assert overall == {'over':0,'under':0,'expected':1}


from backtest.backtest_panel import effective_sharpe, build_equity_curve


def test_effective_sharpe():
    # Default since 2026-08-29 (spec D2): cadence normalization retired ->
    # raw total_sharpe, no sqrt(cadence) divisor.
    assert math.isclose(effective_sharpe(2.0, 4.0), 2.0)
    assert math.isclose(effective_sharpe(1.5, 0.0), 1.5)
    assert effective_sharpe(None, 4.0) is None


def test_effective_sharpe_revert_flag_restores_sqrt_cadence(monkeypatch):
    """OPENCLAW_STRATEGY_CADENCE_WEIGHT_NORM=1 restores the legacy
    sharpe/sqrt(cadence) divisor (cadence floored at 1 day)."""
    monkeypatch.setenv('OPENCLAW_STRATEGY_CADENCE_WEIGHT_NORM', '1')
    assert math.isclose(effective_sharpe(2.0, 4.0), 1.0)
    assert math.isclose(effective_sharpe(1.5, 0.0), 1.5)


def test_build_equity_curve_normalizes_and_tags_regime():
    trades = [
        {'ticker':'AAA','entry_date':'2025-01-02','pnl_pct':0.10,'holding_days':5},
        {'ticker':'AAA','entry_date':'2025-02-02','pnl_pct':-0.05,'holding_days':5},
    ]
    bench = pd.Series([0.0]*400,
                      index=pd.date_range('2025-01-01', periods=400, freq='D'))
    def regime_for(dates):
        return pd.Series(['LOW_VOL']*len(list(dates)), index=list(dates))
    curve = build_equity_curve(trades, bench_daily_ret=bench,
                               regime_series_fn=regime_for, weekly=True)
    assert curve, "curve should be non-empty"
    assert curve[0]['strat_equity'] == 1.0
    assert all('date' in p and 'spx_equity' in p and 'regime' in p for p in curve)
    assert all(abs(p['spx_equity'] - 1.0) < 1e-9 for p in curve)
    assert len(curve) <= 60


from backtest.backtest_panel import build_hv21_lookup


def test_build_hv21_lookup_returns_callable_with_annualized_vol():
    import numpy as np
    dates = pd.date_range('2025-01-01', periods=60, freq='B')
    px = pd.DataFrame({'ticker':'AAA','date':dates,
                       'close': 100*np.cumprod(1+np.linspace(0.001,0.002,60))})
    hv = build_hv21_lookup(px)
    v = hv('AAA', dates[40].strftime('%Y-%m-%d'))
    assert v is not None and v > 0
    assert hv('MISSING', dates[40].strftime('%Y-%m-%d')) is None


def test_equity_curve_nonflat_benchmark_consistent_anchor():
    trades = [
        {'ticker':'AAA','entry_date':'2025-01-02','pnl_pct':0.10,'holding_days':5},
        {'ticker':'AAA','entry_date':'2025-02-02','pnl_pct':-0.05,'holding_days':5},
    ]
    bench = pd.Series([0.001]*400, index=pd.date_range('2025-01-01', periods=400, freq='D'))
    def regime_for(dates):
        return pd.Series(['LOW_VOL']*len(list(dates)), index=list(dates))
    curve = build_equity_curve(trades, bench_daily_ret=bench, regime_series_fn=regime_for, weekly=True)
    assert curve[0]['strat_equity'] == 1.0
    assert curve[0]['spx_equity'] == 1.0          # both anchor to 1.0 at first displayed point
    assert curve[-1]['spx_equity'] != 1.0         # benchmark moves independently (drift)


def test_hv21_asof_no_lookahead():
    import numpy as np
    dates = pd.date_range('2025-01-01', periods=60, freq='B')
    rets = np.concatenate([np.full(44, 0.001), np.array([0.05, -0.05] * 8)[:15]])
    close = 100 * np.cumprod(np.concatenate([[1.0], 1 + rets]))[:60]
    px = pd.DataFrame({'ticker': 'AAA', 'date': dates, 'close': close})
    hv = build_hv21_lookup(px)
    calm = hv('AAA', dates[30].strftime('%Y-%m-%d'))   # inside the constant-return window
    assert calm is not None and calm < 1e-6            # ~0 vol => future volatility NOT leaked in


def test_oue_unknown_regime_bucket_and_invariant():
    def hv(ticker, entry_date):
        return None
    trades = [
        {'ticker':'X','entry_date':'2025-01-02','pnl_pct':0.01,'holding_days':5},          # no entry_regime
        {'ticker':'Y','entry_date':'2025-01-02','pnl_pct':0.01,'holding_days':5,'entry_regime':'LOW_VOL'},
    ]
    overall, by_regime = classify_trades_oue(trades, hv, sigma_gate=2.0)
    assert 'UNKNOWN' in by_regime
    assert by_regime['UNKNOWN'] == {'over':0,'under':0,'expected':1}
    assert sum(overall.values()) == len(trades)


import json as _json
import numpy as _np
import backtest.backtest_panel as _bp


def test_equity_curve_sanitizes_nonfinite_to_none_and_is_json_safe(monkeypatch):
    """Regression: high-frequency strategies can drive cumprod(1+daily_ret) to
    0 (a -100% day from many concurrent trades, more reachable under t+1 fills)
    or to inf (overflow over tens of thousands of steps). Normalizing by a zero
    first point yields NaN/inf, and a bare NaN/Infinity is INVALID JSON that
    aborts the whole panel INSERT. Each non-finite equity point must become
    None so the curve round-trips through json.dumps."""
    dates = pd.date_range('2025-01-06', periods=20, freq='B')  # starts on a Monday

    # daily_ret[0] = -1.0 zeroes the cumulative product at the FIRST sampled
    # point -> normalization divides by 0 -> every strat_equity is non-finite.
    dr = _np.zeros(len(dates)); dr[0] = -1.0
    monkeypatch.setattr(_bp, '_portfolio_daily_returns', lambda trades: (dr, list(dates)))
    bench = pd.Series([0.0] * 60, index=pd.date_range('2025-01-01', periods=60, freq='D'))
    regime_for = lambda d: pd.Series(['LOW_VOL'] * len(list(d)), index=list(d))

    curve = _bp.build_equity_curve([{'x': 1}], bench_daily_ret=bench,
                                   regime_series_fn=regime_for, weekly=True)
    assert curve, "curve should still be produced"
    assert all(p['strat_equity'] is None for p in curve), "non-finite -> None"
    # No NaN/Infinity slips into any float field.
    for p in curve:
        for k in ('strat_equity', 'spx_equity'):
            v = p[k]
            assert v is None or (isinstance(v, float) and _np.isfinite(v))
    # The real bug: this must not raise / must not emit a bare NaN token.
    dumped = _json.dumps(curve)
    assert 'NaN' not in dumped and 'Infinity' not in dumped


# ── 2026-08-30: single-strategy rebuild must not load / vol the whole master ──
# Root cause of the 2026-08-29 research-finisher OOM loop: rebuild() read all
# 19M rows of prices.parquet and built 21-day vol for all 12.5k tickers inside
# every backtest process (post-commit hook), peaking ~3.1 GB on top of the sim.
import numpy as np
import pytest
from backtest import backtest_panel as _bp2


def _write_prices(path, tickers, n=40):
    dates = pd.date_range('2025-01-01', periods=n, freq='B')
    rows = []
    for i, t in enumerate(tickers):
        px = 100.0 * (1 + i) * np.cumprod(1 + np.linspace(0.001, 0.003, n))
        rows.append(pd.DataFrame({'ticker': t, 'date': dates.strftime('%Y-%m-%d'), 'close': px}))
    pd.concat(rows).to_parquet(path, index=False)
    return dates


def test_load_prices_filters_to_requested_tickers(tmp_path, monkeypatch):
    p = tmp_path / 'prices.parquet'
    _write_prices(p, ['AAA', 'BBB', 'CCC', '^GSPC'])
    monkeypatch.setattr(_bp2, 'PRICES_PARQUET', p)
    sub = _bp2.load_prices({'BBB', '^GSPC', ''})
    assert sorted(sub['ticker'].unique()) == ['BBB', '^GSPC']
    assert list(sub.columns) == ['ticker', 'date', 'close']
    full = _bp2.load_prices(None)
    assert sorted(full['ticker'].unique()) == ['AAA', 'BBB', 'CCC', '^GSPC']
    assert len(_bp2.load_prices(set())) == len(full)          # empty set == unfiltered


def test_hv21_lookup_is_lazy_and_matches_eager_values():
    dates = pd.date_range('2025-01-01', periods=60, freq='B')
    frames = []
    for i, t in enumerate(['AAA', 'BBB']):
        frames.append(pd.DataFrame({'ticker': t, 'date': dates,
                                    'close': 100 * (i + 1) * np.cumprod(1 + np.linspace(0.001, 0.002, 60))}))
    px = pd.concat(frames)
    hv = _bp2.build_hv21_lookup(px)
    assert hv.cache == {}                                       # nothing computed up front
    d = dates[40].strftime('%Y-%m-%d')
    v = hv('AAA', d)
    assert set(hv.cache) == {'AAA'}                             # only the ticker asked for
    # reference: eager per-ticker computation
    s = px[px.ticker == 'AAA'].set_index('date')['close'].astype(float)
    ref = (np.log(s).diff().rolling(21).std() * math.sqrt(252)).dropna().loc[:pd.Timestamp(d)].iloc[-1]
    assert v == pytest.approx(ref)
    assert hv('MISSING', d) is None and hv.cache['MISSING'] is None


def test_rebuild_single_strategy_reads_only_its_trade_tickers(monkeypatch):
    seen = {}
    monkeypatch.setattr(_bp2, '_trade_tickers', lambda conn, sid: {'AAA', 'BBB'})
    def fake_load(tickers=None):
        seen['tickers'] = tickers
        return pd.DataFrame({'ticker': ['AAA', '^GSPC'], 'date': ['2025-01-02', '2025-01-02'], 'close': [1.0, 2.0]})
    monkeypatch.setattr(_bp2, 'load_prices', fake_load)
    monkeypatch.setattr(_bp2, 'build_panel', lambda sid, conn, prices, hv, br, **kw: {'strategy_id': sid})
    monkeypatch.setattr(_bp2, 'persist_panel', lambda conn, panel: None)
    class _Conn:
        def close(self): pass
        def rollback(self): pass
    monkeypatch.setattr(_bp2.psycopg2, 'connect', lambda *a, **k: _Conn())
    monkeypatch.setenv('POSTGRES_URI', 'postgresql://stub')
    stats = _bp2.rebuild('S_x')
    assert stats == {'built': 1, 'skipped': 0, 'failed': 0}
    # 2026-11-29: every class bench rides along (SPY + BTC-USD) so a crypto
    # strategy's panel can overlay BTC without a second parquet read.
    assert seen['tickers'] == {'AAA', 'BBB'} | set(_bp2.ALL_BENCHMARK_TICKERS)
    assert _bp2.BENCHMARK_TICKER in seen['tickers']


# ── 2026-08-30: true close-path marks + SPY total-return benchmark ───────────
# The legacy smear laid each trade's pnl over `holding_days` (a TRADING-day
# count) as CALENDAR days, compressing lots into ~70 % of their real span and
# inflating every dashboard curve (S_beta_spy: 6.3× vs 4.44× buy-and-hold).
from backtest import backtest_panel as _bp3


def _closes(start='2025-01-06', vals=(100.0, 101.0, 102.0, 103.0, 104.0)):
    idx = pd.bdate_range(start, periods=len(vals))
    return pd.Series(list(vals), index=idx, dtype=float)


def test_trade_daily_marks_follow_close_path_and_scale_to_pnl():
    s = _closes()
    t = {'ticker': 'ZZT', 'direction': 'LONG', 'entry_date': '2025-01-06',
         'exit_date': '2025-01-09', 'pnl_pct': 0.02, 'holding_days': 3}
    marks = _bp3.trade_daily_marks(t, s)
    assert [d.strftime('%Y-%m-%d') for d, _ in marks] == ['2025-01-07', '2025-01-08', '2025-01-09']
    assert marks[0][1] == pytest.approx(0.01) and marks[1][1] == pytest.approx(0.01 / 1.01 * 1.0 + 0.0, rel=1e-3)
    prod = float(np.prod([1 + r for _, r in marks]))
    assert prod == pytest.approx(1.02)             # cost/fill residual lands on the exit day


def test_trade_daily_marks_short_are_sign_flipped():
    s = _closes()
    t = {'ticker': 'ZZT', 'direction': 'SHORT', 'entry_date': '2025-01-06',
         'exit_date': '2025-01-08', 'pnl_pct': -0.025, 'holding_days': 2}
    marks = _bp3.trade_daily_marks(t, s)
    assert marks[0][1] == pytest.approx(-0.01)
    assert float(np.prod([1 + r for _, r in marks])) == pytest.approx(0.975)


def test_trade_daily_marks_none_when_unusable():
    s = _closes()
    base = {'ticker': 'ZZT', 'direction': 'LONG', 'entry_date': '2025-01-06',
            'exit_date': '2025-01-09', 'pnl_pct': 0.02, 'holding_days': 3}
    assert _bp3.trade_daily_marks(base, None) is None                      # no close path
    assert _bp3.trade_daily_marks(dict(base, exit_date=None), s) is None    # no exit date
    assert _bp3.trade_daily_marks(dict(base, pnl_pct=-1.0), s) is None      # wiped out: smear instead
    assert _bp3.trade_daily_marks(dict(base, entry_date='2025-01-09'), s) is None   # zero trading days


def test_prepare_trades_marks_or_calendar_span_fallback():
    s = _closes()
    trades = [
        {'ticker': 'ZZT', 'direction': 'LONG', 'entry_date': '2025-01-06', 'exit_date': '2025-01-09',
         'pnl_pct': 0.02, 'holding_days': 3},
        {'ticker': 'NOPX', 'direction': 'LONG', 'entry_date': '2025-01-06', 'exit_date': '2025-01-20',
         'pnl_pct': 0.05, 'holding_days': 10},
    ]
    out = _bp3.prepare_trades_for_curve(trades, closes_for=lambda tkr: s if tkr == 'ZZT' else None)
    assert len(out[0]['daily_marks']) == 3
    assert 'daily_marks' not in out[1] or not out[1]['daily_marks']
    assert out[1]['holding_days'] == 14                                   # calendar span, not the trading count
    assert trades[1]['holding_days'] == 10                                # inputs untouched


def test_equity_curve_from_marks_matches_buy_and_hold_for_a_pure_holder():
    """Overlapping lots that each track the ticker exactly must reproduce the
    ticker's own path (the S_beta_spy invariant the smear violated)."""
    vals = [100 * (1.001 ** i) for i in range(60)]
    s = _closes('2025-01-06', vals)
    trades = []
    dates = list(s.index)
    for i in range(0, 50):
        e, x = dates[i], dates[min(i + 5, 59)]
        trades.append({'ticker': 'ZZT', 'direction': 'LONG', 'entry_date': e.strftime('%Y-%m-%d'),
                       'exit_date': x.strftime('%Y-%m-%d'), 'pnl_pct': float(s[x] / s[e] - 1),
                       'holding_days': 5})
    bench = s.pct_change().fillna(0.0)
    def regime_for(idx):
        return pd.Series(['LOW_VOL'] * len(list(idx)), index=list(idx))
    curve = _bp3.build_equity_curve(trades, bench_daily_ret=bench, regime_series_fn=regime_for,
                                    weekly=False, closes_for=lambda tkr: s)
    last = curve[-1]
    assert last['strat_equity'] == pytest.approx(last['spx_equity'], rel=1e-9)


def test_benchmark_is_spy_total_return():
    assert _bp3.BENCHMARK_TICKER == 'SPY'


# ── 2026-11-29: per-class benchmark + regime axis (crypto → BTC-USD, crypto tiers) ──
import json as _json
import backtest.backtest_panel as _bp4
from strategies import crypto_historical_regimes as _chr, historical_regimes as _hr


def test_benchmark_ticker_for_class():
    assert _bp4.benchmark_ticker_for('crypto') == 'BTC-USD'
    for ic in ('equity', 'etp', 'option', None, 'bogus'):
        assert _bp4.benchmark_ticker_for(ic) == 'SPY'
    assert set(_bp4.ALL_BENCHMARK_TICKERS) == {'SPY', 'BTC-USD'}


def test_regime_series_for_class():
    assert _bp4.regime_series_for('crypto') is _chr.regime_series
    assert _bp4.regime_series_for('equity') is _hr.regime_series
    assert _bp4.regime_series_for(None) is _hr.regime_series


def test_instrument_class_for_reads_manifest(tmp_path, monkeypatch):
    mf = tmp_path / 'manifest.json'
    mf.write_text(_json.dumps({'strategies': {
        'S_c': {'instrument_class': 'crypto'}, 'S_e': {'instrument_class': 'equity'}, 'S_none': {}}}))
    monkeypatch.setattr(_bp4, 'MANIFEST_PATH', mf)
    monkeypatch.setattr(_bp4, '_INSTRUMENT_CLASS_CACHE', {})
    assert _bp4.instrument_class_for('S_c') == 'crypto'
    assert _bp4.instrument_class_for('S_e') == 'equity'
    assert _bp4.instrument_class_for('S_none') == 'equity'
    assert _bp4.instrument_class_for('S_missing') == 'equity'


class _FakeCur:
    """Minimal cursor: first execute → the run row, second → trades, third → sigma gate."""
    def __init__(self, trades):
        self._trades = trades; self._n = 0
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def execute(self, sql, params=None):
        self._n += 1
    def fetchone(self):
        if self._n == 1:
            return {'run_id': 'r1', 'total_sharpe': 1.0, 'avg_holding_days': 3.0}
        return ('2.0',)
    def fetchall(self):
        return self._trades


class _FakeConn:
    def __init__(self, trades): self._t = trades
    def cursor(self, **kw): return _FakeCur(self._t)


def _crypto_trades():
    return [{'ticker': 'BTC-USD', 'direction': 'long', 'entry_date': '2025-01-02',
             'exit_date': '2025-01-20', 'pnl_pct': 0.10, 'holding_days': 12, 'entry_regime': 'CRISIS'},
            {'ticker': 'BTC-USD', 'direction': 'long', 'entry_date': '2025-02-02',
             'exit_date': '2025-02-20', 'pnl_pct': -0.05, 'holding_days': 12, 'entry_regime': 'CRISIS'}]


def _bench_frames():
    idx = pd.date_range('2024-12-01', periods=200, freq='D')
    spy = pd.Series([0.0] * 200, index=idx)              # flat
    btc = pd.Series([0.01] * 200, index=idx)             # drifts
    return spy, btc


def test_build_panel_crypto_uses_btc_bench_and_crypto_regimes(monkeypatch):
    spy, btc = _bench_frames()
    monkeypatch.setattr(_bp4, 'instrument_class_for', lambda sid: 'crypto')
    seen = {}
    def fake_crypto_regimes(dates):
        seen['crypto_called'] = True
        return pd.Series(['CRISIS'] * len(list(dates)), index=list(dates))
    monkeypatch.setattr(_bp4.crypto_historical_regimes, 'regime_series', fake_crypto_regimes)
    monkeypatch.setattr(_bp4.historical_regimes, 'regime_series',
                        lambda dates: (_ for _ in ()).throw(AssertionError('equity regimes must not be used')))
    panel = _bp4.build_panel('S_c', _FakeConn(_crypto_trades()), pd.DataFrame(columns=['ticker', 'date', 'close']),
                             hv21_for=lambda t, d: None, bench_ret=spy, closes_for=lambda t: None,
                             bench_ret_by_ticker={'SPY': spy, 'BTC-USD': btc})
    assert panel['bench_ticker'] == 'BTC-USD'
    assert panel['instrument_class'] == 'crypto'
    assert seen.get('crypto_called')
    curve = panel['equity_curve']
    assert curve and curve[0]['spx_equity'] == 1.0
    assert curve[-1]['spx_equity'] > 1.0                  # BTC drift, not the flat SPY
    assert all(pt['regime'] == 'CRISIS' for pt in curve)


def test_build_panel_equity_keeps_spy(monkeypatch):
    spy, btc = _bench_frames()
    monkeypatch.setattr(_bp4, 'instrument_class_for', lambda sid: 'equity')
    monkeypatch.setattr(_bp4.historical_regimes, 'regime_series',
                        lambda dates: pd.Series(['LOW_VOL'] * len(list(dates)), index=list(dates)))
    panel = _bp4.build_panel('S_e', _FakeConn(_crypto_trades()), pd.DataFrame(columns=['ticker', 'date', 'close']),
                             hv21_for=lambda t, d: None, bench_ret=spy, closes_for=lambda t: None,
                             bench_ret_by_ticker={'SPY': spy, 'BTC-USD': btc})
    assert panel['bench_ticker'] == 'SPY'
    assert all(abs(pt['spx_equity'] - 1.0) < 1e-9 for pt in panel['equity_curve'])


def test_build_panel_crypto_falls_back_to_spy_when_btc_absent(monkeypatch):
    spy, _ = _bench_frames()
    monkeypatch.setattr(_bp4, 'instrument_class_for', lambda sid: 'crypto')
    monkeypatch.setattr(_bp4.crypto_historical_regimes, 'regime_series',
                        lambda dates: pd.Series(['CRISIS'] * len(list(dates)), index=list(dates)))
    panel = _bp4.build_panel('S_c', _FakeConn(_crypto_trades()), pd.DataFrame(columns=['ticker', 'date', 'close']),
                             hv21_for=lambda t, d: None, bench_ret=spy, closes_for=lambda t: None,
                             bench_ret_by_ticker={'SPY': spy})
    assert panel['bench_ticker'] == 'SPY'              # honest label: built against SPY


def test_persist_panel_writes_bench_ticker():
    class _Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params): self.sql, self.params = sql, params
    class _Conn:
        def __init__(self): self.cur = _Cur()
        def cursor(self): return self.cur
        def commit(self): pass
    conn = _Conn()
    _bp4.persist_panel(conn, {'strategy_id': 'S_c', 'run_id': 'r', 'effective_sharpe': 1.0, 'cadence_days': 1.0,
                              'oue_over': 0, 'oue_under': 0, 'oue_expected': 1, 'oue_by_regime': {},
                              'oue_sigma_gate': 2.0, 'equity_curve': [], 'n_trades': 1, 'bench_ticker': 'BTC-USD'})
    assert 'bench_ticker' in conn.cur.sql
    assert conn.cur.params[-1] == 'BTC-USD'
