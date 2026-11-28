"""
Markov-Switching QQQ Crash Timing (interpretation variant 2 of 2)

Source: arXiv 2611.26716v1 "Are Calibrated Decision Models Calibrated on
Markets? Geolocated News, Markov Switching and a System One Model for
Nasdaq-100 Allocation" (Zajac & Dyrek, 2026). Ports ONLY the paper's
Markov-switching regime-timing component (the LLM 'Jev' news signal is not
reproducible here and is excluded, per the extracted strategy spec).

Thesis: fit a 2-state Markov-switching model on trailing QQQ daily log
returns, allocate to QQQ scaled by a half-Kelly fraction that shrinks
continuously as the posterior ("filtered") probability of the
higher-variance ("crash") state rises, going fully FLAT only once that
probability is extreme.

Deliberate interpretation choices where the paper/spec under-specifies —
chosen to be a DIFFERENT defensible reading than variant 1:
  - Estimation window: an EXPANDING window from the start of the series
    (matching the pseudocode's "estimation window from 1990" literally),
    capped at MAX_FIT_OBS once it grows that large so EM refit cost stays
    bounded over a multi-decade backtest -- i.e. expanding, then rolling.
    Variant 1 instead used a fixed ~3-year rolling window throughout.
  - Model specification: mean is NON-switching (`switching_trend=False`),
    only variance switches between the two states -- the classic
    Markov-switching-variance reading of "two-regime model", closer to a
    Markov-switching-GARCH treatment where the regime is a pure vol
    state. Variant 1 instead let the mean switch per regime too.
  - Refit cadence: a genuine calendar week (ISO (year, week) rollover),
    not a fixed count of trading days -- a different but equally literal
    reading of "each week compute posterior probability".
  - Allocation rule: half-Kelly computed from the POSTERIOR-PROBABILITY
    BLEND of both states' variances (mean is shared, so only the
    variance blend matters) -- this shrinks the position continuously as
    P(crash) rises, rather than snapping discretely at a cutoff. A hard
    FLAT only triggers once P(crash) exceeds CRASH_PROB_THRESHOLD = 0.75
    (variant 1 used a 0.50 binary switch with no continuous shrinkage).

State: candidate. Not reviewed for live trading.
"""
from __future__ import annotations

import sys
from typing import List

import numpy as np
import pandas as pd

from strategies.base import BaseStrategy, Signal
from strategies.safe_ops import safe_div, clip_pos

__all__ = ['MarkovSwitchingQqqCrashTimingTv2']

INSTRUMENT_CLASS = 'etp'

TICKER = 'QQQ'

# Spec's own min_lookback_required -- gates the first signal.
MIN_FIT_OBS = 1260          # ~5 trading years
# Expanding window is capped here once it grows this large (bounds EM cost
# over a multi-decade backtest); below the cap the window is expanding.
MAX_FIT_OBS = 2520          # ~10 trading years
# Hard FLAT cutoff on posterior crash-state probability. Below this the
# position is scaled continuously via the blended-variance half-Kelly.
CRASH_PROB_THRESHOLD = 0.75
# Half-Kelly cap on the base (pre regime-scale) position fraction.
KELLY_CAP = 0.20


