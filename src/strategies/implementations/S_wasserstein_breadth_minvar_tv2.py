"""
Wasserstein Penalisation as an Endogenous Breadth Constraint in Penalised
Mean-Variance Portfolio Selection
Paper: Chen, Jiahao (2026) -- http://arxiv.org/abs/2611.30046v1

On the long-only simplex, a Wasserstein-robustified minimum-variance
portfolio is mathematically equivalent to a plain minimum-variance
portfolio with an explicit floor on effective breadth
N_eff(w) = 1 / sum(w_i^2). Most of the robust portfolio's benefit can be
recovered by solving plain min-variance, then re-solving it under an
explicit N_eff(w) >= N* constraint instead of the Wasserstein penalty term.

Variant 2 of 2 -- deliberately diverges from variant 1
(S_wasserstein_breadth_minvar_tv1.py, flat 25%-of-universe breadth target +
ridge-shrinkage-bisection mechanism + all-four-regime eligibility + daily
cadence) on every axis the abstract leaves open:

  - Breadth target N*: instead of a flat fraction of the universe size,
    N* is read as "the breadth the covariance structure itself can
    support" -- the participation ratio (effective rank) of the sample
    correlation matrix's eigenvalue spectrum, PR = (sum(lambda))^2 /
    sum(lambda_i^2), scaled by a multiplier. This ties the floor to the
    realised correlation structure each rebalance (tight/correlated
    markets -> low PR -> a lower, easier-to-hit floor; diffuse/decorrelated
    markets -> high PR -> a higher floor), rather than a static headcount
    rule.
  - Mechanism: the explicit N_eff floor is enforced by power-tempering the
    plain min-variance weights directly -- w(p) ~ w0^p, renormalised --
    instead of shrinking the covariance matrix toward isotropy. p=1
    recovers the exact min-variance solution; p -> 0 flattens toward
    equal weight; N_eff(w(p)) is monotone decreasing in p, so bisecting p
    hits the breadth floor. This is a different "re-solve under a breadth
    constraint" mechanism (tempering the solution) vs. variant 1's
    shrinking the inputs to the solver.
  - Regime scope: NARROWED to TRANSITIONING / HIGH_VOL / CRISIS only. The
    paper's whole premise is that sample covariance is a poor estimate of
    true risk when correlations are unstable -- that premium is a
    stress-period phenomenon. In LOW_VOL, sample Sigma is close enough to
    well-estimated that a breadth floor just adds unpriced diversification
    drag, so variant 1's "eligible everywhere" choice is rejected here.
  - Rebalance cadence: MONTHLY (first trading day of each calendar month),
    not daily. "Hold weights w*, rebalance periodically" [spec] reads
    literally here as a periodic review, not a daily re-solve -- this also
    cuts the turnover a 120+/200-name min-variance book would otherwise
    churn on noise in the covariance estimate day to day.
  - Universe cap: 200 names (vs. 120), since T_eff/N ~= 755/200 ~= 3.8x
    still clears the 3x safety floor and a wider candidate set is more
    consistent with reading a correlation-structure-derived breadth target
    (which can run higher than a flat 25%) as intended to bind sometimes.
"""
from __future__ import annotations

import sys
import numpy as np
import pandas as pd
from typing import List

from strategies.base import BaseStrategy, Signal
from strategies.safe_ops import safe_div

__all__ = ['WassersteinBreadthMinVarTv2']

INSTRUMENT_CLASS = 'equity'
STRATEGY_ID = 'S_wasserstein_breadth_minvar_tv2'
LOOKBACK = 756            # spec's min_lookback_required (~3 trading years) -- unambiguous, unchanged
MAX_ASSETS = 200          # T_eff/N ~= 755/200 ~= 3.8x, clears the 3x safety floor
MIN_UNIVERSE = 100         # spec's minimum_universe_size -- unambiguous, unchanged
PR_MULTIPLIER = 1.25      # variant-2 breadth target: N* = 1.25x the correlation matrix's effective rank
MIN_TARGET_N = 15
TOL_N_EFF = 0.5
MAX_BISECT_ITER = 25
MIN_WEIGHT = 5e-4         # ignore dust allocations
P_LO, P_HI = 0.02, 1.0    # tempering-exponent bisection range (p -> 0 is near-equal-weight)


