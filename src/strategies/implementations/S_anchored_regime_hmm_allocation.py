"""S_anchored_regime_hmm_allocation — Anchored macro-regime tactical allocation.

Source: arXiv 2611.41189 "Anchored Identification of Market Regimes for
Dynamic Asset Allocation" (Allain & Kogelbauer, 2026). Reported Sharpe 1.19,
max drawdown 17.08% over 1990-01..2026-04 for a semi-supervised ("anchored")
HMM/mixture-model regime classifier benchmarked against unsupervised Hungarian
matching and constrained EM; labels are anchored to 14 historical exemplar
months pre-tagged {crisis, inflation, expansion, fragile} so they stay
economically meaningful across re-estimation. A fixed three-asset allocation
rule is then conditioned on the identified regime.

Hypothesis ported: label stability from anchoring (fixed, economically
interpretable regime centroids rather than a free EM fit matched back to
templates) carries the value, not the exact Student-t mixture machinery —
this port keeps the anchor idea and drops the mixture/HMM fit itself.

Interpretation variant 1 of 1 (abstract-only extraction, no public code,
`extraction_source: abstract`):
  - The paper's "12 monthly macro-financial indicators" are not enumerated
    in the abstract. This port anchors on the 5 macro.parquet series that
    span growth / inflation / stress: INDPRO (growth), DGS10 trend +
    DCOILWTICO momentum (inflation pressure), BAMLH0A0HYM2 + VIX (stress).
    CPIAUCSL/UNRATE/PAYEMS/GDP are mapped in aux_data_loader's release-lag
    table but not yet ingested.
  - "Anchoring" is reproduced as FIXED, pre-defined decision boundaries (a
    growth/inflation quadrant with a stress override for crisis) rather than
    fitting a mixture + HMM each refresh and Hungarian-matching its
    free-floating clusters back onto the 14 exemplars — the free-fit-then-
    match step is exactly what the paper's abstract says anchoring was
    built to stabilize, so going straight to fixed boundaries is a more
    literal reading of the mechanism's intent than re-deriving unsupervised
    clusters here only to discard them via the anchor step. A colleague
    coding variant 2 could instead fit sklearn.mixture.GaussianMixture with
    means initialised at (and lightly regularised toward) the 14 exemplar
    feature vectors — closer to the paper's literal method, materially more
    compute per refit for a four-regime monthly classifier.
  - Three-asset universe: SPY (equities) / TLT (long bonds) / GLD (gold) —
    the paper doesn't name tickers; this is the canonical cross-asset trio
    used by every other regime-rotation strategy in this fleet.
  - Monthly rebalance (spec-stated); the regime classification is cached
    per calendar month, refreshed on the first call of a new month (same
    caching pattern as S_markov_switching_qqq_crash_timing's weekly cache).

instrument_class = 'etp' (fixed 3-ticker basket; manifest sets
backtest_tickers, no universe_filter).
"""
from __future__ import annotations

import sys
from typing import List

import pandas as pd

from strategies.base import BaseStrategy, Signal

__all__ = ['AnchoredRegimeHmmAllocation']

INSTRUMENT_CLASS = 'etp'
STRATEGY_ID      = 'S_anchored_regime_hmm_allocation'

TICKERS = ('SPY', 'TLT', 'GLD')

MIN_LOOKBACK    = 756    # spec min_lookback_required
GROWTH_MIN_OBS  = 36     # monthly obs (~3y) before the growth z-score is trusted
GROWTH_Z_WINDOW = 120    # ~10y of monthly INDPRO YoY growth
STRESS_MIN_OBS  = 60
STRESS_Z_WINDOW = 756    # ~3y trading days
TREND_DAYS      = 252    # ~1y lookback for rate trend / oil momentum
CRISIS_Z        = 1.25   # stress z-score anchor for the 'crisis' template

# Fixed, anchored three-asset allocation per identified regime (fraction of
# book, pre regime-of-record position scale).
ALLOCATION = {
    'expansion': {'SPY': 0.75, 'TLT': 0.00, 'GLD': 0.00},
    'inflation': {'SPY': 0.15, 'TLT': 0.00, 'GLD': 0.55},
    'fragile':   {'SPY': 0.00, 'TLT': 0.65, 'GLD': 0.10},
    'crisis':    {'SPY': 0.00, 'TLT': 0.45, 'GLD': 0.20},
}


