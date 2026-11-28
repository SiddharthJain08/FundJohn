"""
Markov-Switching QQQ Crash Timing

Source: arXiv 2611.26716v1 "Are Calibrated Decision Models Calibrated on
Markets? Geolocated News, Markov Switching and a System One Model for
Nasdaq-100 Allocation" (Zajac & Dyrek, 2026). Ports ONLY the paper's
Markov-switching regime-timing component (the LLM 'Jev' news signal is not
reproducible here and is excluded, per the extracted strategy spec).

Thesis: fit a 2-state Markov-switching model (constant mean, switching
variance) on trailing QQQ daily log returns. Each week, read the posterior
("filtered") probability that the most recent bar belongs to the
higher-variance ("crash") state. Above a threshold, cut the QQQ allocation
to FLAT; otherwise go LONG, sized by a half-Kelly fraction derived from the
calm state's own mean/variance.

Deliberate interpretation choices where the paper/spec under-specifies:
  - Estimation window: a ROLLING window of the trailing FIT_WINDOW bars,
    not an expanding window from 1990. Bounds EM compute cost per refit and
    avoids baking in decades-old, structurally different Nasdaq-100
    composition into today's variance estimate.
  - Crash-probability operating threshold: 0.50 (posterior majority) — the
    paper reports classifier AUC but never states the allocation cutoff.
  - Kelly formula: half of the continuous-time Kelly fraction mu/sigma^2
    for the calm regime, clamped to KELLY_CAP pre regime-scale — the paper
    says "half-Kelly sizing" but gives no formula.

State: candidate. Not reviewed for live trading.
"""
from __future__ import annotations

import sys
from typing import List

import numpy as np
import pandas as pd

from strategies.base import BaseStrategy, Signal
from strategies.safe_ops import safe_div, clip_pos

__all__ = ['MarkovSwitchingQqqCrashTiming']

INSTRUMENT_CLASS = 'etp'

TICKER = 'QQQ'

# Rolling (not expanding) estimation window for the 2-state fit.
FIT_WINDOW = 756            # ~3 trading years
# Spec's own min_lookback_required — also gates the first signal.
MIN_FIT_OBS = 1260          # ~5 trading years
# Weekly refit cadence, matching the paper's "each week compute posterior
# probability". Cached between refits so intermediate days are cheap.
REFIT_EVERY_DAYS = 5
# Posterior crash-state probability above which allocation is cut to FLAT.
CRASH_PROB_THRESHOLD = 0.50
# Half-Kelly cap on the base (pre regime-scale) position fraction.
KELLY_CAP = 0.20


class MarkovSwitchingQqqCrashTiming(BaseStrategy):
    """2-state Markov-switching crash-probability timer on QQQ allocation."""

    id                = 'S_markov_switching_qqq_crash_timing'
    name              = 'MarkovSwitchingQqqCrashTiming'
    description       = (
        'Weekly 2-state Markov-switching fit on QQQ log returns; FLAT when '
        'posterior P(crash regime) > 0.5, else LONG at a half-Kelly size '
        'from the calm regime\'s own mean/variance.'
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
        cache = self.__dict__.setdefault('_ms_cache', {})
        last_fit_date = cache.get('date')
        stale = (
            last_fit_date is None
            or not hasattr(last_date - last_fit_date, 'days')
            or (last_date - last_fit_date).days >= REFIT_EVERY_DAYS
        )
        if stale:
            cache['date']   = last_date
            cache['result'] = self._fit_regimes(log_ret.iloc[-FIT_WINDOW:])
        fit_result = cache.get('result')
        if fit_result is None:
            print('[debug] signals=0', file=sys.stderr)
            return []

        p_crash, calm_mu, calm_sigma2 = fit_result
        scale         = self.position_scale(regime_state)
        current_price = float(closes.iloc[-1])

        if p_crash > CRASH_PROB_THRESHOLD:
            signal = Signal(
                ticker=TICKER, direction='FLAT',
                entry_price=current_price, stop_loss=current_price,
                target_1=current_price, target_2=current_price, target_3=current_price,
                position_size_pct=0.0,
                confidence='HIGH' if p_crash > 0.80 else 'MED',
                signal_params={'p_crash': round(float(p_crash), 4), 'regime': regime_state},
            )
        else:
            kelly      = safe_div(calm_mu, calm_sigma2, fill=0.0)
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
        """Fit a 2-state Markov-switching (constant mean, switching variance)
        model on the given window; return (p_crash_last, calm_mu, calm_sigma2)
        or None on any failure (too few obs, non-convergence, numeric error).
        The "crash" state is whichever of the two fitted states carries the
        higher variance."""
        if len(log_ret) < 100:
            return None
        try:
            from statsmodels.tsa.regime_switching.markov_regression import MarkovRegression
            # Named-param Series output requires a Series input with a plain
            # positional index (no reset_index -> no frequency-inference
            # warning, and res.params stays keyed by 'sigma2[0]'/'const[0]').
            clean = pd.Series(log_ret.to_numpy(dtype=float))
            mod = MarkovRegression(clean, k_regimes=2, trend='c', switching_variance=True)
            res = mod.fit(maxiter=100)
            sigma2 = [float(res.params['sigma2[0]']), float(res.params['sigma2[1]'])]
            mu     = [float(res.params['const[0]']), float(res.params['const[1]'])]
            crash_state = int(np.argmax(sigma2))
            calm_state  = 1 - crash_state
            probs = res.filtered_marginal_probabilities
            p_crash = float(np.asarray(probs)[-1, crash_state])
            if not np.isfinite(p_crash):
                return None
            return p_crash, mu[calm_state], clip_pos(sigma2[calm_state])
        except Exception:
            return None