def _minvar_weights(sigma: np.ndarray) -> np.ndarray:
    """Analytical long-only global minimum-variance weights (clip + renorm)."""
    n = sigma.shape[0]
    try:
        inv_s = np.linalg.pinv(sigma)
        ones = np.ones(n)
        raw = inv_s @ ones
        denom = float(ones @ inv_s @ ones)
        w = safe_div(raw, denom, fill=1.0 / n) if abs(denom) > 1e-9 else np.ones(n) / n
    except Exception:
        w = np.ones(n) / n
    w = np.maximum(w, 0.0)
    total = w.sum()
    return w / total if total > 1e-9 else np.ones(n) / n


def _n_eff(w: np.ndarray) -> float:
    ssq = float(np.sum(w * w))
    return safe_div(1.0, ssq, fill=0.0) if ssq > 1e-9 else 0.0


def _participation_ratio(corr: np.ndarray) -> float:
    """Effective rank of the correlation matrix's eigenvalue spectrum:
    PR = (sum(lambda))^2 / sum(lambda_i^2). Equals N for an identity
    correlation matrix (all idiosyncratic) and 1 for a rank-1 matrix (all
    names perfectly co-moving)."""
    eigvals = np.linalg.eigvalsh(corr)
    eigvals = np.clip(eigvals, 0.0, None)
    s1 = float(np.sum(eigvals))
    s2 = float(np.sum(eigvals * eigvals))
    return safe_div(s1 * s1, s2, fill=1.0) if s2 > 1e-12 else 1.0


def _temper_weights(w0: np.ndarray, p: float) -> np.ndarray:
    """Power-temper the min-variance solution toward equal weight.
    p=1 -> w0 unchanged; p -> 0 -> uniform. Only touches strictly positive
    weights (zeros stay zero -- no new names enter the book)."""
    pos = w0 > 1e-12
    wt = np.zeros_like(w0)
    wt[pos] = np.power(w0[pos], p)
    total = wt.sum()
    return wt / total if total > 1e-9 else np.ones_like(w0) / len(w0)


def _calibrate_breadth(w0: np.ndarray, n_target: float):
    """Bisect the tempering exponent p so N_eff(w(p)) hits n_target.

    N_eff(w(p)) is monotone DEcreasing in p (p=1 -> plain min-var, lowest
    N_eff; p -> 0 -> near-equal-weight, highest N_eff). Returns
    (weights, p, n_eff).
    """
    n_eff_hi_p = _n_eff(w0)
    if n_eff_hi_p >= n_target:
        return w0, 1.0, n_eff_hi_p
    lo, hi = P_LO, P_HI  # lo = most tempered (highest N_eff), hi = untempered
    w_lo = _temper_weights(w0, lo)
    n_eff_lo = _n_eff(w_lo)
    if n_eff_lo < n_target:
        # Even full tempering toward equal weight can't reach the target
        # (can happen if n_target > N) -- return the most tempered solution.
        return w_lo, lo, n_eff_lo
    best_w, best_p, best_n_eff = w_lo, lo, n_eff_lo
    for _ in range(MAX_BISECT_ITER):
        mid = 0.5 * (lo + hi)
        w_mid = _temper_weights(w0, mid)
        n_eff_mid = _n_eff(w_mid)
        if abs(n_eff_mid - n_target) <= TOL_N_EFF:
            return w_mid, mid, n_eff_mid
        if n_eff_mid > n_target:
            # Still enough breadth at this p -- can move p up (less tempering).
            lo, best_w, best_p, best_n_eff = mid, w_mid, mid, n_eff_mid
        else:
            hi = mid
    return best_w, best_p, best_n_eff


