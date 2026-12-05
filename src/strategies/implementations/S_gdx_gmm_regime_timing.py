"""S_gdx_gmm_regime_timing — GDX 2-component Gaussian Mixture regime timing.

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

Interpretation variant 1 of 2 (a colleague coding variant 2 would make
different, equally defensible choices on everything the paper leaves
open — a single full-sample GMM fit is in-sample by construction and
cannot be ported into a live/walk-forward pipeline as written, so a
production reading has to decide HOW to walk it forward; the paper is
silent on this because it never attempts one):

  - Rolling TRAINING WINDOW, not expanding/full-history: the GMM is
    refit each bar on exactly the trailing WINDOW=756 days (the paper's
    own `min_lookback_required`) of log returns ending at t-1, then used
    only to classify day t-1's return (which sets the lagged LONG/FLAT
    state for day t). A colleague doing variant 2 would more naturally
    refit on an ever-growing expanding window from inception, which
    lets decade-old return regimes keep influencing today's cluster
    boundaries; this variant instead keeps the model local to recent
    volatility regimes and forgets GDX's early-2010s/2020-crash
    character once it rolls out of the window — a materially different
    (and, for a mixture over a mean-reverting volatility process,
    arguably more defensible) fit.
  - HARD cluster assignment (argmax posterior) for direction, but a
    SOFT posterior probability used only to grade confidence (HIGH
    >= 0.80, MED >= 0.60, LOW otherwise) rather than requiring a fixed
    hard threshold (e.g. posterior > 0.7) to flip into the up-regime at
    all. Variant 2 could reasonably require a stricter posterior cutoff
    before granting LONG; this variant takes the up/down vote as given
    by the model and only uses the posterior strength to size
    conviction, trusting the EM assignment itself over an extra
    hand-tuned gate.
  - Regime scope: LOW_VOL + TRANSITIONING + HIGH_VOL, excluding CRISIS.
    GDX (gold MINERS, an equity, not bullion) carries operating and
    margin leverage that tends to amplify forced-deleveraging crashes
    rather than hedge them — unlike GLD. A colleague leaning on gold's
    usual "flight to safety" reputation would more naturally run this
    in all four regimes (or CRISIS-only); this variant instead treats
    CRISIS as the one regime where GDX's equity-like beta dominates its
    gold-like hedge properties and sits it out.
  - random_state=42 fixed on the GaussianMixture for determinism (base.py
    rule 3: "No randomness unless seeded for reproducibility" — EM is
    sensitive to k-means++ initialization, so an unseeded fit would make
    the same historical day classify differently across runs).

instrument_class = 'etp' (single-ticker GDX; no universe_filter — fixed
ticker, not a predicate-selected universe).
"""
from __future__ import annotations

import sys
import numpy as np
import pandas as pd
from typing import List

from strategies.base import BaseStrategy, Signal

__all__ = ['GdxGmmRegimeTiming']

INSTRUMENT_CLASS = 'etp'
STRATEGY_ID      = 'S_gdx_gmm_regime_timing'
TICKER           = 'GDX'

WINDOW     = 756   # trailing trading days used to fit the GMM (~3y)
ATR_MULT   = 2.0
BASE_SIZE  = 0.10


def _fit_up_cluster_posterior(returns_window: np.ndarray, latest_return: float):
    """Fit a 2-component GMM on `returns_window`, classify `latest_return`.

    Returns (is_up: bool, posterior_up: float) or (None, None) if the fit
    cannot be performed (import failure, degenerate window).
    """
    try:
        from sklearn.mixture import GaussianMixture
    except ImportError:
        return None, None

    x = returns_window.reshape(-1, 1)
    if np.nanstd(x) <= 0 or len(x) < 30:
        return None, None

    try:
        gmm = GaussianMixture(n_components=2, random_state=42, max_iter=200)
        gmm.fit(x)
    except Exception:
        return None, None

    means = gmm.means_.reshape(-1)
    up_idx = int(np.argmax(means))

    probs = gmm.predict_proba(np.array([[latest_return]]))[0]
    is_up = int(np.argmax(probs)) == up_idx
    posterior_up = float(probs[up_idx])
    return is_up, posterior_up


