"""
P/E Multiple Threshold Reversion (optionstocksmachines.com, "Null hypothesis", 2019).

Thesis: a stock's trailing-twelve-month P/E multiple mean-reverts around its
own historical extremes. The source paper itself proposes TWO variants on
this theme: (1) fixed absolute thresholds (~10x/~20x, calibrated on a single
name) and (2) a short-moving-average-crossover rule — LONG when a 22-day
moving average of the TTM P/E crosses back above the current TTM P/E (the
multiple has snapped below its own recent run-rate), FLAT when the MA
crosses below the current multiple. Interpretation variant 2 (of 2): takes
the paper's own "variant_2" MA-crossover rule literally (sign/parameters
unchanged from the pseudocode) rather than the percentile-threshold
generalization. TTM EPS is sourced from `earnings.parquet` reported
`eps_actual` (trailing 4 *actual reports*, not `financials.parquet`'s
filing-derived quarterly EPS) — the report `date` column is itself the
public announcement date, so it doubles as the point-in-time `available_at`
with no separate lag estimate needed, unlike the financials-filing route.
"""
from __future__ import annotations
import os
import sys
import pandas as pd
from typing import List, Optional
from strategies.base import BaseStrategy, Signal, REGIME_POSITION_SCALE, REGIME_ATR_SCALE
from strategies.universe_default import large_cap as universe_filter
from strategies.asof import asof_align
from strategies.windows import crossing

INSTRUMENT_CLASS = 'equity'

__all__ = ['PeMultipleThresholdReversionTv2']

_ROOT = os.path.join(os.path.dirname(__file__), '..', '..', '..')
EARNINGS_PARQUET = os.path.abspath(os.path.join(_ROOT, 'data', 'master', 'earnings.parquet'))

_EARNINGS_CACHE: Optional[pd.DataFrame] = None


def _load_earnings_actuals() -> pd.DataFrame:
    """earnings.parquet -> DataFrame[ticker, date, eps_actual], module-cached.

    `date` is the public report date (confirmed convention elsewhere in this
    codebase, e.g. S_earnings_sue_pead) so it is used directly as
    `available_at` — no filing-lag estimate required."""
    global _EARNINGS_CACHE
    if _EARNINGS_CACHE is not None:
        return _EARNINGS_CACHE
    if not os.path.isfile(EARNINGS_PARQUET):
        _EARNINGS_CACHE = pd.DataFrame()
        return _EARNINGS_CACHE
    try:
        df = pd.read_parquet(EARNINGS_PARQUET, columns=['ticker', 'date', 'eps_actual'])
        df['date'] = pd.to_datetime(df['date'], errors='coerce')
        df = df.dropna(subset=['ticker', 'date', 'eps_actual']).sort_values(['ticker', 'date'])
        _EARNINGS_CACHE = df.reset_index(drop=True)
    except Exception:
        _EARNINGS_CACHE = pd.DataFrame()
    return _EARNINGS_CACHE