class WassersteinBreadthMinVarTv2(BaseStrategy):
    """Long-only min-variance equity book with an explicit effective-breadth
    floor set from the realised correlation structure (participation ratio)
    and enforced by power-tempering the min-variance solution, monthly
    rebalance, stress-regime-only eligibility."""

    id                = STRATEGY_ID
    name              = 'WassersteinBreadthMinVarTv2'
    description       = ('Long-only minimum-variance portfolio re-solved under an explicit '
                         'effective-breadth floor (N_eff >= 1.25x the correlation matrix\'s '
                         'participation ratio), enforced by power-tempering the min-variance '
                         'solution; monthly rebalance; TRANSITIONING/HIGH_VOL/CRISIS only.')
    tier              = 2
    signal_frequency  = 'daily'
    min_lookback      = LOOKBACK
    active_in_regimes = ['TRANSITIONING', 'HIGH_VOL', 'CRISIS']
    MAX_SIGNALS       = MAX_ASSETS

    def default_parameters(self) -> dict:
        return {'lookback': LOOKBACK, 'max_assets': MAX_ASSETS, 'pr_multiplier': PR_MULTIPLIER}

    def generate_signals(
        self,
        prices: pd.DataFrame,
        regime: dict,
        universe: List[str],
        aux_data: dict = None,
    ) -> List[Signal]:
        if prices is None or prices.empty:
            return []
        regime_state = regime.get('state', 'LOW_VOL')
        if not self.should_run(regime_state):
            return []

        # Monthly rebalance only: first trading day of each calendar month.
        if len(prices.index) < 2:
            return []
        if prices.index[-1].month == prices.index[-2].month and not self.cadence_reset(regime):
            print('[debug] signals=0 (not a monthly rebalance day)', file=sys.stderr)
            return []

        scale = self.position_scale(regime_state)
        lookback = int(self.parameters.get('lookback', LOOKBACK))
        max_assets = int(self.parameters.get('max_assets', MAX_ASSETS))
        pr_multiplier = float(self.parameters.get('pr_multiplier', PR_MULTIPLIER))

        cols = [t for t in universe if t in prices.columns]
        if len(cols) < MIN_UNIVERSE:
            print(f'[debug] signals=0 (universe {len(cols)} < min {MIN_UNIVERSE})', file=sys.stderr)
            return []

        sub = prices[cols].dropna(axis=1, thresh=lookback)
        if sub.shape[0] < lookback or sub.shape[1] < MIN_UNIVERSE:
            print(f'[debug] signals=0 (shape {sub.shape} < lookback={lookback})', file=sys.stderr)
            return []
        sub = sub.iloc[-lookback:]

        if sub.shape[1] > max_assets:
            sub = sub[sub.isna().sum().nsmallest(max_assets).index]
        sub = sub.dropna()

        tickers = list(sub.columns)
        n = len(tickers)
        t_eff = sub.shape[0] - 1
        if t_eff < 3 * n or n < MIN_UNIVERSE:
            print(f'[debug] signals=0 (underdetermined T={t_eff} N={n})', file=sys.stderr)
            return []

        returns = sub.pct_change().dropna().values
        sigma = np.cov(returns.T)
        std = np.sqrt(np.clip(np.diag(sigma), 1e-12, None))
        corr = sigma / np.outer(std, std)
        np.fill_diagonal(corr, 1.0)

        pr = _participation_ratio(corr)
        n_target = max(MIN_TARGET_N, min(n, round(pr_multiplier * pr)))

        w0 = _minvar_weights(sigma)
        w, p, n_eff = _calibrate_breadth(w0, n_target)
        if w.sum() < 1e-9:
            print('[debug] signals=0 (zero minvar weights)', file=sys.stderr)
            return []

        last = sub.iloc[-1]
        avg_w = safe_div(1.0, float(n_target), fill=0.0)
        signals: List[Signal] = []
        for i in np.argsort(w)[::-1]:
            if len(signals) >= self.MAX_SIGNALS:
                break
            wi = float(w[i])
            if wi < MIN_WEIGHT:
                continue
            ticker = tickers[i]
            price = float(last[ticker])
            if price <= 0:
                continue
            st = self.compute_stops_and_targets(sub[ticker], 'LONG', price, regime_state=regime_state)
            pos = round(wi * scale, 4)
            conf = 'HIGH' if wi > 2.0 * avg_w else ('MED' if wi > 0.5 * avg_w else 'LOW')
            signals.append(Signal(
                ticker=ticker, direction='LONG',
                entry_price=price,
                stop_loss=float(st['stop']),
                target_1=float(st['t1']),
                target_2=float(st['t2']),
                target_3=float(st['t3']),
                position_size_pct=pos,
                confidence=conf,
                signal_params={
                    'tempering_p': round(p, 4),
                    'n_target':    int(n_target),
                    'n_eff':       round(n_eff, 2),
                    'pr':          round(pr, 2),
                    'weight':      round(wi, 6),
                },
            ))

        print(f'[debug] signals={len(signals)} p={p:.3f} n_eff={n_eff:.1f} n_target={n_target} pr={pr:.1f} N={n}',
              file=sys.stderr)
        return signals
