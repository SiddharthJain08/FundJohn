"""S_gdx_gmm_regime_timing_tv2 — GDX 2-component Gaussian Mixture regime timing.

Source: https://www.optionstocksmachines.com/post/2024-05-17-gaussian-mixture/
"Gaussian gold" (2024). A follow-up to the author's prior hierarchical-
clustering GDX regime post: fit a 2-component Gaussian Mixture Model on
GDX daily log returns, separate an "up" volatility-return cluster from a
"down" cluster, and go LONG only while classified in the up cluster
(FLAT otherwise). The author explicitly flags the raw, full-sample-fit
result as "too good to be true" (in-sample calibration with no
transaction costs) and reports a more realistic — still positive — result
once entry is lagged by one trading day to remove same-bar lookahead.

Unambiguous from the paper: 2-component GMM on GDX daily log returns;
LONG the up-cluster, FLAT the down-cluster; one-day entry lag.

Interpretation variant 2 of 2 (deliberately different, equally defensible
choices from a colleague's variant 1 on everything the paper leaves open
— a single full-sample GMM fit is in-sample by construction and the
paper never attempts a walk-forward version, so a production reading has
to decide HOW to roll it forward):

  - EXPANDING training window, not a fixed trailing window: the GMM is
    refit on ALL available daily log returns from inception through t-1
    (subject to the paper's own MIN_WINDOW=756-day minimum before the
    first fit is trusted), not a fixed trailing lookback that forgets
    old data as it ages out. A colleague doing variant 1 could reasonably
    keep the model local to recent volatility regimes with a trailing
    window; this variant instead lets the full historical record —
    including GDX's early-2010s and 2020-crash character — keep shaping
    today's cluster boundaries, closer to the paper's own full-sample
    calibration philosophy (just walked forward one day at a time
    instead of fit once on the whole series).
  - A POSTERIOR GATE, not hard argmax assignment: LONG is granted only
    when the up-cluster posterior probability clears POSTERIOR_GATE=0.65
    (stricter than the implicit 0.5 argmax cutoff); below the gate the
    position is FLAT regardless of which cluster nominally has the
    higher mean. Size is then scaled continuously with how far the
    posterior sits above the gate (linear ramp from 50% to 100% of
    base_size as posterior runs from 0.65 to 1.0), so conviction maps
    directly into position size rather than into a discrete confidence
    label layered on top of a binary assignment.
  - Regime scope: ALL FOUR canonical regimes, including CRISIS. GDX is
    gold MINERS (equity exposure to a hedge-asset miner), but gold's own
    "flight to safety" reputation is the economic reason anyone trades
    this name in the first place; this variant leans into that and lets
    the GMM's own posterior gate (not a blanket regime exclusion) decide
    whether CRISIS-period volatility clusters as "up" or "down" — a
    colleague doing variant 1 could reasonably exclude CRISIS on the
    view that GDX's operating/margin leverage dominates in a forced
    deleveraging; this variant trusts the model's regime-agnostic
    posterior instead.
  - random_state=7 with n_init=3 restarts (vs. a single init): EM on a
    2-component 1-D mixture is sensitive to its k-means++ seed; running
    3 independent initializations and keeping sklearn's best-likelihood
    fit is a materially more stable (if slightly more expensive) choice
    than trusting one seeded initialization, while remaining fully
    deterministic (base.py rule 3) under a fixed random_state.

instrument_class = 'etp' (single-ticker GDX; no universe_filter — fixed
ticker, not a predicate-selected universe).
"""
from __future__ import annotations

import sys
import numpy as np
import pandas as pd
from typing import List

from strategies.base import BaseStrategy, Signal

__all__ = ['GdxGmmRegimeTimingTv2']

INSTRUMENT_CLASS = 'etp'
STRATEGY_ID      = 'S_gdx_gmm_regime_timing_tv2'
TICKER           = 'GDX'

MIN_WINDOW     = 756   # minimum trailing days of history before the first EM fit (paper's min_lookback_required)
POSTERIOR_GATE = 0.65  # stricter-than-argmax posterior cutoff required to grant LONG
ATR_MULT       = 2.0
BASE_SIZE      = 0.10


def _fit_up_cluster_posterior(returns_history: np.ndarray, latest_return: float):
    """Fit a 2-component GMM on the EXPANDING `returns_history`, classify
    `latest_return` against the higher-mean ("up") component.

    Returns posterior_up: float in [0, 1], or None if the fit cannot be
    performed (import failure, degenerate / too-short history).
    """
    try:
        from sklearn.mixture import GaussianMixture
    except ImportError:
        return None

    x = returns_history.reshape(-1, 1)
    if np.nanstd(x) <= 0 or len(x) < 30:
        return None

    try:
        gmm = GaussianMixture(n_components=2, random_state=7, n_init=3, max_iter=200)
        gmm.fit(x)
    except Exception:
        return None

    means  = gmm.means_.reshape(-1)
    up_idx = int(np.argmax(means))

    try:
        probs = gmm.predict_proba(np.array([[latest_return]]))[0]
    except Exception:
        return None

    return float(probs[up_idx])