class PeMultipleThresholdReversionTv2(BaseStrategy):
    """LONG when a name's trailing 22d MA of TTM P/E crosses above the
    current TTM P/E (multiple dipped below its own short-run average);
    FLAT when the MA crosses back below the current multiple."""

    id                = 'S_pe_multiple_threshold_reversion_tv2'
    name              = 'PeMultipleThresholdReversionTv2'
    description       = ('TTM P/E MA-crossover reversion: LONG when the 22d MA of a name\'s TTM '
                          'P/E crosses above the current multiple, FLAT on the opposite cross')
    tier              = 2
    active_in_regimes = ['LOW_VOL', 'TRANSITIONING', 'HIGH_VOL']
    min_lookback      = 1260

    def default_parameters(self) -> dict:
        return {
            'ma_window':       22,    # paper's variant_2: 22-trading-day MA of the TTM P/E
            'min_pe_history':  252,   # min daily P/E observations before trusting the MA
            'base_size':       0.05,
        }

    def _ttm_eps_panel(self, tickers: List[str], price_index: pd.DatetimeIndex) -> pd.DataFrame:
        """Point-in-time trailing-4-report EPS per ticker from reported actuals,
        aligned onto price_index with no look-ahead (report date = available_at)."""
        e = _load_earnings_actuals()
        if e.empty:
            return pd.DataFrame(index=price_index)
        e = e[e['ticker'].isin(tickers)].copy()
        if e.empty:
            return pd.DataFrame(index=price_index)
        e['ttm_eps'] = (e.groupby('ticker')['eps_actual']
                          .rolling(4, min_periods=4).sum()
                          .reset_index(level=0, drop=True))
        e = e.dropna(subset=['ttm_eps'])
        if e.empty:
            return pd.DataFrame(index=price_index)

        cols = {}
        for ticker, g in e.groupby('ticker'):
            right = g[['date', 'ttm_eps']].rename(columns={'date': 'available_at'})
            aligned = asof_align(right, price_index, on='available_at')
            cols[ticker] = aligned['ttm_eps']
        return pd.DataFrame(cols, index=price_index)

    def generate_signals(self, prices: pd.DataFrame, regime: dict, universe: List[str], aux_data: dict = None) -> List[Signal]:
        if prices is None or prices.empty:
            print('[debug] signals=0', file=sys.stderr)
            return []
        regime_state = regime.get('state', 'LOW_VOL')
        if not self.should_run(regime_state):
            print('[debug] signals=0', file=sys.stderr)
            return []

        p = self.parameters
        ma_window = p.get('ma_window', 22)
        min_hist  = p.get('min_pe_history', 252)

        available = [t for t in universe if t in prices.columns and not t.startswith('^')
                     and not t.endswith('=F') and '-USD' not in t]
        if len(available) < 10 or len(prices) < min_hist:
            print('[debug] signals=0', file=sys.stderr)
            return []

        prices_u = prices[available].ffill()
        ttm_eps = self._ttm_eps_panel(available, prices_u.index)
        if ttm_eps.empty:
            print('[debug] signals=0 (no earnings coverage)', file=sys.stderr)
            return []

        common = [t for t in available if t in ttm_eps.columns]
        if not common:
            print('[debug] signals=0 (no overlap with price panel)', file=sys.stderr)
            return []

        pe = prices_u[common].where(ttm_eps[common] > 0) / ttm_eps[common].where(ttm_eps[common] > 0)
        ma = pe.rolling(ma_window, min_periods=ma_window).mean()

        scale = self.position_scale(regime_state)
        pos_size = round(p.get('base_size', 0.05) * scale, 4)

        signals: List[Signal] = []
        for ticker in common:
            pe_t = pe[ticker]
            ma_t = ma[ticker]
            if pe_t.notna().sum() < min_hist:
                continue
            entry_trigger = crossing(ma_t, pe_t, direction='up')     # MA crosses above current P/E
            exit_trigger  = crossing(ma_t, pe_t, direction='down')   # MA crosses below current P/E
            current_price = float(prices_u[ticker].iloc[-1])
            if current_price <= 0 or pd.isna(current_price):
                continue
            series = prices_u[ticker].dropna()
            if len(series) < 20:
                continue

            if bool(entry_trigger.iloc[-1]):
                stops = self.compute_stops_and_targets(series, 'LONG', current_price, regime_state=regime_state)
                pe_now = float(pe_t.iloc[-1])
                ma_now = float(ma_t.iloc[-1])
                gap = (ma_now - pe_now) / ma_now if ma_now > 0 else 0.0
                confidence = 'HIGH' if gap >= 0.10 else ('MED' if gap >= 0.0 else 'LOW')
                signals.append(Signal(
                    ticker=ticker, direction='LONG', entry_price=current_price,
                    stop_loss=stops['stop'], target_1=stops['t1'], target_2=stops['t2'], target_3=stops['t3'],
                    position_size_pct=pos_size, confidence=confidence,
                    signal_params={'ltm_pe': round(pe_now, 2), 'ma22_pe': round(ma_now, 2),
                                   'regime': regime_state, 'scale': scale},
                ))
            elif bool(exit_trigger.iloc[-1]):
                signals.append(Signal(
                    ticker=ticker, direction='FLAT', entry_price=current_price,
                    stop_loss=round(current_price * 0.95, 4),
                    target_1=current_price, target_2=current_price, target_3=current_price,
                    position_size_pct=0.0, confidence='MED',
                    signal_params={'ltm_pe': round(float(pe_t.iloc[-1]), 2),
                                   'ma22_pe': round(float(ma_t.iloc[-1]), 2),
                                   'trigger': 'ma22_cross_below_pe', 'regime': regime_state},
                ))

        print(f'[debug] signals={len(signals)}', file=sys.stderr)
        return signals[:self.MAX_SIGNALS]