class GdxGmmRegimeTiming(BaseStrategy):
    """2-component GMM regime filter on GDX daily log returns.

    Each day, fit a GaussianMixture(n_components=2) on the trailing
    WINDOW daily log returns ending yesterday, classify yesterday's
    return into the up-cluster (higher mean) or down-cluster, and emit
    LONG GDX today if up-cluster, FLAT otherwise (variant 1 of 2 —
    see module docstring for the rolling-window / regime-scope choices).
    """

    id                = STRATEGY_ID
    name              = 'GdxGmmRegimeTiming'
    description       = (
        '2-component GMM fit on trailing 756-day GDX log returns; LONG '
        'while the lagged (t-1) return classifies into the higher-mean '
        '"up" cluster, FLAT otherwise. Optionstocksmachines "Gaussian '
        'gold" (2024), variant 1 of 2.'
    )
    tier              = 3
    min_lookback      = WINDOW + 2
    active_in_regimes = ['LOW_VOL', 'TRANSITIONING', 'HIGH_VOL']
    instrument_class  = INSTRUMENT_CLASS
    MAX_SIGNALS       = 1

    def default_parameters(self) -> dict:
        return {'window': WINDOW, 'base_size': BASE_SIZE}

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

        window = int(self.parameters.get('window', WINDOW))
        series = prices[TICKER].dropna()
        if len(series) < window + 2:
            print('[debug] signals=0', file=sys.stderr)
            return []

        log_px  = np.log(series.astype(float))
        log_ret = log_px.diff().dropna()
        if len(log_ret) < window + 1:
            print('[debug] signals=0', file=sys.stderr)
            return []

        # One-day entry lag: fit on the window ending at t-1 (excludes
        # today's bar entirely) and classify t-1's own return — today's
        # position is set from yesterday's regime, never today's.
        lagged_ret   = log_ret.iloc[:-1]
        train_window = lagged_ret.iloc[-window:].values.astype(float)
        latest_ret   = float(lagged_ret.iloc[-1])

        is_up, posterior_up = _fit_up_cluster_posterior(train_window, latest_ret)
        if is_up is None:
            print('[debug] signals=0', file=sys.stderr)
            return []

        current_price = float(series.iloc[-1])
        base_size     = float(self.parameters.get('base_size', BASE_SIZE))
        scale         = self.position_scale(regime_state)

        signals: List[Signal] = []
        if is_up:
            if posterior_up >= 0.80:
                confidence = 'HIGH'
            elif posterior_up >= 0.60:
                confidence = 'MED'
            else:
                confidence = 'LOW'

            pos_size = round(min(base_size * scale, 1.0), 4)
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
                    'window':         window,
                    'cluster_state':  'up',
                    'posterior_up':   round(posterior_up, 4),
                    'lagged_return':  round(latest_ret, 6),
                    'regime':         regime_state,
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
                    'window':         window,
                    'cluster_state':  'down',
                    'posterior_up':   round(posterior_up, 4),
                    'lagged_return':  round(latest_ret, 6),
                    'regime':         regime_state,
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

            if len(log_ret) >= WINDOW + 10:
                arr   = log_ret.values.astype(float)
                dates = log_ret.index

                in_position = False
                entry_idx   = None

                # Refit every REFIT_STRIDE bars to keep the diagnostic
                # backtest fast; the live generate_signals() above refits
                # every call (cheap: 756-point, 2-component 1-D fit).
                REFIT_STRIDE = 21
                up_idx_cached = None
                gmm_cached    = None

                for idx in range(WINDOW, len(arr) - 1):
                    if (idx - WINDOW) % REFIT_STRIDE == 0 or gmm_cached is None:
                        train = arr[idx - WINDOW:idx].reshape(-1, 1)
                        if np.nanstd(train) > 0:
                            try:
                                gmm_cached = GaussianMixture(n_components=2, random_state=42, max_iter=200)
                                gmm_cached.fit(train)
                                up_idx_cached = int(np.argmax(gmm_cached.means_.reshape(-1)))
                            except Exception:
                                gmm_cached = None

                    if gmm_cached is None:
                        continue

                    # Classify day idx's return (lagged); position applies to day idx+1.
                    probs = gmm_cached.predict_proba([[arr[idx]]])[0]
                    above = int(np.argmax(probs)) == up_idx_cached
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