class GdxGmmRegimeTimingTv2(BaseStrategy):
    """2-component GMM regime filter on GDX daily log returns, expanding fit.

    Each day, fit a GaussianMixture(n_components=2) on ALL trailing daily
    log returns ending yesterday (expanding window, min history
    MIN_WINDOW), compute the posterior probability that yesterday's
    return belongs to the higher-mean "up" cluster, and emit LONG GDX
    today — sized by how far the posterior clears POSTERIOR_GATE — or
    FLAT otherwise (variant 2 of 2 — see module docstring).
    """

    id                = STRATEGY_ID
    name              = 'GdxGmmRegimeTimingTv2'
    description       = (
        '2-component GMM fit on the expanding history of GDX log returns; LONG, '
        'sized by posterior strength, while the lagged (t-1) return clears a '
        '0.65 up-cluster posterior gate, FLAT otherwise. Optionstocksmachines '
        '"Gaussian gold" (2024), variant 2 of 2.'
    )
    tier              = 3
    min_lookback      = MIN_WINDOW + 2
    active_in_regimes = ['LOW_VOL', 'TRANSITIONING', 'HIGH_VOL', 'CRISIS']
    instrument_class  = INSTRUMENT_CLASS
    MAX_SIGNALS       = 1

    def default_parameters(self) -> dict:
        return {'min_window': MIN_WINDOW, 'posterior_gate': POSTERIOR_GATE, 'base_size': BASE_SIZE}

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

        regime_state = regime.get('state', 'LOW_VOL')
        if not self.should_run(regime_state):
            print('[debug] signals=0', file=sys.stderr)
            return []

        if TICKER not in prices.columns:
            print('[debug] signals=0', file=sys.stderr)
            return []

        min_window = int(self.parameters.get('min_window', MIN_WINDOW))
        series = prices[TICKER].dropna()
        if len(series) < min_window + 2:
            print('[debug] signals=0', file=sys.stderr)
            return []

        log_px  = np.log(series.astype(float))
        log_ret = log_px.diff().dropna()
        if len(log_ret) < min_window + 1:
            print('[debug] signals=0', file=sys.stderr)
            return []

        # One-day entry lag: fit on the EXPANDING history ending at t-1
        # (excludes today's bar entirely) and classify t-1's own return —
        # today's position is set from yesterday's regime, never today's.
        lagged_ret   = log_ret.iloc[:-1]
        full_history = lagged_ret.values.astype(float)
        latest_ret   = float(lagged_ret.iloc[-1])

        posterior_up = _fit_up_cluster_posterior(full_history, latest_ret)
        if posterior_up is None:
            print('[debug] signals=0', file=sys.stderr)
            return []

        current_price  = float(series.iloc[-1])
        base_size       = float(self.parameters.get('base_size', BASE_SIZE))
        posterior_gate  = float(self.parameters.get('posterior_gate', POSTERIOR_GATE))
        scale           = self.position_scale(regime_state)

        signals: List[Signal] = []
        if posterior_up >= posterior_gate:
            if posterior_up >= 0.85:
                confidence = 'HIGH'
            elif posterior_up >= 0.75:
                confidence = 'MED'
            else:
                confidence = 'LOW'

            # Continuous conviction sizing: 50% of base_size at the gate,
            # ramping linearly to 100% of base_size as posterior -> 1.0.
            headroom   = max(0.0, min(1.0, (posterior_up - posterior_gate) / (1.0 - posterior_gate)))
            size_frac  = 0.5 + 0.5 * headroom
            pos_size   = round(min(base_size * scale * size_frac, 1.0), 4)

            stops = self.compute_stops_and_targets(
                series, direction='LONG', current_price=current_price,
                atr_multiplier=ATR_MULT, regime_state=regime_state,
            )
            signals.append(Signal(
                ticker            = TICKER,
                direction         = 'LONG',
                entry_price       = current_price,
                stop_loss         = float(stops['stop']),
                target_1          = float(stops['t1']),
                target_2          = float(stops['t2']),
                target_3          = float(stops['t3']),
                position_size_pct = pos_size,
                confidence        = confidence,
                signal_params     = {
                    'min_window':      min_window,
                    'cluster_state':   'up',
                    'posterior_up':    round(posterior_up, 4),
                    'posterior_gate':  posterior_gate,
                    'lagged_return':   round(latest_ret, 6),
                    'regime':          regime_state,
                },
            ))
        else:
            signals.append(Signal(
                ticker            = TICKER,
                direction         = 'FLAT',
                entry_price       = current_price,
                stop_loss         = current_price,
                target_1          = current_price,
                target_2          = current_price,
                target_3          = current_price,
                position_size_pct = 0.0,
                confidence        = 'LOW',
                signal_params     = {
                    'min_window':      min_window,
                    'cluster_state':   'down',
                    'posterior_up':    round(posterior_up, 4),
                    'posterior_gate':  posterior_gate,
                    'lagged_return':   round(latest_ret, 6),
                    'regime':          regime_state,
                },
            ))

        print(f'[debug] signals={len(signals)}', file=sys.stderr)
        return signals