def _trailing_z(series: pd.Series, window: int, min_obs: int):
    """Last-value z-score over the trailing `window` obs (ddof=1); None if
    the series is missing / too short / degenerate."""
    if not isinstance(series, pd.Series):
        return None
    s = series.dropna().astype(float)
    if len(s) < min_obs:
        return None
    tail = s.iloc[-window:] if len(s) >= window else s
    if len(tail) < min_obs:
        return None
    std = tail.std(ddof=1)
    if not std or std != std or std <= 0:
        return None
    return float((tail.iloc[-1] - tail.mean()) / std)


def _growth_z(macro: dict):
    s = macro.get('INDPRO')
    if not isinstance(s, pd.Series):
        return None
    s = s.dropna().astype(float)
    if len(s) < GROWTH_MIN_OBS + 12:
        return None
    yoy = s.pct_change(12).dropna()
    return _trailing_z(yoy, GROWTH_Z_WINDOW, GROWTH_MIN_OBS)


def _inflation_z(macro: dict):
    parts = []
    dgs10 = macro.get('DGS10')
    if isinstance(dgs10, pd.Series):
        d = dgs10.dropna().astype(float)
        if len(d) > TREND_DAYS:
            z = _trailing_z(d.diff(TREND_DAYS).dropna(), STRESS_Z_WINDOW, STRESS_MIN_OBS)
            if z is not None:
                parts.append(z)
    oil = macro.get('DCOILWTICO')
    if isinstance(oil, pd.Series):
        o = oil.dropna().astype(float)
        if len(o) > TREND_DAYS:
            z = _trailing_z(o.pct_change(TREND_DAYS).dropna(), STRESS_Z_WINDOW, STRESS_MIN_OBS)
            if z is not None:
                parts.append(z)
    return float(sum(parts) / len(parts)) if parts else None


def _stress_z(macro: dict):
    parts = []
    for name in ('BAMLH0A0HYM2', 'VIX'):
        s = macro.get(name)
        if isinstance(s, pd.Series):
            z = _trailing_z(s.dropna().astype(float), STRESS_Z_WINDOW, STRESS_MIN_OBS)
            if z is not None:
                parts.append(z)
    return float(sum(parts) / len(parts)) if parts else None


def _classify(growth_z, inflation_z, stress_z):
    """Fixed, anchored quadrant classifier -> (regime_label|None, strength)."""
    if growth_z is None and inflation_z is None and stress_z is None:
        return None, 0.0
    if stress_z is not None and stress_z > CRISIS_Z:
        return 'crisis', abs(stress_z)
    g = growth_z or 0.0
    i = inflation_z or 0.0
    if i > 0:
        return 'inflation', abs(i)
    if g > 0:
        return 'expansion', abs(g)
    return 'fragile', max(abs(g), abs(i))