class MarkovSwitchingQqqCrashTimingTv2(BaseStrategy):
    """2-state Markov-switching-variance crash timer with continuous
    (posterior-blended) half-Kelly sizing on QQQ allocation."""

    id                = 'S_markov_switching_qqq_crash_timing_tv2'
    name              = 'MarkovSwitchingQqqCrashTimingTv2'
    description       = (
        'Weekly 2-state Markov-switching-variance fit on QQQ log returns '
        '(constant mean, expanding-then-capped window); half-Kelly size '
        'from the P(crash)-weighted blend of both states\' variance, '
        'continuously shrunk as P(crash) rises, FLAT only above 0.75.'
    )
    tier              = 2
    min_lookback      = MIN_FIT_OBS
    active_in_regimes = ['LOW_VOL', 'TRANSITIONING', 'HIGH_VOL', 'CRISIS']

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

        closes = prices[TICKER].dropna()
        if len(closes) < MIN_FIT_OBS + 1:
            print('[debug] signals=0', file=sys.stderr)
            return []

        log_ret = np.log(closes).diff().dropna()
        if len(log_ret) < MIN_FIT_OBS:
            print('[debug] signals=0', file=sys.stderr)
            return []

        last_date = log_ret.index[-1]
        cache = self.__dict__.setdefault('_ms_cache_tv2', {})
        last_fit_week = cache.get('week')
        current_week = (
            last_date.isocalendar()[0], last_date.isocalendar()[1]
        ) if hasattr(last_date, 'isocalendar') else None
        stale = last_fit_week is None or current_week is None or current_week != last_fit_week
        if stale:
            cache['week']   = current_week
            fit_window = log_ret if len(log_ret) <= MAX_FIT_OBS else log_ret.iloc[-MAX_FIT_OBS:]
            cache['result'] = self._fit_regimes(fit_window)
        fit_result = cache.get('result')
        if fit_result is None:
            print('[debug] signals=0', file=sys.stderr)
            return []

        p_crash, mu_shared, sigma2_blend = fit_result
        scale         = self.position_scale(regime_state)
        current_price = float(closes.iloc[-1])

        if p_crash > CRASH_PROB_THRESHOLD:
            signal = Signal(
                ticker=TICKER, direction='FLAT',
                entry_price=current_price, stop_loss=current_price,
                target_1=current_price, target_2=current_price, target_3=current_price,
                position_size_pct=0.0,
                confidence='HIGH' if p_crash > 0.90 else 'MED',
                signal_params={'p_crash': round(float(p_crash), 4), 'regime': regime_state},
            )
        else:
            kelly      = safe_div(mu_shared, sigma2_blend, fill=0.0)
            half_kelly = max(0.0, 0.5 * kelly)
            pos_size   = round(min(half_kelly, KELLY_CAP) * scale, 4)
            stops = self.compute_stops_and_targets(
                closes, direction='LONG', current_price=current_price, regime_state=regime_state,
            )
            signal = Signal(
                ticker=TICKER, direction='LONG',
                entry_price=current_price,
                stop_loss=stops['stop'], target_1=stops['t1'], target_2=stops['t2'], target_3=stops['t3'],
                position_size_pct=pos_size,
                confidence='HIGH' if p_crash < 0.20 else 'MED',
                signal_params={
                    'p_crash': round(float(p_crash), 4), 'half_kelly': round(float(half_kelly), 4),
                    'regime': regime_state,
                },
            )

        print(f'[debug] signals=1 p_crash={p_crash:.3f} direction={signal.direction}', file=sys.stderr)
        return [signal]

    # ------------------------------------------------------------------
    @staticmethod
    def _fit_regimes(log_ret: pd.Series):
        """Fit a 2-state Markov-switching-variance model (constant, shared
        mean across both states) on the given window; return
        (p_crash_last, mu_shared, sigma2_blend) where sigma2_blend is the
        posterior-probability-weighted blend of both states' variance at
        the last observation, or None on any failure (too few obs,
        non-convergence, numeric error). The "crash" state is whichever
        of the two fitted states carries the higher variance."""
        if len(log_ret) < 100:
            return None
        try:
            from statsmodels.tsa.regime_switching.markov_regression import MarkovRegression
            # Named-param Series output requires a Series input with a plain
            # positional index (no reset_index -> no frequency-inference
            # warning).
            clean = pd.Series(log_ret.to_numpy(dtype=float))
            mod = MarkovRegression(
                clean, k_regimes=2, trend='c', switching_trend=False, switching_variance=True,
            )
            res = mod.fit(maxiter=100)
            sigma2    = [float(res.params['sigma2[0]']), float(res.params['sigma2[1]'])]
            mu_shared = float(res.params['const'])
            crash_state = int(np.argmax(sigma2))
            calm_state  = 1 - crash_state
            probs = np.asarray(res.filtered_marginal_probabilities)
            p_crash = float(probs[-1, crash_state])
            if not np.isfinite(p_crash):
                return None
            sigma2_blend = (
                (1.0 - p_crash) * clip_pos(sigma2[calm_state])
                + p_crash * clip_pos(sigma2[crash_state])
            )
            return p_crash, mu_shared, clip_pos(sigma2_blend)
        except Exception:
            return None