# ── Regime-partitioned backtest ───────────────────────────────────────────────
if __name__ == '__main__':
    import json
    import os

    ROOT = os.environ.get('OPENCLAW_PARQUET_ROOT', '/root/openclaw/data/master')
    try:
        from sklearn.mixture import GaussianMixture

        long_df = pd.read_parquet(os.path.join(ROOT, 'prices.parquet'))
        wide    = long_df.pivot_table(index='date', columns='ticker', values='close')
        wide.index = pd.to_datetime(wide.index)
        wide = wide.sort_index().loc['2017-01-01':'2025-12-31']

        reg_df = pd.read_parquet(os.path.join(ROOT, 'historical_regimes.parquet'))
        reg_df['date'] = pd.to_datetime(reg_df['date'])
        regime_map = dict(zip(reg_df['date'], reg_df['regime']))

        rows = []
        if TICKER in wide.columns:
            s = wide[TICKER].dropna()
            log_ret = np.log(s.astype(float)).diff().dropna()

            if len(log_ret) >= MIN_WINDOW + 10:
                arr   = log_ret.values.astype(float)
                dates = log_ret.index

                in_position = False
                entry_idx   = None

                # Refit every REFIT_STRIDE bars on the EXPANDING history
                # (all data from inception through idx) to keep the
                # diagnostic backtest tractable; the live generate_signals()
                # above refits every call on whatever history it is handed.
                REFIT_STRIDE = 21
                up_idx_cached = None
                gmm_cached    = None

                for idx in range(MIN_WINDOW, len(arr) - 1):
                    if (idx - MIN_WINDOW) % REFIT_STRIDE == 0 or gmm_cached is None:
                        train = arr[:idx].reshape(-1, 1)  # expanding, not trailing
                        if np.nanstd(train) > 0:
                            try:
                                gmm_cached = GaussianMixture(n_components=2, random_state=7, n_init=3, max_iter=200)
                                gmm_cached.fit(train)
                                up_idx_cached = int(np.argmax(gmm_cached.means_.reshape(-1)))
                            except Exception:
                                gmm_cached = None

                    if gmm_cached is None:
                        continue

                    # Classify day idx's return (lagged); position applies to day idx+1.
                    probs = gmm_cached.predict_proba([[arr[idx]]])[0]
                    posterior_up = float(probs[up_idx_cached])
                    above = posterior_up >= POSTERIOR_GATE
                    sig_date = dates[idx + 1]  # the day the position is held

                    if in_position and not above:
                        exit_price  = float(s.reindex([sig_date]).iloc[0]) if sig_date in s.index else None
                        entry_price = float(s.reindex([dates[entry_idx + 1]]).iloc[0]) if (entry_idx is not None and dates[entry_idx + 1] in s.index) else None
                        if exit_price is not None and entry_price is not None and entry_price > 0:
                            raw_ret = (exit_price - entry_price) / entry_price
                            rows.append({
                                'strategy_id':  STRATEGY_ID,
                                'signal_date':  str(dates[entry_idx + 1].date()),
                                'regime_state': regime_map.get(dates[entry_idx + 1], 'LOW_VOL'),
                                'pnl':          float(raw_ret),
                                'r_multiple':   float(raw_ret / 0.05),
                            })
                        in_position = False

                    if not in_position and above:
                        in_position = True
                        entry_idx = idx

        trades_df = pd.DataFrame(rows)
        print(f'[backtest] total trades: {len(trades_df)}', file=sys.stderr)

        sys.path.insert(0, '/root/openclaw/src')
        from backtest.quick_backtest import run_backtest_with_regime_partition
        result = run_backtest_with_regime_partition(
            trades_df,
            strategy_id=STRATEGY_ID,
            thresholds={'min_sharpe': 0.5, 'min_trade_count': 20, 'min_avg_r': 0.0},
        )
        print(json.dumps(result, indent=2, default=str))
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f'[backtest] error: {e}', file=sys.stderr)
        sys.exit(1)