class AnchoredRegimeHmmAllocation(BaseStrategy):
    """Anchored macro quadrant (crisis/inflation/expansion/fragile) drives a
    fixed monthly SPY/TLT/GLD allocation. See module docstring for the
    anchoring-as-fixed-boundaries interpretation."""

    id                = STRATEGY_ID
    name              = 'AnchoredRegimeHmmAllocation'
    description       = ('Anchored macro-regime (crisis/inflation/expansion/fragile) quadrant '
                          'classifier on growth (INDPRO), inflation pressure (DGS10 trend + '
                          'WTI momentum) and stress (HY spread + VIX) drives a fixed monthly '
                          'SPY/TLT/GLD allocation. Allain & Kogelbauer (2026), variant 1 of 1.')
    tier              = 2
    signal_frequency  = 'monthly'
    min_lookback      = MIN_LOOKBACK
    active_in_regimes = ['LOW_VOL', 'TRANSITIONING', 'HIGH_VOL', 'CRISIS']
    instrument_class  = INSTRUMENT_CLASS
    MAX_SIGNALS       = len(TICKERS)

    def generate_signals(
        self,
        prices:   pd.DataFrame,
        regime:   dict,
        universe: List[str],
        aux_data: dict = None,
    ) -> List[Signal]:
        if prices is None or prices.empty:
            print('[debug] signals=0', file=sys.stderr)
            return []
        if any(t not in prices.columns for t in TICKERS):
            print('[debug] signals=0 (missing leg)', file=sys.stderr)
            return []
        if len(prices) < self.min_lookback:
            print(f'[debug] signals=0 (history {len(prices)})', file=sys.stderr)
            return []

        regime_state = regime.get('state', 'LOW_VOL') if isinstance(regime, dict) else 'LOW_VOL'
        if not self.should_run(regime_state):
            print('[debug] signals=0 (regime gate)', file=sys.stderr)
            return []

        macro = (aux_data or {}).get('macro') or {}
        last_date = prices.index[-1]
        month_key = (last_date.year, last_date.month) if hasattr(last_date, 'year') else None
        cache = self.__dict__.setdefault('_regime_cache', {})
        if month_key is None or cache.get('month') != month_key:
            growth_z    = _growth_z(macro)
            inflation_z = _inflation_z(macro)
            stress_z    = _stress_z(macro)
            label, strength = _classify(growth_z, inflation_z, stress_z)
            cache.update(month=month_key, label=label, strength=strength,
                         growth_z=growth_z, inflation_z=inflation_z, stress_z=stress_z)

        label = cache.get('label')
        if label is None:
            print('[debug] signals=0 (no macro evidence)', file=sys.stderr)
            return []

        weights  = ALLOCATION[label]
        scale    = self.position_scale(regime_state)
        strength = float(cache.get('strength') or 0.0)
        confidence = 'HIGH' if strength >= 1.0 else ('MED' if strength >= 0.3 else 'LOW')

        signals: List[Signal] = []
        for ticker, weight in weights.items():
            if weight <= 0:
                continue
            series = prices[ticker].dropna()
            if series.empty:
                continue
            current_price = float(series.iloc[-1])
            if not (current_price == current_price and current_price > 0):
                continue
            pos_size = round(weight * scale, 4)
            if pos_size < 0.005:
                continue
            stops = self.compute_stops_and_targets(
                series, 'LONG', current_price, regime_state=regime_state,
            )
            signals.append(Signal(
                ticker            = ticker,
                direction         = 'LONG',
                entry_price       = current_price,
                stop_loss         = float(stops['stop']),
                target_1          = float(stops['t1']),
                target_2          = float(stops['t2']),
                target_3          = float(stops['t3']),
                position_size_pct = pos_size,
                confidence        = confidence,
                signal_params     = {
                    'anchored_regime': label,
                    'growth_z':        round(float(cache.get('growth_z') or 0.0), 4),
                    'inflation_z':     round(float(cache.get('inflation_z') or 0.0), 4),
                    'stress_z':        round(float(cache.get('stress_z') or 0.0), 4),
                    'weight':          weight,
                    'regime':          regime_state,
                },
            ))

        print(f'[debug] signals={len(signals)} anchored_regime={label}', file=sys.stderr)
        return signals


# ---------------------------------------------------------------------------
# Regime-partitioned backtest
# ---------------------------------------------------------------------------
if __name__ == '__main__':
    import json as _json
    from backtest.unified_backtest import load_prices_panels, load_regimes
    from strategies.aux_data_loader import load_aux_data

    prices_df, _bars = load_prices_panels(tickers=list(TICKERS))
    reg_series = load_regimes()

    strat = AnchoredRegimeHmmAllocation()
    idx = prices_df.index
    start = max(strat.min_lookback, 400)
    HOLD_DAYS = 21  # ~1 month forward

    rows = []
    last_month = None
    for i in range(start, len(idx) - HOLD_DAYS):
        d = idx[i]
        month_key = (d.year, d.month)
        if month_key == last_month:
            continue  # one decision per calendar month, like the live cadence
        last_month = month_key

        xd = idx[i + HOLD_DAYS]
        prices_upto = prices_df.iloc[: i + 1]
        aux = load_aux_data(d.strftime('%Y-%m-%d'))

        prior_regimes = reg_series[reg_series.index <= d]
        rstate = str(prior_regimes.iloc[-1]) if not prior_regimes.empty else 'LOW_VOL'
        regime_dict = {'state': rstate}

        sigs = strat.generate_signals(prices_upto, regime_dict, list(TICKERS), aux_data=aux)
        for sig in sigs:
            leg = prices_df[sig.ticker].dropna()
            if d not in leg.index or xd not in leg.index:
                continue
            c0 = float(leg.loc[d])
            cx = float(leg.loc[xd])
            if c0 <= 0:
                continue
            pnl = (cx - c0) / c0
            stop_dist = max(abs(c0 - sig.stop_loss), 1e-6)
            rows.append({
                'strategy_id': STRATEGY_ID, 'signal_date': d, 'regime_state': rstate,
                'pnl': pnl, 'r_multiple': round(pnl * c0 / stop_dist, 4),
            })

    trades_df = pd.DataFrame(rows)
    print(f'[backtest] {len(trades_df)} trades', file=sys.stderr)

    from backtest.quick_backtest import run_backtest_with_regime_partition
    result = run_backtest_with_regime_partition(
        trades_df, strategy_id=STRATEGY_ID,
        thresholds={'min_sharpe': 0.5, 'min_trade_count': 20, 'min_avg_r': 0.0},
    )
    print(_json.dumps(result, indent=2, default=str))
