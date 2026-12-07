"""Regime-blended sizer.

Pipeline orchestrator's `trade` step calls this via regime_blended_sizer_live
for production submission. Single path: sharpe_cadence — the per-(strategy,
regime) daily_weight × direction aggregator with broker-position netting.

Legacy mode dispatch (consolidate / independent paths) and the
OPENCLAW_SHARPE_CADENCE_SIZER feature flag were removed 2026-05-21 once
sharpe_cadence had been LIVE since 2026-05-12 and validated through
multiple production cycles. The historical paths and the ticker_consolidator
module they used live in git history only.
"""
from __future__ import annotations
import functools
import json
import logging
import math
import os
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

import psycopg2

from execution.signal_cadence_gate import filter_by_cadence, advance_last_fire
from execution.alpaca_executor import _spot_price
import execution.qp_shadow_sizer as _qps  # B6: no cvxpy import at import time
from execution.pooled_sizing import pooled_sizing_enabled
from execution.tradable_universe import load_tradable_symbols

logger = logging.getLogger(__name__)

# SP-6 per-ticker conviction cap fraction (operator formula 2026-06-04;
# +1 floor 2026-08-12):
# cap_usd(ticker) = PER_TICKER_CAP_SHARPE_FRAC × (|gate_net_sharpe|+1) × λ × NAV.
# Applied in EOD mode (OPENCLAW_EOD_RECONCILE=1) and intraday-redeploy mode
# (OPENCLAW_INTRADAY_REDEPLOY=1) inside _sharpe_cadence_path — see the cap
# block there for full rationale.
# 0.05 → 0.10 operator directive 2026-08-11 (breadth-experiment epoch: floors
# at 0 let every signal submit; conviction expresses through SIZE, so
# high-S_adj names get double the headroom the 0.05 era allowed).
# |S| → (|S|+1) operator directive 2026-08-12: at TRANSITIONING breadth
# (28 names, median S_adj 0.27) the pure-|S| cap bound gross to ~40% of
# λ·NAV; the +1 floor (≥0.1·λ·NAV headroom per name) lets normalization
# reach λ·NAV on thin-breadth days while still bounding true outliers.
# (|S|+1), NOT |S+1|: gate_net_sharpe is SIGNED — net-short tickers carry
# negative S, and |S+1| would collapse the cap exactly on high-conviction
# shorts.
PER_TICKER_CAP_SHARPE_FRAC = 0.10

# Hard dust floor (2026-06-08). Replaces the removed per-regime min-notional
# PARAMETER. Fixed at Alpaca's ~$1 fractional-order minimum — NOT a tunable and
# NOT regime-varying, so it never concentrates the book or caps diversification;
# it only stops the sizer emitting an order the broker would reject.
DUST_FLOOR_USD = 1.0

# W3 F2a — signal-set-health gate constants (intraday-redeploy only).
# If the active signal set is both below SIGNAL_SET_MIN_FLOOR AND below
# SIGNAL_SET_MIN_FRAC × recent median, the redeploy is assumed to be acting on
# thin/bad data and is aborted with zero orders (no orphan-closes).
SIGNAL_SET_MIN_FLOOR = 10
SIGNAL_SET_MIN_FRAC = 0.30

# OPENCLAW_FLATTEN_ON_ZERO_CONVICTION (default-OFF operator kill-switch).
# When '1', a HEALTHY carried set (len(active) >= SIGNAL_SET_MIN_FLOOR) that is
# FULLY rejected by the acting-strategy conviction gate triggers a FLATTEN of the whole
# broker book (orphan_close every held position) instead of silently HOLDing —
# see the `if not ticker_w:` branch in _sharpe_cadence_path and
# _maybe_flatten_zero_conviction. Fires on BOTH daily signal-target lanes (the
# legacy T+1 EOD-register flow AND the same-day flow — 2026-08-07 fix: the
# 2026-07-29 same-day pivot had silently disarmed this switch, because the lane
# test only admitted the EOD flow; 08-06 kept=0 held a $48k book as a result).
# NEVER fires when OPENCLAW_INTRADAY_REDEPLOY=1: the intraday regime-transition
# redeploy inherits the parent env, so the INTRADAY exclusion is load-bearing
# (an intraday flatten would liquidate the book on a momentary regime blip).
# Absent/anything-but-'1' => inert (historical HOLD).



def _eod_signal_register_lane() -> bool:
    """True only in the SP-6 EOD signal-register lane (signals computed at
    16:15[T] targeting T+1, gated premarket, executed into close[T+1]).

    2026-07-29: this used to be spelled `OPENCLAW_EOD_RECONCILE == '1'`, which
    conflated "the premarket reconcile job is enabled" with "the EOD timing
    model drives signals". The same-day lane (OPENCLAW_SAMEDAY_EXEC) keeps the
    premarket reconcile enabled for its protective closes while producing
    signals through the 15:00 handoff — under the old spelling the sizer would
    have ignored that handoff and self-loaded an APPROVED carried set the
    same-day lane never writes, sizing an empty book against live positions.
    In EOD mode both flags are 1, so behavior there is unchanged."""
    from execution.signal_target_mode import eod_register_on   # §8 alias resolver
    return eod_register_on()
def _dust_tickers(target_usd: dict, dust_floor_usd: float = DUST_FLOOR_USD) -> list:
    """Tickers whose absolute target notional is below the hard dust floor.
    Pure (does not mutate its input). The caller drops these WITHOUT
    renormalizing the survivors, so removing dust never shifts capital into
    larger names — diversification is preserved."""
    return [t for t, v in target_usd.items() if abs(v) < dust_floor_usd]

# SP-5.3 — force-close held option structures at/below this calendar DTE
# (operator-locked 2026-06-04: 7 calendar days, single rule for all structures).
# Override via OPENCLAW_OPTION_EXPIRY_CLOSE_DTE (parse-guarded).
OPTION_EXPIRY_CLOSE_DTE = 7


def _ortho_enabled(gate: str) -> bool:
    return os.environ.get(gate) == '1'


def _bench_sleeve_bracket_on() -> bool:
    """2026-09-10: a benchmark-sleeve ticker takes the SLEEVE's own bracket
    (S_beta_spy: stop -40 % / target +400 %, deliberately unreachable) instead
    of whichever alpha strategy's 2xATR bracket wins the weight pick. Default
    ON; OPENCLAW_BENCH_SLEEVE_BRACKET=0 restores the legacy pick (the 09-10
    pre-market ejection of the whole sleeve on a ~1 % SPY stop)."""
    return os.environ.get('OPENCLAW_BENCH_SLEEVE_BRACKET', '1') != '0'


# 2026-08-29 (spec D3): the √(ln n / ln anchor) trade-count factor is OFF by
# default; set '1' to restore it (the anchor knob strategy_trade_factor_anchor
# only matters on that path).
TRADE_WEIGHT_FACTOR_ENV = 'OPENCLAW_TRADE_WEIGHT_FACTOR'


def trade_weight_factor_enabled() -> bool:
    return os.environ.get(TRADE_WEIGHT_FACTOR_ENV) == '1'


def _size_positions_impl(
    signals: list[dict],
    account_state: dict,
    regime: dict,
    run_date: date,
    strategy_state: dict,
    regime_params: dict,
    confirmer=None,
    crypto_regime_state: str | None = None,
    crypto_params: dict | None = None,
) -> list[dict]:
    """Returns list of sized orders for the cycle.

    crypto_regime_state / crypto_params (crypto engine Phase 3): the crypto
    regime-of-record and its regime_sizer_params row. None ⇒ the crypto block
    is skipped and sizing is exactly as before Phase 3.

    Pipeline:
      1. Cadence gate (filter_by_cadence) — drops signals from strategies
         whose next_fire_date is still in the future. Bypassed for one
         cycle when regime_liquidator sets regime:transition:fresh in Redis.
         **Bypassed entirely in EOD mode** (OPENCLAW_EOD_RECONCILE=1): the
         APPROVED carried set was already gated at 4PM[T] + the 9:15
         pre-market gate, so re-applying cadence would wrongly skip them.
      2. Sharpe-cadence path — pulls active-window signals from the DB,
         aggregates ticker_w across contributing strategies, normalizes
         to λ × NAV, delta-rebalances against current broker positions,
         and routes flip cases through paired close/open emissions.

    Caller (regime_blended_sizer_live) handles persistence to
    execution_signals and the sized handoff downstream.
    """
    regime_state = regime['state']

    if _eod_signal_register_lane():
        # SP-6 Phase A — EOD signal-register lane. The APPROVED carried set was
        # already gated at the 4PM[T] EOD compute and the 9:15 pre-market
        # carry-forward gate; re-applying cadence here would wrongly skip
        # signals that are pre-approved for T+1 execution. Signal loading
        # also switches to _load_approved_carried_signals (see
        # _sharpe_cadence_path). Note: _check_force_fire_flag() is NOT
        # called in EOD mode — the Redis regime:transition:fresh key must
        # not be consumed mid-reconcile.
        passed = list(signals)
        logger.info('regime_blended_sizer: EOD mode — cadence gate bypassed, %d carried signals', len(passed))
    else:
        # Crypto engine Phase 3 (fix round 3): no equity signals + a crypto
        # regime ⇒ crypto block alone, BEFORE the force-fire check, so an
        # empty-handoff cycle never consumes regime:transition:fresh (the next
        # equity cycle's cadence bypass).
        if not signals and crypto_regime_state is not None:
            return _crypto_alone_orders(account_state, regime_params, confirmer,
                                        crypto_regime_state, crypto_params, regime_state=regime_state)
        # Legacy path — untouched. Cadence gate guards against stacking on
        # long-horizon strategies. Bypassed for one cycle on regime transition.
        force_all = _check_force_fire_flag()
        passed, skipped = filter_by_cadence(signals, strategy_state, run_date, force_all=force_all)
        if skipped:
            logger.info('regime_blended_sizer: cadence skipped %d signals', len(skipped))
        if force_all:
            logger.info('regime_blended_sizer: force_all=True — cadence bypassed (regime transition)')

        if not passed:
            if crypto_regime_state is not None:
                return _crypto_alone_orders(account_state, regime_params, confirmer,
                                            crypto_regime_state, crypto_params, regime_state=regime_state)
            return []

    # TradeJohn LLM confirmer retired 2026-07-20 — per-ticker news-veto is now
    # owned by the pre-market news gate (premarket_gate.py, OPENCLAW_EOD_PREMARKET_GATE),
    # which scores news/sentiment on the day's signals before the trade step. The
    # `confirmer` param is kept (tests inject stubs) but is None in production.
    if crypto_regime_state is None:
        return _sharpe_cadence_path(passed, account_state, regime_state,
                                    regime_params, confirmer)
    return _sharpe_cadence_path(passed, account_state, regime_state,
                                regime_params, confirmer,
                                crypto_regime_state=crypto_regime_state,
                                crypto_params=crypto_params)


# Crypto engine Phase 3, Task 8 fix round 1: set (try/finally) by
# crypto_redeploy_sizer._default_pooled_runner for the 24/7 pooled crypto
# redeploy pass (since 2026-12-02 that pass runs the crypto block alone against
# the equity conviction snapshot, so no equity line can post). Honoured ONLY at the
# equity-side post sites (zero-conviction equity flatten alert, weights-gap +
# shed-benchmark ops alerts, corr_cumsharpe.live + bench lines) and the QP
# shadow; the crypto flatten alert and the crypto_sizing line + its
# pipeline_config write still post. Never set by the daily/intraday lanes.
_REDEPLOY_QUIET = False


@functools.wraps(_size_positions_impl)
def size_positions(*args, **kwargs):
    """B6: brackets the sizer so EVERY exit path (empty signals, acting gate,
    gross <= 0, thin-set abort, flatten) still emits one [qp_shadow] line when
    OPENCLAW_QP_SHADOW=1. Flag off: begin/end are no-ops."""
    _qps.begin_cycle()
    try:
        return _size_positions_impl(*args, **kwargs)
    finally:
        try:
            _qps.end_cycle()
        except Exception:  # noqa: BLE001 — shadow must never alter sizing
            pass


def _check_force_fire_flag() -> bool:
    """Consume the regime:transition:fresh Redis key. Returns True once
    per regime transition; subsequent calls return False until the next
    liquidation re-sets it."""
    try:
        import redis as _redis
        r = _redis.from_url(os.environ.get('REDIS_URL', 'redis://localhost:6379/0'),
                            socket_connect_timeout=3, decode_responses=True)
        if r.get('regime:transition:fresh'):
            r.delete('regime:transition:fresh')
            return True
    except Exception:
        pass
    return False


def _dir_to_int(d) -> int:
    """Normalize a signal direction to +1 (long-side) or -1 (short-side).
    Handles all six raw values + integer / float / 'long' / 'short' forms.
    Returns 0 if unparseable — such signals are excluded from sizing.
    """
    if d is None:
        return 0
    if isinstance(d, (int, float)):
        return 1 if d > 0 else (-1 if d < 0 else 0)
    u = str(d).strip().upper()
    if u in ('LONG', 'BUY', 'BUY_VOL', '1', '+1'):
        return 1
    if u in ('SHORT', 'SELL', 'SELL_VOL', '-1'):
        return -1
    return 0


def _derive_action(kind: str, out_current: float, out_target: float, dir_sign: int) -> str:
    """Human-readable trade action, derived from the order's emission kind and
    the current/target position USD. The wire field `direction` (long/short)
    stays the order SIDE (buy/sell) the executor reads; `action` is for humans
    (so a long-*reduction* reads `reduce_long`, not `short`)."""
    cur = out_current or 0.0
    tgt = out_target or 0.0
    if kind in ('orphan_close', 'flip_close'):
        return 'close_long' if cur > 0 else 'close_short'
    if kind == 'flip_open':
        return 'flip_to_long' if tgt > 0 else 'flip_to_short'
    # delta
    if cur == 0.0:
        return 'open_long' if tgt > 0 else 'open_short'
    if (cur > 0) == (tgt > 0):                      # same side
        side = 'long' if cur > 0 else 'short'
        return f'add_{side}' if abs(tgt) > abs(cur) else f'reduce_{side}'
    return 'flip_to_long' if tgt > 0 else 'flip_to_short'   # opposite-sign delta (defensive)


def _load_lambda(default: float = 2.0) -> float:
    """Read position_sizing_lambda from pipeline_config; fall back to default
    on any error. Bounded clamp guards against operator-pasted garbage.

    Cap = 2.0 (Reg T overnight max). 2026-05-19: tightened from 3.50 to
    2.00 to match Reg T overnight rule (50% initial margin → 2× equity
    gross). Pre-existing values above 2.0 silently clamp on next cycle —
    intentional, since trading over 2× overnight would violate Reg T.

    2026-08-12 operator ruling: ONE lambda everywhere. The dashboard-
    configured position_sizing_lambda governs every lane — the separate
    position_sizing_lambda_intraday key is RETIRED (its stale 1× value
    sized the whole 08-12 intraday redeploy at half the intended gross).
    A row for the old key may linger in pipeline_config; nothing reads it."""
    key = 'position_sizing_lambda'
    try:
        import psycopg2
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c:
            with c.cursor() as cur:
                cur.execute("SELECT value FROM pipeline_config WHERE key = %s", (key,))
                row = cur.fetchone()
                v = float(row[0]) if row else default
                return max(0.10, min(2.00, v))
    except Exception:
        return default


MIN_ACTING_STRATEGIES_LO = 1
MIN_ACTING_STRATEGIES_HI = 10


def _resolve_min_acting_strategies(params: dict | None, default: int = 1) -> int:
    """Per-regime conviction gate — the MINIMUM NUMBER OF DISTINCT STRATEGIES
    acting on a ticker in its net direction (operator directive 2026-08-22;
    replaces the corr-adjusted cumulative-Sharpe floor, whose
    regime_sizer_params.min_corr_cum_sharpe column is now unread). Reads
    regime_sizer_params.min_acting_strategies, bound [1, 10] (migration 147),
    falling back to pipeline_config['min_acting_strategies'], then `default`.
    Set per regime from the dashboard Conviction Gates card; read fresh each
    sizer cycle. 1 = every ticker with a contributor passes (the gate is
    skipped entirely); 10 = only tickers ten strategies agree on.
    """
    def _clamp(v) -> int:
        return max(MIN_ACTING_STRATEGIES_LO, min(MIN_ACTING_STRATEGIES_HI, int(float(v))))
    if isinstance(params, dict):
        v = params.get('min_acting_strategies')
        if v is not None:
            try:
                return _clamp(v)
            except (TypeError, ValueError):
                pass
    try:
        import psycopg2
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c:
            with c.cursor() as cur:
                cur.execute("SELECT value FROM pipeline_config WHERE key = 'min_acting_strategies'")
                row = cur.fetchone()
                if row is not None:
                    return _clamp(row[0])
    except Exception:
        pass
    return default


def _net_signs(gate_net_sharpe: dict, fallback_w: dict) -> dict[str, int]:
    """Per-ticker net direction (+1/−1/0) the position will be taken in: the
    sign of S_adj, falling back to the naive Σ eff_weight×direction when S_adj
    is exactly zero or absent (a ticker in neither map is 0 → gated)."""
    out: dict[str, int] = {}
    for tkr in set(gate_net_sharpe) | set(fallback_w):
        v = gate_net_sharpe.get(tkr) or 0.0
        if v == 0.0:
            v = fallback_w.get(tkr) or 0.0
        out[tkr] = 1 if v > 0 else (-1 if v < 0 else 0)
    return out


def _acting_counts(ticker_meta: dict, net_sign: dict) -> dict[str, int]:
    """Number of DISTINCT strategies acting on each ticker in its net direction.

    Cadence-window aggregation can carry several rows of one strategy for the
    same ticker — they are ONE acting strategy. Opposing-side contributors do
    not count (they are still netted in S_adj, which sizes the position).
    Synthetic markers (`__close_orphan__` …) never count. A ticker with no net
    direction counts 0."""
    out: dict[str, int] = {}
    for tkr, meta in ticker_meta.items():
        sgn = net_sign.get(tkr, 0)
        if sgn == 0:
            out[tkr] = 0
            continue
        out[tkr] = len({sid for sid, d in zip(meta.get('strategies', []), meta.get('directions', []))
                        if d == sgn and sid and not str(sid).startswith('__')})
    return out


def _load_trade_factor_anchor(default: int = None) -> int:
    """Anchor for the trade-count weight factor √(ln n / ln anchor). Reads
    pipeline_config['strategy_trade_factor_anchor'] (dashboard-tunable, the scale
    knob), falling back to orthogonalization.TRADE_FACTOR_ANCHOR_N (≈ median
    per-regime trade count). Fail-safe: any read error / missing / ≤1 → the module
    default, so the factor can never divide by ln(≤1). Read fresh each cycle."""
    from execution import orthogonalization as _og
    if default is None:
        default = _og.TRADE_FACTOR_ANCHOR_N
    try:
        import psycopg2
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c:
            with c.cursor() as cur:
                cur.execute("SELECT value FROM pipeline_config WHERE key = 'strategy_trade_factor_anchor'")
                row = cur.fetchone()
                if row is not None:
                    v = int(float(row[0]))
                    if v > 1:
                        return v
    except Exception:
        pass
    return default


def _tangency_sadj_enabled() -> bool:
    """Whether S_adj is computed via the tangency (optimal non-negative
    weights) combination Sharpe, vs the legacy fixed-proportional
    corr_adjusted_net_sharpe. DEFAULT-ON; OPENCLAW_TANGENCY_SADJ=0 is the
    killswitch back to legacy. Single source of truth for this branch —
    shared by _corr_adjusted_maps (which function it calls) and the call
    site (task P1b review fix, 2026-08-24: whether it's even worth resolving
    — and possibly logging — a tangency gamma nothing will consume)."""
    return os.environ.get('OPENCLAW_TANGENCY_SADJ', '1') != '0'


def _tangency_gamma_for_cycle(groups: dict | None) -> float:
    """Resolve the tangency shrinkage gamma once per sizer cycle (task P1b —
    wires orthogonalization.resolve_tangency_gamma into the live call site).

    `groups` is the `_ortho_groups` dict from strategy_similarity.load_groups()
    (or None on a load failure). Precedence, per resolve_tangency_gamma: env
    OPENCLAW_TANGENCY_SHRINK > groups['lw_gamma'] when OPENCLAW_TANGENCY_LW=='1'
    > TANGENCY_SHRINK_DEFAULT (0.10). With both env vars unset this always
    returns 0.10 — byte-identical to pre-wiring behavior.

    Soak signal: when the artifact carries a gamma but LW is not armed (and no
    env override is in play), resolve_tangency_gamma logs one
    `[tangency_lw] would_use_gamma=...` line to stderr — the operator's signal
    for what arming OPENCLAW_TANGENCY_LW would resolve to. Calling this once
    per sizer invocation (the sole call site below) is what keeps that log to
    once per cycle; the resolver itself is stateless.

    Never raises: a missing `lw_gamma` key, a non-dict `groups`, or any
    resolver failure all fall back to TANGENCY_SHRINK_DEFAULT with no log —
    a broken/absent artifact can never block or alter live sizing."""
    from execution import orthogonalization as _og
    try:
        artifact_gamma = (groups or {}).get('lw_gamma')
    except Exception:
        artifact_gamma = None
    try:
        return _og.resolve_tangency_gamma(artifact_gamma)
    except Exception:
        return _og.TANGENCY_SHRINK_DEFAULT


def _corr_adjusted_maps(ticker_meta, weight_by_strat, eff_weight_by_strat, sim, gamma=None, diag=None):
    """Build the correlation-adjusted gate + sizing maps from per-ticker contributors.
    Gate uses RAW daily_weight (size_scalar-exempt — matches the legacy 'gate stays raw'
    intent); sizing uses eff_weight (size_scalar folded in). Identical when all scalars=1.
    Returns (gate_net_sharpe, sizing_weight, nb_gate, nb_size).

    2026-07-27 (operator directive): S_adj = TANGENCY combination Sharpe
    (orthogonalization.tangency_net_sharpe — optimal non-negative weights,
    monotone in confirming contributors, opposing sides subtract) for BOTH gate
    and sizing. OPENCLAW_TANGENCY_SADJ=0 reverts to the legacy fixed-
    proportional corr_adjusted_net_sharpe.

    `gamma` (task P1b — see _tangency_gamma_for_cycle): the resolved tangency
    shrinkage intensity for this cycle, forwarded to tangency_net_sharpe only
    (the legacy corr_adjusted_net_sharpe branch has no shrinkage parameter and
    ignores it). Left at the default None, tangency_net_sharpe falls back to
    its own TANGENCY_SHRINK_DEFAULT — unchanged from before this parameter
    existed.

    `diag` (B1): optional dict forwarded to both tangency_net_sharpe calls
    (NNLS-vs-enumeration diagnostic); the legacy branch ignores it."""
    from execution import orthogonalization as _og
    contribs_by_ticker = {tkr: list(zip(m['strategies'], m['directions']))
                          for tkr, m in ticker_meta.items()}
    if _tangency_sadj_enabled():
        _fn = _og.tangency_net_sharpe
        logger.info('corr_cumsharpe: S_adj basis = tangency (optimal-weights) combination Sharpe')
        gate_net_sharpe, nb_gate = _fn(contribs_by_ticker, sim, weight_by_strat, gamma=gamma, diag=diag)
        sizing_weight, nb_size = _fn(contribs_by_ticker, sim, eff_weight_by_strat, gamma=gamma, diag=diag)
    else:
        _fn = _og.corr_adjusted_net_sharpe
        logger.info('corr_cumsharpe: S_adj basis = legacy fixed-proportional combination Sharpe')
        gate_net_sharpe, nb_gate = _fn(contribs_by_ticker, sim, weight_by_strat)
        sizing_weight, nb_size = _fn(contribs_by_ticker, sim, eff_weight_by_strat)
    return gate_net_sharpe, sizing_weight, nb_gate, nb_size


def _corr_cumsharpe_shadow_metrics(gate_adj, size_adj, legacy_gate, live_ticker_w,
                                   legacy_floor, lam, nav, nb_g, nb_s,
                                   lam_cap=None):
    """Pure shadow metrics for the corr-adjusted gate vs the live gate. Routes nothing.

    Reports |S_adj| distribution; live-vs-would-keep counts; a recommended floor that
    preserves ~the live surviving-ticker count; non-PSD backstop fires; per-ticker-cap
    binding frequency + post-cap gross fraction (cap = PER_TICKER_CAP_SHARPE_FRAC·(|S_adj|+1)·
    λ·NAV — this is what the operator needs to decide whether to retune the cap before the
    flip); direction flips vs the legacy sizing (matters with SIZE_SCALAR live + the wᵢ²
    numerator); and the top post-cap dollar reallocations. Δ$ and cap modeling are computed
    over the WOULD-SURVIVE set (|S_adj| >= rec_floor) and normalized to λ·NAV exactly as the
    live sizer does — so the numbers reflect what would actually route, not raw pre-gate gross."""
    mags = sorted(abs(v) for v in gate_adj.values())
    def _pct(p):
        if not mags:
            return 0.0
        i = max(0, min(len(mags) - 1, int(round(p * (len(mags) - 1)))))
        return mags[i]
    dist = {'min': (mags[0] if mags else 0.0), 'p25': _pct(0.25), 'median': _pct(0.5),
            'p75': _pct(0.75), 'max': (mags[-1] if mags else 0.0)}
    live_keep = {t for t in gate_adj if abs(legacy_gate.get(t, 0.0)) >= legacy_floor}
    desc = sorted((abs(v) for v in gate_adj.values()), reverse=True)
    k = min(len(desc), len(live_keep))
    rec_floor = desc[k - 1] if k > 0 else 0.0
    # Would-survive set under the recommended floor (selection by |S_adj|).
    survivors = {t: size_adj[t] for t in size_adj if abs(gate_adj.get(t, 0.0)) >= rec_floor}
    denom = lam * nav
    # Cap denominator mirrors the live sizer: GLOBAL λ (operator ruling
    # 2026-08-11), while sizing normalization uses the blended lam. Defaults
    # to lam so legacy callers see identical numbers.
    cap_denom = (lam_cap if lam_cap is not None else lam) * nav
    gross = sum(abs(v) for v in survivors.values())
    cap_binds = 0
    capped_gross = 0.0
    new_alloc = {}
    if gross > 0 and denom > 0:
        for t, v in survivors.items():
            tgt = v / gross * denom
            cap = PER_TICKER_CAP_SHARPE_FRAC * (abs(gate_adj.get(t, 0.0)) + 1.0) * cap_denom
            if abs(tgt) > cap:
                cap_binds += 1
                tgt = cap if tgt > 0 else -cap
            new_alloc[t] = tgt
            capped_gross += abs(tgt)
    # Legacy $ over the SAME survivor set (live cadence-weighted ticker_w, renormalized).
    live_surv = {t: live_ticker_w.get(t, 0.0) for t in survivors}
    lg = sum(abs(v) for v in live_surv.values())
    live_alloc = {t: (v / lg * denom) for t, v in live_surv.items()} if lg > 0 else {}
    moved = {t: round(new_alloc.get(t, 0.0) - live_alloc.get(t, 0.0)) for t in survivors}
    top_moves = dict(sorted(((t, d) for t, d in moved.items() if abs(d) >= 1000),
                            key=lambda kv: -abs(kv[1]))[:10])
    # Direction flips vs legacy sizing (size_adj sign != live ticker_w sign on a survivor).
    sign_flips = sorted(t for t in survivors
                        if live_ticker_w.get(t, 0.0) != 0.0
                        and (size_adj[t] > 0) != (live_ticker_w[t] > 0))
    return {'dist': dist, 'live_keep': len(live_keep), 'would_keep': len(survivors),
            'rec_floor': rec_floor, 'backstop_fires': {'gate': nb_g, 'size': nb_s},
            'cap_binds': cap_binds,
            'gross_after_cap_frac': round(capped_gross / denom, 4) if denom > 0 else 0.0,
            'sign_flips': sign_flips, 'top_dollar_moves': top_moves}


def _post_corr_cumsharpe_log(line: str) -> None:
    """Best-effort post of a corr_cumsharpe.live diagnostic line to #botjohn-log, for the
    operator's week-long live monitoring. Self-expiring via pipeline_config
    'corr_cumsharpe_log_until' (YYYY-MM-DD): silent no-op past that date, if the key is
    unset, or on ANY error. NEVER raises — the live `trade` step must never abort on a
    Discord failure. urllib + explicit User-Agent (Discord webhooks 403 a missing UA)."""
    try:
        import datetime as _dt
        import psycopg2
        url = None
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c, c.cursor() as cur:
            cur.execute("SELECT value FROM pipeline_config WHERE key = 'corr_cumsharpe_log_until'")
            row = cur.fetchone()
            if not row or not row[0]:
                return
            try:
                until = _dt.date.fromisoformat(str(row[0]).strip())
            except ValueError:
                return
            if _dt.date.today() > until:
                return
            cur.execute("SELECT webhook_urls->>'botjohn-log' FROM agent_registry "
                        "WHERE webhook_urls->>'botjohn-log' IS NOT NULL LIMIT 1")
            wrow = cur.fetchone()
            url = wrow[0] if wrow else None
        if not url:
            return
        import json as _json
        import urllib.request as _ur
        data = _json.dumps({'content': line[:1900]}).encode()
        req = _ur.Request(url, data=data, method='POST',
                          headers={'Content-Type': 'application/json',
                                   'User-Agent': 'fundjohn-sizer/1.0'})
        _ur.urlopen(req, timeout=8).read()
    except Exception as e:
        logger.warning('corr_cumsharpe.live discord post skipped (%s)', e)


def _post_flatten_alert(regime_state, active_count: int, broker: dict) -> None:
    """Loud best-effort #botjohn-log alert when the zero-conviction flatten fires.

    Names the regime, the carried-set size (len(active)), the number of positions
    flattened, and the total gross USD being liquidated. Reuses the
    _post_corr_cumsharpe_log webhook pattern (agent_registry
    webhook_urls->>'botjohn-log', urllib + explicit User-Agent) but is NOT
    date-gated — a liquidation alert must always fire. NEVER raises: a Discord (or
    DB) failure must not abort the live flatten, the orders still route."""
    try:
        gross = sum(abs(float(v)) for v in broker.values())
        line = ('\U0001F6A8 ZERO-CONVICTION FLATTEN [%s]: carried set of %d signal(s) '
                'fully rejected by the acting-strategy conviction gate -> flattening %d '
                'position(s), $%s gross liquidated.'
                % (regime_state, active_count, len(broker), '{:,.0f}'.format(gross)))
        logger.warning(line)
        import psycopg2
        url = None
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c, c.cursor() as cur:
            cur.execute("SELECT webhook_urls->>'botjohn-log' FROM agent_registry "
                        "WHERE webhook_urls->>'botjohn-log' IS NOT NULL LIMIT 1")
            wrow = cur.fetchone()
            url = wrow[0] if wrow else None
        if not url:
            return
        import json as _json
        import urllib.request as _ur
        data = _json.dumps({'content': line[:1900]}).encode()
        req = _ur.Request(url, data=data, method='POST',
                          headers={'Content-Type': 'application/json',
                                   'User-Agent': 'fundjohn-sizer/1.0'})
        _ur.urlopen(req, timeout=8).read()
    except Exception as e:
        logger.warning('zero-conviction flatten alert post skipped (%s)', e)


def _post_ops_alert(line: str) -> None:
    """Non-gated best-effort #botjohn-log post for sizer operational anomalies
    (weights-gap exclusions, account-state assertions). Same webhook mechanics as
    _post_flatten_alert; NEVER raises — an alert failure must not abort sizing."""
    try:
        import psycopg2
        url = None
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c, c.cursor() as cur:
            cur.execute("SELECT webhook_urls->>'botjohn-log' FROM agent_registry "
                        "WHERE webhook_urls->>'botjohn-log' IS NOT NULL LIMIT 1")
            wrow = cur.fetchone()
            url = wrow[0] if wrow else None
        if not url:
            return
        import json as _json
        import urllib.request as _ur
        data = _json.dumps({'content': line[:1900]}).encode()
        req = _ur.Request(url, data=data, method='POST',
                          headers={'Content-Type': 'application/json',
                                   'User-Agent': 'fundjohn-sizer/1.0'})
        _ur.urlopen(req, timeout=8).read()
    except Exception as e:
        logger.warning('ops alert post skipped (%s)', e)


def _recent_active_counts(lookback: int = 10) -> list[int]:
    """Recent per-cycle active-signal-set sizes (count of open execution_signals per
    signal_date), newest first. Fail-safe: [] on any error → baseline 0 → gate uses floor only."""
    try:
        import psycopg2
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c, c.cursor() as cur:
            cur.execute("""SELECT COUNT(*) FROM execution_signals WHERE status='open'
                           GROUP BY signal_date ORDER BY signal_date DESC LIMIT %s""", (lookback,))
            return [int(r[0]) for r in cur.fetchall()]
    except Exception:
        return []


# Shared regime scope for both signal loaders (operator directives 2026-08-13).
# Two disjoint regimes of trust:
#   • Rebalancer signals (no calendar_edge stamp): kept ONLY when minted under
#     the CURRENT regime — the flip-day cadence reset re-mints their book, so
#     prior-regime rows must never leak in.
#   • Calendar-edge signals (stamped into signal_params at mint by
#     run_strategies): the MINT regime is irrelevant — the engine records them
#     whenever their calendar window opens, INCLUDING in a non-qualifying
#     regime (the regime gate lets calendar strategies run-through). They size
#     only while the strategy is ELIGIBLE in the current regime, so a
#     window-open mint lies dormant until the next qualifying regime within
#     its cadence window, and holds through multiple regimes as long as each
#     is within the strategy's qualification standard. Mint-regime trust alone
#     would be WRONG here: weights rows exist for ineligible strategies
#     (load_current has no eligibility filter), so a same-regime dormant mint
#     would otherwise trade immediately in the unqualified regime.
# Consumes TWO regime_state params. String comparison (not ::boolean cast) so
# a malformed stamp can never raise mid-query.
_REGIME_SCOPE_CLAUSE = '''AND (
                           (COALESCE(signal_params->>'calendar_edge', '') NOT IN ('true', '1')
                            AND regime_state = %s)
                           OR (COALESCE(signal_params->>'calendar_edge', '') IN ('true', '1')
                               AND EXISTS (SELECT 1 FROM strategy_regime_params srp
                                           WHERE srp.strategy_id = execution_signals.strategy_id
                                             AND srp.regime_state = %s
                                             AND srp.eligible)))'''


def _tradable_classes() -> tuple[str, ...]:
    """Asset classes the signal loaders admit from alpaca_tradable_universe:
    crypto rows only once pooled crypto sizing is applied (flag unset ⇒ the
    universe stays us_equity-only, exactly as before crypto rows existed)."""
    return ('us_equity', 'crypto') if pooled_sizing_enabled() else ('us_equity',)


def _load_approved_carried_signals(weight_by_strat: dict[str, float],
                                   cadence_by_strat: dict[str, float] | None = None,
                                   regime_state: str | None = None,
                                   *, strategy_ids: set[str] | None = None,
                                   tradable_classes: tuple[str, ...] | None = None) -> list[dict]:
    """SP-6 Phase A — load the APPROVED carried set for today's reconcile.

    CADENCE WINDOW (operator directive 2026-07-25). Previously this was
    target_date = today ONLY, which made the operator's cadence/overlap design
    unreachable in production: every step of the live EOD lane (compute → 9:15
    gate → this sizer) was single-day, so a MONTHLY strategy contributed to the
    conviction gate for exactly ONE day per month and then vanished — low-cadence
    sleeves could never "add on naturally" to the higher-frequency ones. We now
    aggregate across each strategy's own cadence window, mirroring
    _load_active_window_signals ("information staying relevant in the period":
    a monthly signal contributes ~21 trading days, a weekly one 5, a daily one 1).

    TWO INVARIANTS DELIBERATELY PRESERVED:
      1. `lifecycle_state='APPROVED'` — still APPROVED-only. This must NEVER widen
         to COMPUTED: those are rows the 9:15 pre-market news gate may have
         deliberately vetoed, and resurrecting them would silently re-admit
         gate-rejected signals (see the EOD branch comment in size_positions).
      2. DISTINCT ON (strategy_id, ticker) ORDER BY target_date DESC — one row per
         (strategy, ticker), newest wins. A re-fire SUPERSEDES the prior signal
         rather than stacking, so a single strategy can never double-count its own
         contribution to the overlap (the FILLED-dupe defect class).

    Set OPENCLAW_EOD_CADENCE_WINDOW=0 to revert to the historical today-only
    behavior without a code change.

    Return shape is identical to _load_active_window_signals: a list of
    {strategy_id, ticker, direction, signal_date, entry_price, stop_loss,
     target_1, target_2} dicts ready for the ticker-weight aggregation loop.

    Filters to strategies present in weight_by_strat (same as the legacy
    loader); strategies absent from weights are excluded by the aggregation
    loop at L469 anyway, so this is a no-op guard, not a narrowing filter.
    Applies the same fail-open alpaca_tradable_universe filter as the legacy
    loader — dropped tickers are logged, not fatal.

    Crypto engine Phase 3 (crypto block only; equity call sites pass neither):
    `strategy_ids` restricts the query to those ids AND scopes the weights-gap
    audit to them (a crypto-regime call must not flag every equity strategy
    when the two regime labels coincide); `tradable_classes` overrides
    _tradable_classes() so the SHADOW crypto block can load crypto signals
    while the equity universe stays us_equity-only.
    """
    import psycopg2
    import psycopg2.extras
    import math as _math
    from datetime import date as _date, timedelta as _timedelta

    if not weight_by_strat:
        return []

    today = _date.today()
    window_on = os.environ.get('OPENCLAW_EOD_CADENCE_WINDOW', '1') == '1'
    cadence_by_strat = cadence_by_strat or {}
    # Coarse SQL lower bound = today - max cadence; the per-strategy filter below
    # tightens it. Window OFF → earliest == today (byte-identical to the old query).
    if window_on and cadence_by_strat:
        max_cad = max(cadence_by_strat.get(s, 1.0) for s in weight_by_strat)
    else:
        max_cad = 1.0
    earliest = today - _timedelta(days=max(0, _math.ceil(max_cad) - 1))

    sids = list(weight_by_strat.keys())
    if strategy_ids is not None:
        sids = [s for s in sids if s in strategy_ids]
        if not sids:
            return []
    _classes = tradable_classes if tradable_classes is not None else _tradable_classes()
    out = []
    tradable_symbols: set[str] = set()
    try:
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c:
            with c.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                # Regime-scoped (operator directives 2026-08-13) — same rationale
                # + calendar-edge porting exception as _load_active_window_signals.
                _rg = _REGIME_SCOPE_CLAUSE if regime_state else ''
                cur.execute(f'''
                    SELECT DISTINCT ON (strategy_id, ticker)
                           strategy_id, ticker, direction, signal_date,
                           entry_price, stop_loss, target_1, target_2,
                           signal_params, target_date
                    FROM execution_signals
                    WHERE lifecycle_state = 'APPROVED'
                      AND target_date <= %s
                      AND target_date >= %s
                      AND strategy_id = ANY(%s)
                      {_rg}
                    ORDER BY strategy_id, ticker, target_date DESC, signal_date DESC
                ''', (today, earliest, sids, regime_state, regime_state) if regime_state
                     else (today, earliest, sids))
                rows = cur.fetchall()
                tradable_symbols = load_tradable_symbols(c, classes=_classes)
                # Weights-gap audit (2026-07 S_prism_vq incident): a registry-approved
                # strategy that is ELIGIBLE in this regime, has in-window APPROVED
                # signals, but NO is_current weights row is invisible to the whole gate
                # below — it must be a loud alert, never a silent exclusion. Root cause
                # is always ordering (weights rebuild predates the strategy's
                # activation); the fix is a weights rebuild, not code. The eligibility
                # join suppresses honest dormancy (eligible=false strategies whose old
                # signals are still in a long cadence window — expected absence).
                gap_sids: list[str] = []
                _scope = '' if strategy_ids is None else 'AND es.strategy_id = ANY(%s)'
                if regime_state:
                    try:
                        cur.execute(f'''
                            SELECT DISTINCT es.strategy_id
                            FROM execution_signals es
                            JOIN strategy_registry sr ON sr.id = es.strategy_id
                            JOIN strategy_regime_params srp
                              ON srp.strategy_id = es.strategy_id
                             AND srp.regime_state = %s AND srp.eligible
                            WHERE sr.status = 'approved'
                              AND es.lifecycle_state = 'APPROVED'
                              AND es.regime_state = %s
                              AND es.target_date <= %s
                              AND es.target_date >= %s
                              AND NOT (es.strategy_id = ANY(%s))
                              {_scope}
                            ORDER BY 1
                        ''', (regime_state, regime_state, today, earliest, sids)
                             + (() if strategy_ids is None else (sorted(strategy_ids),)))
                        gap_sids = [g[0] for g in cur.fetchall()]
                    except Exception as ge:
                        logger.warning('sharpe_cadence EOD: weights-gap audit failed (%s)', ge)
    except Exception as e:
        logger.warning('sharpe_cadence EOD: approved-carried fetch failed (%s); falling back to empty', e)
        return []

    if gap_sids:
        _gap_line = ('sizer weights-gap: %d approved strategy(ies) with in-window APPROVED '
                     'signals have NO current weights row for this regime and are EXCLUDED '
                     'from the conviction gate: %s — rerun the weights rebuild to admit them'
                     % (len(gap_sids), ', '.join(gap_sids)))
        logger.warning(_gap_line)
        if not (_REDEPLOY_QUIET and tuple(_classes) != ('crypto',)):
            _post_ops_alert('⚠️ ' + _gap_line)

    dropped_untradable = 0
    dropped_stale = 0
    carried_fwd = 0
    for r in rows:
        # Per-strategy cadence tighten (mirrors _load_active_window_signals):
        # age 0 == today's emission; a cad=1 daily strategy keeps ONLY age 0.
        age = (today - r['target_date']).days
        if age > 0:
            cad = cadence_by_strat.get(r['strategy_id'], 1.0) if window_on else 1.0
            if age >= cad:
                dropped_stale += 1
                continue
            carried_fwd += 1
        if tradable_symbols and r['ticker'] not in tradable_symbols:
            dropped_untradable += 1
            continue
        # SP-5.1c: parse signal_params (psycopg2 DictCursor may deserialize jsonb
        # to dict already; handle str defensively — mirrors trade_handoff_builder.py).
        sp = r['signal_params'] or {}
        if isinstance(sp, str):
            try:
                sp = json.loads(sp) if sp else {}
            except ValueError:
                sp = {}
        out.append({'strategy_id': r['strategy_id'], 'ticker': r['ticker'],
                    'direction': r['direction'], 'signal_date': r['signal_date'],
                    'entry_price': r['entry_price'], 'stop_loss': r['stop_loss'],
                    'target_1': r['target_1'], 'target_2': r['target_2'],
                    'signal_params': sp})
    if dropped_untradable:
        logger.info('sharpe_cadence EOD: dropped %d untradable signals (universe=%d)',
                    dropped_untradable, len(tradable_symbols))
    if dropped_stale:
        logger.info('sharpe_cadence EOD: dropped %d stale signals (age >= cadence_days)', dropped_stale)
    logger.info('sharpe_cadence EOD: loaded %d APPROVED signals for %s '
                '(cadence_window=%s, %d carried forward from prior days)',
                len(out), today, 'ON' if window_on else 'OFF', carried_fwd)
    return out


def _load_active_window_signals(regime_state: str, weight_by_strat: dict[str, float],
                                cadence_by_strat: dict[str, float],
                                *, strategy_ids: set[str] | None = None,
                                tradable_classes: tuple[str, ...] | None = None):
    """Pull every open signal still within its strategy's cadence window.

    "Information staying relevant in the period" per design spec: a
    monthly strategy's signal contributes for ~21 trading days; a weekly
    strategy's for 5; a daily strategy's for 1. We aggregate across the
    window, not just today's emissions.

    For each (strategy, ticker) pair we keep the **most recent** open
    signal — if a strategy re-fires earlier than expected, the latest
    direction supersedes the prior one.

    Returns list of {strategy_id, ticker, direction} dicts ready for
    the ticker_weight aggregation loop.

    `strategy_ids` / `tradable_classes`: crypto block only — see
    _load_approved_carried_signals.
    """
    import psycopg2
    import psycopg2.extras
    from datetime import date as _date, timedelta as _timedelta

    if not weight_by_strat:
        return []

    today = _date.today()
    # Earliest signal_date that could still be active: today - max cadence.
    # No weekend buffer: cadence_days is now sourced from live avg_holding_days
    # (in strategy_weights._load_active_strategies), so a strategy that
    # appears stale on Monday morning genuinely hasn't generated new info.
    # The user's invariant (2026-05-19): only fresh information from the
    # cycle's actual cadence window — no expired information.
    # Coarse SQL lower-bound: math.ceil so the query never tightens past the
    # precise per-strategy filter below. cadence_by_strat values are floats
    # (NUMERIC(10,4) post-mig-122).
    import math as _math
    max_cad = max(cadence_by_strat.get(s, 1.0) for s in weight_by_strat) if cadence_by_strat else 1.0
    earliest = today - _timedelta(days=_math.ceil(max_cad))

    sids = list(weight_by_strat.keys())
    if strategy_ids is not None:
        sids = [s for s in sids if s in strategy_ids]
        if not sids:
            return []
    _classes = tradable_classes if tradable_classes is not None else _tradable_classes()
    out = []
    tradable_symbols: set[str] = set()
    try:
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c:
            with c.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                # Regime-scoped (operator directives 2026-08-13): a rebalancer's
                # signal minted under another regime must never feed this
                # regime's book — the flip-day cadence reset supplies a fresh
                # set the day the regime changes. EXCEPTION: calendar-edge
                # strategies (signal_params.calendar_edge, stamped at mint)
                # cannot re-mint off-window, so their signals PORT across the
                # flip for the rest of their cadence window — but only into
                # regimes the strategy is eligible for.
                _rg = _REGIME_SCOPE_CLAUSE if regime_state else ''
                cur.execute(f'''
                    SELECT DISTINCT ON (strategy_id, ticker)
                           strategy_id, ticker, direction, signal_date,
                           entry_price, stop_loss, target_1, target_2,
                           signal_params
                    FROM execution_signals
                    WHERE status = 'open'
                      AND strategy_id = ANY(%s)
                      AND signal_date >= %s
                      {_rg}
                    ORDER BY strategy_id, ticker, signal_date DESC
                ''', (sids, earliest, regime_state, regime_state) if regime_state
                     else (sids, earliest))
                rows = cur.fetchall()
                # Load the Alpaca tradable universe so delisted / halted /
                # unsupported tickers (FX, indexes, crypto) get dropped at
                # the active-window boundary — trade_handoff_builder's
                # filter doesn't apply here because the sharpe_cadence path
                # reads execution_signals directly. Fail-open on empty
                # set so a missing universe table can't halt trading.
                tradable_symbols = load_tradable_symbols(c, classes=_classes)
    except Exception as e:
        logger.warning('sharpe_cadence: active-window fetch failed (%s); falling back to today-only', e)
        return []
    # Per-strategy cadence filter: drop signals older than the strategy's
    # own window. The SQL query above used max_cad as a coarse upper
    # bound; here we tighten per strategy. Also drop tickers not in the
    # tradable universe (fail-open when set is empty).
    dropped_untradable = 0
    dropped_stale = 0
    for r in rows:
        sid = r['strategy_id']
        cad = cadence_by_strat.get(sid, 1.0)
        age = (today - r['signal_date']).days
        # Strict cadence: a cad=1 (daily) strategy contributes ONLY today's
        # signal; a cad=4 (4-day-holding) strategy contributes the last
        # 4 days of signals (age in [0,3]). Drop everything older.
        if age >= cad:
            dropped_stale += 1
            continue
        if tradable_symbols and r['ticker'] not in tradable_symbols:
            dropped_untradable += 1
            continue
        # SP-5.1c: parse signal_params (psycopg2 DictCursor may deserialize jsonb
        # to dict already; handle str defensively — mirrors trade_handoff_builder.py).
        sp = r['signal_params'] or {}
        if isinstance(sp, str):
            try:
                sp = json.loads(sp) if sp else {}
            except ValueError:
                sp = {}
        out.append({'strategy_id': sid, 'ticker': r['ticker'],
                    'direction': r['direction'], 'signal_date': r['signal_date'],
                    'entry_price': r['entry_price'], 'stop_loss': r['stop_loss'],
                    'target_1': r['target_1'], 'target_2': r['target_2'],
                    'signal_params': sp})
    if dropped_untradable:
        logger.info('sharpe_cadence: dropped %d untradable signals (universe=%d)',
                    dropped_untradable, len(tradable_symbols))
    if dropped_stale:
        logger.info('sharpe_cadence: dropped %d stale signals (age >= cadence_days)', dropped_stale)
    return out


# SP-5.1a (G1 prong 2): OCC option symbol pattern, e.g. SPY260626C00755000
# (1-6 char root incl. '.', YYMMDD expiry, C/P, 8-digit strike×1000). Held option
# legs surface in the broker book as OCC symbols; the equity-book loader must
# exclude them so neither this sizer's _classify_position_deltas nor open_reconcile's
# run_reconcile (same loader + classifier) orphan-closes a held leg as equity.
_OCC_RE = re.compile(r'^[A-Z.]{1,6}\d{6}[CP]\d{8}$')


def _is_occ_symbol(sym) -> bool:
    """True iff `sym` is an OCC-formatted option leg symbol (not an equity/crypto)."""
    if not sym:
        return False
    return bool(_OCC_RE.match(str(sym).strip().upper()))


def _expiry_close_dte() -> int:
    """SP-5.3 threshold resolver: env override or the module default."""
    raw = os.environ.get('OPENCLAW_OPTION_EXPIRY_CLOSE_DTE')
    if raw:
        try:
            return int(raw)
        except ValueError:
            logger.warning('expiry_close_dte: unparseable override %r — using default %d',
                           raw, OPTION_EXPIRY_CLOSE_DTE)
    return OPTION_EXPIRY_CLOSE_DTE


def _occ_dte(occ: str, today: date | None = None) -> int:
    """SP-5.3 (C1): calendar days to expiry from the OCC tail (yymmdd at occ[-15:-9];
    the _OCC_RE filter upstream guarantees 6 digits there). Parse failure → DTE 0
    + loud warning: an unreadable expiry is an unmanageable position — close it."""
    today = today or date.today()
    try:
        tail = occ[-15:-9]
        exp = date(2000 + int(tail[:2]), int(tail[2:4]), int(tail[4:6]))
        return (exp - today).days
    except (ValueError, IndexError):
        logger.warning('occ_dte: unparseable expiry on %r — treating as DTE 0 (expiring)', occ)
        return 0


# Phase 3 (D-1): asset class per key of the LAST broker read, parallel to the
# {ticker: usd} dict. Informational only — _classify_position_deltas never
# depends on it (it classifies by explicit `asset_classes` or key shape).
_broker_asset_classes: dict[str, str] = {}

_CRYPTO_CLASS = 'crypto'
_EQUITY_CLASS = 'us_equity'


def _broker_row_class(sym, raw_class) -> str:
    """'crypto' | 'us_equity' for one broker position row: the broker's own
    `asset_class` is authoritative; absent ⇒ the universe/shape test."""
    ac = str(raw_class or '').strip().lower()
    if ac:
        return _CRYPTO_CLASS if ac == _CRYPTO_CLASS else _EQUITY_CLASS
    from ingestion.crypto_flow import universe as _u
    return _CRYPTO_CLASS if _u.is_crypto_symbol(sym) else _EQUITY_CLASS


def _is_crypto_key(tkr) -> bool:
    """Shape test on an engine/broker key (sizer convention, cf. the '-USD' /
    '/' checks in the eligibility + margin paths)."""
    t = str(tkr or '')
    if '/' in t or t.upper().endswith('-USD'):
        return True
    from ingestion.crypto_flow import universe as _u
    return _u.is_crypto_symbol(t)  # compact 'BTCUSD' from a custom broker_loader


def _load_broker_positions_usd_with_class() -> tuple[dict, dict]:
    """Read current broker positions as ({ticker: signed_market_value_usd},
    {ticker: 'crypto'|'us_equity'}).

    Positive = long, negative = short. Returns ({}, {}) on any failure
    (fail-safe: the sizer then behaves as if book is flat — emits target
    orders, executor's idempotency catches duplicates).

    Crypto keys are INTERNAL form ('BTC-USD') whatever the broker spelling
    ('BTCUSD' position form, 'BTC/USD' asset form) via the one normaliser
    (`ingestion.crypto_flow.universe.internal_symbol`); a row the broker tags
    `asset_class == 'crypto'` always gets a '-USD' key, even for a pair the
    universe file does not know, so the orphan pass can see its class.
    Equity keys are the broker symbol, unchanged.

    SP-5.1a: OCC option legs (e.g. SPY260626C00755000) are EXCLUDED — this loader
    feeds the equity-book delta/orphan logic in both the daily sizer and the 9:28
    run_reconcile; an option leg keyed by its raw OCC symbol would be orphan_close'd
    as if it were equity. The option position lifecycle is owned by the executor +
    EOD carried set, not the equity book.
    """
    global _broker_asset_classes
    import subprocess
    import json as _json
    try:
        env = {**os.environ}
        # Alpaca CLI auto-detects ALPACA_API_KEY/SECRET via env.
        proc = subprocess.run(['/root/go/bin/alpaca', 'position', 'list'],
                              capture_output=True, env=env, timeout=15)
        if proc.returncode != 0:
            logger.warning('sharpe_cadence: broker position fetch failed (%s)', proc.stderr.decode()[:200])
            _broker_asset_classes = {}
            return {}, {}
        positions = _json.loads(proc.stdout)
        from ingestion.crypto_flow import universe as _u
        out = {}
        classes = {}
        excluded_legs = []
        for p in positions:
            try:
                qty = float(p.get('qty', 0))
                mkt = float(p.get('market_value', 0))
                if qty == 0:
                    continue
                sym = p['symbol']
                if _is_occ_symbol(sym):
                    excluded_legs.append(sym)
                    continue
                cls = _broker_row_class(sym, p.get('asset_class'))
                key = _u.internal_symbol(sym, crypto=True) if cls == _CRYPTO_CLASS else sym
                # market_value is signed (negative for shorts); use that.
                out[key] = mkt
                classes[key] = cls
            except (TypeError, ValueError):
                continue
        if excluded_legs:
            logger.info('sharpe_cadence: excluded %d held option leg(s) from equity book: %s',
                        len(excluded_legs), ', '.join(sorted(excluded_legs)))
        _broker_asset_classes = classes
        return out, classes
    except Exception as e:
        logger.warning('sharpe_cadence: broker fetch error (%s)', e)
        _broker_asset_classes = {}
        return {}, {}


def _load_broker_positions_usd():
    """{ticker: signed_market_value_usd} — see _load_broker_positions_usd_with_class
    (this wraps it; crypto keys are internal 'BTC-USD' form). Empty on failure."""
    return _load_broker_positions_usd_with_class()[0]


def _held_option_underlyings() -> dict[str, list[str]] | None:
    """SP-5 Phase 1b (G4b) + SP-5.3 (C4): held OCC option legs grouped by underlying root.

    Returns {underlying: [occ, ...]} for every held OCC option leg on the broker
    book; {} for a genuinely flat book; **None on ANY fetch/parse error** — callers
    must treat None as 'cannot prove flat' and fail-closed for option OPENS
    (silent-failure split: error ≠ empty). Underlying root = occ[:-15] (an OCC
    symbol is root + 6-digit yymmdd + C/P + 8-digit strike = a fixed 15-char tail).
    Non-OCC positions (equity, crypto) and zero-qty rows are ignored.

    Runs the SAME `alpaca position list` CLI pattern as _load_broker_positions_usd
    (subprocess, 15s timeout).
    """
    import subprocess
    import json as _json
    try:
        env = {**os.environ}
        proc = subprocess.run(['/root/go/bin/alpaca', 'position', 'list'],
                              capture_output=True, env=env, timeout=15)
        if proc.returncode != 0:
            logger.warning('held_option_underlyings: broker fetch failed (%s)',
                           proc.stderr.decode()[:200])
            return None
        positions = _json.loads(proc.stdout)
        from collections import defaultdict
        out = defaultdict(list)
        for p in positions:
            try:
                if float(p.get('qty', 0)) == 0:
                    continue
                sym = str(p['symbol']).strip().upper()
                if not _is_occ_symbol(sym):
                    continue
                out[sym[:-15]].append(sym)
            except (TypeError, ValueError, KeyError):
                continue
        return dict(out)
    except Exception as e:
        logger.warning('held_option_underlyings: broker fetch error (%s)', e)
        return None


def _classify_position_deltas(
    target_usd: dict[str, float],
    broker: dict[str, float],
    ticker_meta: dict,
    pooled: bool | None = None,
    asset_classes: dict[str, str] | None = None,
) -> list[tuple[str, float, str]]:
    """Classify position deltas into emission kinds: delta, flip_close, flip_open, orphan_close.

    Pure function: no DB, no broker calls. Takes target positions, current broker positions,
    and ticker metadata; returns a list of (ticker, signed_usd, kind) tuples.

    Each ticker is classified as one of:
      • delta         — single order; close_only auto-detected downstream when the delta
                        direction has no aligned bracket.
      • orphan_close  — ticker held but absent from current targets;
                        strategy_id='__close_orphan__', tier-0 in executor.
      • flip_close    — current and target have OPPOSITE signs. Liquidates the existing
                        position fully. Tier-1 in executor. Paired with flip_open below;
                        flip_open must wait for the close to fill (executor polls). Alpaca
                        bracket orders do not support auto-reverse so we CANNOT submit a
                        single oversize bracket.
      • flip_open     — the paired new-direction open following flip_close. Tier-2 (short)
                        or tier-3 (long) in executor.

    Args:
        target_usd:  dict[str, float] — target position in USD, per ticker
        broker:      dict[str, float] — current broker positions in USD
                     (positive=long, negative=short)
        ticker_meta: dict — mutable; will be populated with __close_orphan__ metadata
                     for orphan tickers not already present
        pooled:      crypto engine Phase 3 — None ⇒ `pooled_sizing_enabled()`
                     (OPENCLAW_CRYPTO_POOLED_SIZING=1). When NOT pooled, crypto
                     broker positions are SKIPPED by the orphan pass (the legacy
                     crypto lane owns them; Review Focus 2) and counted in an
                     `orphan_pass: crypto_skipped=N` line. Deltas/flips on
                     TARGETED keys are unaffected.
        asset_classes: optional {ticker: 'crypto'|'us_equity'}; a key absent
                     from it (or None) is classed by shape ('/' or '-USD' ⇒ crypto).

    Returns:
        list[tuple[str, float, str]] — each (ticker, signed_usd, kind) emission
    """
    # First pass: identify flips (opposite-sign transitions).
    flip_tickers: set[str] = set()
    for tkr, target in target_usd.items():
        current = broker.get(tkr, 0.0)
        if current == 0.0 or target == 0.0:
            continue
        # Opposite-sign check
        if (target > 0 > current) or (target < 0 < current):
            flip_tickers.add(tkr)

    # Second pass: emit deltas and flips for all targets.
    emissions: list[tuple[str, float, str]] = []
    for tkr, target in target_usd.items():
        current = broker.get(tkr, 0.0)
        if tkr in flip_tickers:
            emissions.append((tkr, -current, 'flip_close'))
            emissions.append((tkr,  target,  'flip_open'))
        else:
            delta = target - current
            if delta != 0.0:
                emissions.append((tkr, delta, 'delta'))

    # Third pass: emit orphan_closes for positions in broker but not in targets.
    # Class-aware (Phase 3): unless pooled, crypto positions are the legacy
    # crypto lane's — never orphan-closed from here.
    if pooled is None:
        pooled = pooled_sizing_enabled()
    crypto_skipped = 0
    for tkr, current in broker.items():
        if tkr in target_usd or current == 0.0:
            continue
        if not pooled:
            ac = (asset_classes or {}).get(tkr)
            if (ac == _CRYPTO_CLASS) if ac else _is_crypto_key(tkr):
                crypto_skipped += 1
                continue
        emissions.append((tkr, -current, 'orphan_close'))
        if tkr not in ticker_meta:
            ticker_meta[tkr] = {'strategies': ['__close_orphan__'], 'directions': [0],
                                'brackets': []}
    if crypto_skipped:
        logger.info('orphan_pass: crypto_skipped=%d (pooled=0; legacy crypto lane owns them)',
                    crypto_skipped)

    return emissions


def _inject_option_hedge_targets(cur, target_usd, account_state):
    """SP-5.1b-ii: add option delta-hedge share targets ON TOP of the normalized
    equity target_usd (post-normalization, cap-exempt — a hedge is a requirement,
    not a discretionary allocation). Reads APPROVED is_hedge execution_signals rows
    (written by the EOD compute_option_hedge_targets step) carrying hedge_shares in
    signal_params; injects signed shares*price into target_usd[underlying].

    Headroom guard (operator decision): the hedge adds gross on TOP of equity. If
    the hedge's gross would breach available buying power (after equity), scale the
    hedge DOWN proportionally + WARN; if no headroom, inject nothing + WARN. NEVER
    reduce equity; never silently zero a hedge without logging.
    """
    import json
    cur.execute(
        """SELECT ticker, direction, signal_params FROM execution_signals
           WHERE lifecycle_state='APPROVED' AND COALESCE(signal_params->>'is_hedge','')='true'
                 AND target_date = (SELECT MAX(target_date) FROM execution_signals
                                    WHERE lifecycle_state='APPROVED' AND COALESCE(signal_params->>'is_hedge','')='true')""")
    rows = cur.fetchall()
    if not rows:
        return target_usd
    # signed hedge $ per ticker
    hedge_usd = {}
    for ticker, direction, sparams in rows:
        sp = sparams if isinstance(sparams, dict) else json.loads(sparams or '{}')
        shares = float(sp.get('hedge_shares') or 0.0)
        if shares <= 0:
            continue
        px = _spot_price(ticker)
        if not px:
            continue
        signed = shares * px * (1.0 if str(direction).upper() == 'LONG' else -1.0)
        hedge_usd[ticker] = hedge_usd.get(ticker, 0.0) + signed
    if not hedge_usd:
        return target_usd
    # Headroom guard: hedge gross on top of equity gross must fit buying power.
    nav = float(account_state.get('equity') or 100_000.0)
    bp = float(account_state.get('buying_power') or account_state.get('daytrading_buying_power') or (4.0 * nav))
    equity_gross = sum(abs(v) for v in target_usd.values())
    hedge_gross = sum(abs(v) for v in hedge_usd.values())
    headroom = bp - equity_gross
    if hedge_gross > 0 and headroom <= 0:
        logger.warning('option-hedge: no buying-power headroom (bp=%.0f equity_gross=%.0f); hedge NOT injected', bp, equity_gross)
        return target_usd
    if hedge_gross > headroom > 0:
        scale = headroom / hedge_gross
        logger.warning('option-hedge: hedge gross $%.0f > headroom $%.0f; scaling hedge by %.3f', hedge_gross, headroom, scale)
        hedge_usd = {t: v * scale for t, v in hedge_usd.items()}
    for t, v in hedge_usd.items():
        target_usd[t] = target_usd.get(t, 0.0) + v
    return target_usd


def _warn_options_dropped_no_equity_scale(opt_active, reason: str) -> None:
    """SP-5.1a (G1 prong 1) fail-closed: option orders are sized at the equity path's
    per-unit-weight USD `scale`. If the equity side produced no scale (e.g. no equity
    signals at all), we cannot size options safely — emit NO option orders and log
    loudly. A future refinement could self-scale options against NAV directly."""
    if opt_active:
        sids = sorted({s.get('strategy_id') for s in opt_active if s.get('strategy_id')})
        logger.warning(
            'regime_blended_sizer.sharpe_cadence: %d option contributor(s) DROPPED '
            '(no equity scale: %s) — option strategies %s emitted ZERO orders this cycle '
            '(fail-closed; options size at the equity path scale)',
            len(opt_active), reason, sids)


def _consolidate_option_orders(opt_active, weight_by_strat, sharpe_by_strat, scale,
                               nav, account_state, equity_gross):
    """SP-5.1a (G1 prong 1 + G2): build per-UNDERLYING option orders from the
    partitioned option-class contributors. Mirrors the equity emission loop's order
    shape, with option-specific semantics:

      • per-UNDERLYING aggregation over option contributors only:
          w = Σ weight×dir (same _dir_to_int), net_sharpe = Σ sharpe×dir
      • no conviction floor here — the legacy min_cumulative_sharpe gate was retired
        2026-07-01 (options are inert: no live option strategy). TODO: add an
        option-appropriate conviction gate when the first option strategy promotes.
      • option_spec = first contributor's spec; a LATER contributor with a DIFFERENT
        spec logs a loud warning (first-wins) — keeps the structure deterministic
      • strategy_id = option-only composite '|'.join(sorted(set(sids)))[:120]  (G2:
        stable, option-only contributor set ⇒ idempotent option_hedge_ledger key)
      • notional_usd = abs(w × scale)  (per-unit-weight USD parity with the equity path)
      • emission semantics = plain open: options NEVER net against the equity broker
        map, never flip, never orphan (current_usd=0.0; action via _derive_action with
        kind='delta', current=0.0). The option position lifecycle is owned by the
        executor + EOD carried set.
      • brackets all None; instrument_class='option'; source_mode='sharpe_cadence'.

    ON-TOP HEADROOM GUARD (mirrors _inject_option_hedge_targets): option gross adds on
    TOP of the equity book. headroom = buying_power − equity_gross. If option gross >
    headroom > 0 → scale ALL option notionals down proportionally + WARN; if
    headroom <= 0 → emit NO option orders + WARN. NEVER touch equity targets.

    Returns a list of order dicts (same keys as the equity emission loop builds).
    """
    if not opt_active:
        return []

    from collections import defaultdict
    u_w = defaultdict(float)
    u_net_sharpe = defaultdict(float)
    u_sids = defaultdict(list)        # contributor sids per underlying (in arrival order)
    u_spec = {}                       # first-wins spec per underlying

    for s in opt_active:
        sid = s.get('strategy_id')
        tkr = s.get('ticker')
        if not sid or not tkr or sid not in weight_by_strat:
            continue
        d = _dir_to_int(s.get('direction'))
        if d == 0:
            continue
        spec = (s.get('signal_params') or {}).get('option_spec')
        if not spec:
            continue
        u_w[tkr] += weight_by_strat[sid] * d
        u_net_sharpe[tkr] += sharpe_by_strat.get(sid, 0.0) * d
        u_sids[tkr].append(sid)
        if tkr not in u_spec:
            u_spec[tkr] = spec
        elif u_spec[tkr] != spec:
            logger.warning(
                'regime_blended_sizer.sharpe_cadence: CONFLICTING option_spec on %s '
                '(strategy %s spec differs from first-seen) — keeping FIRST spec %s, '
                'ignoring the conflicting one', tkr, sid, u_spec[tkr])

    if not u_w:
        return []

    # (Legacy min_cumulative_sharpe conviction gate removed 2026-07-01 — see the
    # docstring TODO. Options are inert; no live option strategy routes here.)

    # Per-unit-weight USD parity with the equity scale.
    opt_usd = {tkr: w * scale for tkr, w in u_w.items()}

    # ON-TOP headroom guard (mirrors _inject_option_hedge_targets). equity_gross is the
    # actual Σ|target_usd| of the equity targets (passed by the caller after the
    # min-notional renorm); option gross adds on TOP of it.
    bp = float(account_state.get('buying_power')
               or account_state.get('daytrading_buying_power')
               or (4.0 * nav))
    opt_gross = sum(abs(v) for v in opt_usd.values())
    headroom = bp - equity_gross
    if opt_gross > 0 and headroom <= 0:
        logger.warning('option-consolidate: no buying-power headroom (bp=%.0f equity_gross=%.0f); '
                       '%d option order(s) NOT emitted', bp, equity_gross, len(opt_usd))
        return []
    if opt_gross > headroom > 0:
        dn = headroom / opt_gross
        logger.warning('option-consolidate: option gross $%.0f > headroom $%.0f; scaling options by %.4f',
                       opt_gross, headroom, dn)
        opt_usd = {t: v * dn for t, v in opt_usd.items()}

    orders = []
    for tkr, usd in opt_usd.items():
        dir_sign = 1 if usd >= 0 else -1
        sid_out = '|'.join(sorted(set(u_sids[tkr])))[:120]
        orders.append({
            'ticker':                  tkr,
            'strategy_id':             sid_out,
            'direction':               'long' if dir_sign > 0 else 'short',
            'notional_usd':            abs(usd),
            'pct_nav':                 abs(usd) / nav,
            'shares':                  0,
            'entry':                   None,
            'stop':                    None,
            't1':                      None,
            't2':                      None,
            'kelly_final':             abs(usd) / nav,
            'source_mode':             'sharpe_cadence',
            'target_usd':              usd,
            'current_usd':             0.0,   # options never net the equity broker map
            'contributing_strategies': list(u_sids[tkr]),
            'flip_action':             None,
            'action':                  _derive_action('delta', 0.0, usd, dir_sign),
            'instrument_class':        'option',
            'option_spec':             u_spec[tkr],
        })
    return orders


def _apply_size_scalars(weight_by_strat: dict, size_scalars: dict, gate_on: bool) -> dict:
    """Allocation-only size_scalar application. When gate_on, multiply each
    strategy's daily_weight by its approved size_scalar (missing → 1.0, so a
    strategy absent from `size_scalars` is unchanged; an explicit 0.0 mutes).
    When OFF, return weights untouched (byte-identical routing)."""
    if not gate_on:
        return dict(weight_by_strat)
    out = {}
    for sid, w in weight_by_strat.items():
        s = size_scalars.get(sid, 1.0)
        out[sid] = w * s
    return out


def _build_contributions(strategies: list, directions: list, eff_weight_by_strat: dict) -> list:
    """Signed per-representative allocation terms for one ticker:
    contribution = eff_weight × direction (the exact value summed into ticker_w).
    Skips synthetic markers / strategies absent from eff_weight_by_strat."""
    out = []
    for sid, d in zip(strategies, directions):
        if sid not in eff_weight_by_strat:
            continue
        out.append({'strategy_id': sid,
                    'contribution': eff_weight_by_strat[sid] * d,
                    'direction': d})
    return out


def _scaled_target_diff(survivors: dict, weight_by_strat: dict, size_scalars: dict,
                        raw_targets: dict, lam_nav: float) -> dict:
    """SHADOW: what the per-ticker dollar targets WOULD be with size_scalars
    applied (allocation-only), vs the raw targets actually routed this cycle.
    `survivors` = {ticker: [(strategy_id, direction_int), ...]} (post-gate).
    Returns {ticker: {raw_usd, scaled_usd, delta_usd}}. Renormalises the scaled
    weights to the same lam_nav gross (mirrors the live scale = lam·NAV/Σ|w|)."""
    scaled_w = {tkr: sum(weight_by_strat.get(sid, 0.0) * size_scalars.get(sid, 1.0) * d
                         for sid, d in members)
                for tkr, members in survivors.items()}
    gross = sum(abs(w) for w in scaled_w.values())
    if gross <= 0:
        return {}
    scale = lam_nav / gross
    out = {}
    for tkr, w in scaled_w.items():
        scaled_usd = w * scale
        raw_usd = raw_targets.get(tkr, 0.0)
        out[tkr] = {'raw_usd': raw_usd, 'scaled_usd': scaled_usd,
                    'delta_usd': scaled_usd - raw_usd}
    return out


def _maybe_flatten_zero_conviction(active, regime_state, ticker_meta, nav, confirmer,
                                   _ortho_groups, sharpe_by_strat, eff_weight_by_strat,
                                   weight_by_strat, account_state, opt_active,
                                   instrument_class: str | None = None):
    """FLATTEN-on-genuine-zero-conviction (both daily signal-target lanes).

    Called from the post-conviction-gate empty check (`if not ticker_w:`) when a
    HEALTHY carried set has been FULLY rejected by the acting-strategy conviction gate
    (min_acting_strategies, 2026-08-22; formerly the S_adj floor).

    Returns a list of orphan_close orders for EVERY held broker position when ALL of
    the gate conditions below hold; returns None (→ caller keeps the historical
    HOLD, byte-identical to prior behavior) in EVERY other case:

      1. a DAILY signal-target lane — either the legacy T+1 EOD-register flow or
         the same-day flow. After the §8 flag migration these two are complements
         (signal_target_mode), so this disjunction is exhaustive by construction;
         it is spelled out (a) to document intent and (b) so a future third lane
         does not inherit flatten authority silently. History: the original
         predicate admitted ONLY the EOD lane, so the 2026-07-29 same-day pivot
         silently disarmed the switch — on 2026-08-06 a fully-gated 327-signal day
         held a 7-position book instead of flattening (fixed 2026-08-07); AND
      2. OPENCLAW_INTRADAY_REDEPLOY != '1'     — NEVER on an intraday regime-
         transition redeploy. That subprocess INHERITS the parent env
         (scripts/redeploy_pipeline.py: `env = {**os.environ}`), so this
         exclusion is load-bearing — an intraday flatten would liquidate the book on
         a momentary regime blip; AND
      3. len(active) >= SIGNAL_SET_MIN_FLOOR   — a healthy carried set (a thin/
         degenerate ~2-signal day must not trigger a liquidation; a 0-signal
         outage day never reaches this branch at all — it exits earlier on the
         empty carried set, so a pipeline failure can never flatten); AND
      4. OPENCLAW_FLATTEN_ON_ZERO_CONVICTION == '1' — default-OFF operator kill-
         switch (this whole feature is inert until the operator flips it).

    Reuses the SAME order-emission tail the normal path uses (_emit_orders_from_targets
    with target_usd={}), so orphan_close order dicts are field-identical to the normal
    orphan path — no hand-rolled dicts. opt_active is passed empty.

    instrument_class (crypto engine Phase 3, spec §5.3a — the flatten is
    evaluated PER CLASS): None ⇒ today's behaviour (whole book); 'equity' ⇒
    only non-crypto broker rows are flattened (crypto conviction neither keeps
    the equity flatten from firing nor is flattened by it); 'crypto' ⇒ only
    crypto rows, and only when pooled sizing is applied (flag unset ⇒ the
    legacy crypto lane owns crypto positions ⇒ None)."""
    from execution.signal_target_mode import sameday_signal_target_on
    if instrument_class == 'crypto' and not pooled_sizing_enabled():
        return None
    if not ((_eod_signal_register_lane() or sameday_signal_target_on())
            and os.environ.get('OPENCLAW_INTRADAY_REDEPLOY') != '1'
            and os.environ.get('OPENCLAW_FLATTEN_ON_ZERO_CONVICTION') == '1'
            and len(active) >= SIGNAL_SET_MIN_FLOOR):
        return None
    broker = _filter_broker_by_class(_load_broker_positions_usd(), instrument_class)
    if not broker:
        # Already flat, or the broker fetch failed (fail-safe: empty dict). Nothing
        # to flatten and we must not act on an unknown book → HOLD.
        logger.info('regime_blended_sizer.sharpe_cadence: zero-conviction flatten armed '
                    '(healthy carried set %d fully gated) but broker book is empty — '
                    'nothing to flatten', len(active))
        return None
    logger.warning('regime_blended_sizer.sharpe_cadence: ZERO-CONVICTION FLATTEN — '
                   'healthy carried set (%d signal(s)) fully rejected by the acting-'
                   'strategy gate in %s; flattening %d broker position(s)',
                   len(active), regime_state, len(broker))
    if not (_REDEPLOY_QUIET and instrument_class != 'crypto'):
        _post_flatten_alert(regime_state, len(active), broker)
    _warn_options_dropped_no_equity_scale(opt_active, 'zero-conviction flatten')
    return _emit_orders_from_targets(
        {}, ticker_meta, nav, confirmer, _ortho_groups, sharpe_by_strat,
        eff_weight_by_strat, [], weight_by_strat, 0.0, account_state, broker=broker)


# ── Crypto pooled sizing block (crypto engine Phase 3, spec §5.3–§5.3c) ──────
# Everything below runs ONLY when _sharpe_cadence_path is handed a crypto
# regime (crypto_regime_state is not None). It computes the crypto sub-book on
# its own copies; the caller merges it into the emitted book only when
# OPENCLAW_CRYPTO_POOLED_SIZING=1. Each touchpoint is a module-level name so
# tests can stub it without reaching Postgres / Redis.

CRYPTO_SIZING_LAST_LINE_KEY = 'crypto_sizing_last_line'
# 2026-12-02 operator ruling: BTC is bound to its conviction in EVERY lane, so
# the 24/7 crypto-only redeploy must size against the equity convictions of the
# last equity deploy (15:00 ET trade step or an equity redeploy) — never against
# a re-derived after-hours signal set. Every equity lane writes this snapshot;
# crypto_redeploy_sizer reads it.
EQUITY_CONVICTION_SNAPSHOT_KEY = 'pooled_equity_conviction_snapshot'
BTC_TICKER = 'BTC-USD'


def _post_crypto_sizing_line(line: str) -> None:
    """Post the crypto_sizing.* line to #botjohn-log, UNGATED (final-review
    M-2: _post_corr_cumsharpe_log self-expires on pipeline_config
    corr_cumsharpe_log_until, so the shadow-review line would never arrive).
    Same webhook lookup + urllib/User-Agent mechanism; posts in a crypto
    redeploy too (not _REDEPLOY_QUIET-gated). Fail-open: never raises."""
    try:
        import psycopg2
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c, c.cursor() as cur:
            cur.execute("SELECT webhook_urls->>'botjohn-log' FROM agent_registry "
                        "WHERE webhook_urls->>'botjohn-log' IS NOT NULL LIMIT 1")
            wrow = cur.fetchone()
        url = wrow[0] if wrow else None
        if not url:
            return
        import json as _json
        import urllib.request as _ur
        req = _ur.Request(url, data=_json.dumps({'content': line[:1900]}).encode(), method='POST',
                          headers={'Content-Type': 'application/json',
                                   'User-Agent': 'fundjohn-sizer/1.0'})
        _ur.urlopen(req, timeout=8).read()
    except Exception as e:  # noqa: BLE001
        logger.warning('crypto_sizing: discord post skipped (%s)', e)


def _strategy_classes() -> dict[str, str]:
    """{strategy_id: 'crypto'|'equity'} parsed ONCE per sizer run from the
    manifest (strategies.instrument_class.instrument_class_for re-parses it per
    call). Every class other than 'crypto' (equity, etp, …) is equity.
    Fail-open: {} (every strategy equity ⇒ empty crypto book), logged."""
    try:
        from strategies.instrument_class import LifecycleStateMachine, _DEFAULT_MANIFEST
        sm = LifecycleStateMachine.from_manifest(_DEFAULT_MANIFEST)
        return {sid: ('crypto' if str(getattr(rec, 'instrument_class', '') or '').lower() == 'crypto'
                      else 'equity')
                for sid, rec in sm._records.items()}
    except Exception as e:  # noqa: BLE001
        logger.warning('crypto_sizing: manifest class read failed (%s); no crypto strategies', e)
        return {}


def _load_crypto_hold_state() -> dict:
    from execution import crypto_hold as _ch
    return _ch.hold_state()


def _write_crypto_sizing_last_line(line: str) -> None:
    """pipeline_config.crypto_sizing_last_line (dashboard Task 9 reads it).
    Fail-open: never raises into sizing."""
    try:
        import psycopg2
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c, c.cursor() as cur:
            cur.execute(
                """INSERT INTO pipeline_config (key, value, description, updated_at)
                   VALUES (%s, %s, %s, NOW())
                   ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()""",
                (CRYPTO_SIZING_LAST_LINE_KEY, line[:4000],
                 'Last crypto_sizing.{shadow|apply} line from the pooled sizer (Phase 3)'))
    except Exception as e:  # noqa: BLE001
        logger.warning('crypto_sizing: last-line write skipped (%s)', e)


def _write_equity_conviction_snapshot(*, eq_gross, liq_eq, lam_global, nav, regime_state,
                                      n_tickers) -> dict:
    """pipeline_config.pooled_equity_conviction_snapshot — the equity conviction
    gross (Σ|ticker_w| after every gate: the pooled normaliser's equity term)
    that THIS equity sizing pass handed the crypto block, with the λ and the
    equity liquidity dampener it used. Written by every equity lane (the 15:00
    ET trade step and equity regime redeploys, 0.0 on an equity-empty cycle);
    read by crypto_redeploy_sizer so the 24/7 crypto-only redeploy sizes BTC
    against the equity book that was actually deployed (operator ruling
    2026-12-02). Fail-open: a write failure never touches sizing."""
    from datetime import timezone as _tz
    lane = 'equity_redeploy' if os.environ.get('OPENCLAW_INTRADAY_REDEPLOY') == '1' else 'daily_cycle'
    snap = {'eq_gross': float(eq_gross), 'liq_eq': float(liq_eq), 'lam_global': float(lam_global),
            'nav': float(nav), 'regime_state': regime_state, 'n_tickers': int(n_tickers),
            'lane': lane, 'written_at': datetime.now(_tz.utc).isoformat(timespec='seconds')}
    logger.info('crypto_sizing: equity_conviction_snapshot eq_gross=%.4f liq_eq=%.2f lam=%.2f '
                'n_tickers=%d regime=%s lane=%s', snap['eq_gross'], snap['liq_eq'],
                snap['lam_global'], snap['n_tickers'], regime_state, lane)
    try:
        import psycopg2
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c, c.cursor() as cur:
            cur.execute(
                """INSERT INTO pipeline_config (key, value, description, updated_at)
                   VALUES (%s, %s, %s, NOW())
                   ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()""",
                (EQUITY_CONVICTION_SNAPSHOT_KEY, json.dumps(snap),
                 'Equity conviction gross the last equity sizing pass handed the pooled crypto block '
                 '(read by the crypto-only redeploy; operator ruling 2026-12-02)'))
    except Exception as e:  # noqa: BLE001
        logger.warning('crypto_sizing: equity conviction snapshot write skipped (%s)', e)
    return snap


def _crypto_book_from_equity(crypto_regime_state, crypto_params, *, nav, lam_global, eq_gross,
                             liq_eq, account_state, regime_state, n_tickers):
    """Equity-lane entry to the crypto block: snapshot the equity conviction the
    block is about to size against (pooled_equity_conviction_snapshot), then run
    it. The crypto-only redeploy calls _crypto_book directly with the snapshot."""
    try:
        _write_equity_conviction_snapshot(eq_gross=eq_gross, liq_eq=liq_eq, lam_global=lam_global,
                                          nav=nav, regime_state=regime_state, n_tickers=n_tickers)
    except Exception as e:  # noqa: BLE001 — the snapshot must never raise into equity sizing
        logger.warning('crypto_sizing: equity conviction snapshot failed (%s)', e)
    return _crypto_book(crypto_regime_state, crypto_params, nav=nav, lam_global=lam_global,
                        eq_gross=eq_gross, liq_eq=liq_eq, account_state=account_state)


def _crypto_held_usd() -> dict:
    """Held crypto market value by internal symbol (funding pass `current`).
    Broker read failure ⇒ {} (every target counts as new buying: conservative)."""
    book, cls = _load_broker_positions_usd_with_class()
    return {k: v for k, v in (book or {}).items()
            if ((cls.get(k) == _CRYPTO_CLASS) if cls.get(k) else _is_crypto_key(k))}


def _broker_key_is_crypto(tkr) -> bool:
    ac = _broker_asset_classes.get(tkr)
    return (ac == _CRYPTO_CLASS) if ac else _is_crypto_key(tkr)


def _filter_broker_by_class(broker: dict, instrument_class: str | None) -> dict:
    """'crypto' ⇒ crypto keys only; 'equity' ⇒ everything else; None ⇒ as-is."""
    if instrument_class is None or not broker:
        return broker
    want = instrument_class == 'crypto'
    return {k: v for k, v in broker.items() if _broker_key_is_crypto(k) == want}


def _crypto_pooled_block(*, crypto_regime_state, crypto_params, nav, lam_global,
                         eq_gross, liq_eq, account_state, bench_ids, classes,
                         mode) -> dict:
    """Crypto sub-book of the pooled sizer. Pure w.r.t. the equity book (reads
    nothing the equity path mutates, mutates nothing it reads).

    Order of operations (controller ruling 2026-11-10):
      weights load_current(crypto_regime) for crypto-class ids → crypto signals
      (explicit crypto tradable classes, so SHADOW mode can see them while the
      equity universe stays us_equity-only) → stablecoins dropped → S_adj
      (crypto-regime similarity) → acting gate (crypto params) → S_m_crypto
      hurdle (floor_zero; applied only with a qualified BTC sleeve ticker) →
      crypto beta budget (OPENCLAW_CRYPTO_BETA_BUDGET, default ON; independent
      of the SPY flag) → BTC sleeve floor (benchmark_min_nav_frac_crypto;
      weight-injected so the post-normaliser BTC lands at frac·NAV, runs
      whenever the sleeve's BTC LONG signal is loaded, S_m-independent and
      even with no weight row / no other crypto signal; exempt from the
      per-ticker and cluster caps, protected by crypto_gross_cap) → pooled
      normaliser → dust →
      per-ticker cap → cluster cap → BTC corr removal → BTC D-4′ clamp
      (benchmark_max_nav_frac_crypto) → long-only clamp → crypto_gross_cap →
      funding_pass (net new buying vs nmbp) → hold-flat. Then the shadow/apply line (log + #botjohn-log + pipeline_config).

    Returns {'targets', 'ticker_meta', 'gate_net_sharpe', 'rows', 'crypto_ids',
    'active', 'bench_tkrs', 'gross_w', 'line', 'empty_reason', 'floor_usd',
    'pool', 'sleeve_acting'}."""
    from collections import defaultdict
    from execution import pooled_sizing as _ps
    from execution import strategy_weights as _sw
    from execution import benchmark_sleeve as _bsl
    from execution import benchmark_sizing as _bsz

    res = {'targets': {}, 'ticker_meta': {}, 'gate_net_sharpe': {}, 'rows': [],
           'crypto_ids': set(), 'active': [], 'bench_tkrs': set(), 'bench_ids': set(), 'eff_by': {},
           'gross_w': 0.0,
           'line': None, 'empty_reason': None,
           'floor_usd': 0.0, 'pool': 0.0, 'sleeve_acting': False, 'zero_conviction': set()}
    crypto_ids_all = {s for s, c in classes.items() if c == 'crypto'}
    res['crypto_ids'] = crypto_ids_all
    rows = [r for r in (_sw.load_current(crypto_regime_state) or [])
            if r.get('strategy_id') in crypto_ids_all]
    res['rows'] = rows
    w_by = {r['strategy_id']: float(r['daily_weight']) for r in rows}
    sh_by = {r['strategy_id']: float(r['effective_sharpe']) for r in rows}
    cad_by = {r['strategy_id']: float(r['cadence_days']) for r in rows}
    n_by = {r['strategy_id']: r.get('bt_n') for r in rows}
    try:
        from execution import regime_param_resolver as _rpr
        _scal = _rpr.size_scalars_for_regime(crypto_regime_state)
    except Exception as e:  # noqa: BLE001
        logger.warning('crypto_sizing: size_scalar load failed (%s); 1.0', e)
        _scal = {}
    eff_by = _apply_size_scalars(w_by, _scal, os.environ.get('OPENCLAW_STRATEGY_SIZE_SCALAR') == '1')

    # Signals: execution_signals.regime_state carries the EQUITY label for
    # every row (engine.write_signals stamps one regime per run), so scoping by
    # the crypto label would drop crypto signals on any day the labels differ.
    # Crypto eligibility is decided at mint (engine uses the crypto regime);
    # here the cadence window alone bounds the set (regime_state=None).
    # The BTC sleeve's signal is loaded even with no weight row (S_m ≤ 0 ⇒
    # weight 0 ⇒ no row): the floor below keys on it. The loaders query by
    # the keys of the weight map, so the sleeve ids ride in a LOAD-only map
    # (weight 0.0, cadence fallback 1.0 = today's signal); w_by/eff_by and
    # the sized set are unchanged.
    sleeve_ids = set(bench_ids or ()) & crypto_ids_all
    active = []
    if w_by or sleeve_ids:
        _kw = dict(strategy_ids=crypto_ids_all, tradable_classes=('crypto',))
        w_load = dict(w_by)
        for _sid in sleeve_ids:
            w_load.setdefault(_sid, 0.0)
        if _eod_signal_register_lane():
            active = _load_approved_carried_signals(w_load, cad_by, regime_state=None, **_kw)
        else:
            active = _load_active_window_signals(None, w_load, cad_by, **_kw)
    active = [s for s in (active or [])
              if not ((s.get('signal_params') or {}).get('option_spec'))]
    sleeve_acting = any(s.get('strategy_id') in sleeve_ids and s.get('ticker') == BTC_TICKER
                        and _dir_to_int(s.get('direction')) > 0 for s in active)
    res['sleeve_acting'] = sleeve_acting
    # Keep the sleeve's own BTC row aside: with no weight row it is dropped by
    # the `in w_by` filter below (so it never reaches naive_w / S_adj / acting
    # counts), but a floored BTC order must still carry its attribution and
    # its own buy-and-hold bracket (attached after hold-flat, below).
    sleeve_sig = next((s for s in active
                       if s.get('strategy_id') in sleeve_ids and s.get('ticker') == BTC_TICKER
                       and _dir_to_int(s.get('direction')) > 0), None)
    active = [s for s in active if s.get('strategy_id') in w_by]
    stables = _ps.stable_tickers()
    res['active'] = [s for s in active if s.get('ticker') not in stables]

    _stop_norm = _ortho_enabled('OPENCLAW_STRATEGY_CADENCE_STOP_NORM')
    if _stop_norm:
        from execution import bracket_stacking as _bs
    meta = defaultdict(lambda: {'strategies': [], 'directions': [], 'brackets': []})
    naive_w = defaultdict(float)
    for s in active:
        sid, tkr = s.get('strategy_id'), s.get('ticker')
        d = _dir_to_int(s.get('direction'))
        if not tkr or d == 0:
            continue
        naive_w[tkr] += eff_by[sid] * d
        meta[tkr]['strategies'].append(sid)
        meta[tkr]['directions'].append(d)
        _e, _st, _t1, _t2 = s.get('entry_price'), s.get('stop_loss'), s.get('target_1'), s.get('target_2')
        if _stop_norm:
            _st, _t1, _t2 = _bs.daily_normalized_levels(_e, _st, _t1, _t2, cad_by.get(sid, 1.0))
        meta[tkr]['brackets'].append({'sid': sid, 'direction': d, 'weight': w_by[sid],
                                      'entry': _e, 'stop': _st, 't1': _t1, 't2': _t2})
    # Stablecoins are never conviction names (controller ruling): dropped per
    # TICKER before S_adj / hurdle / caps; stable_excluded counts tickers.
    meta, n_stable = _ps.drop_stables(meta, stables)
    naive_w = {t: v for t, v in naive_w.items() if t in meta}
    s_m = None
    dropped: list = []
    before_usd: dict = {}
    targets: dict = {}
    shaved = 0.0
    shortfall = None
    hold = False
    n_held = 0
    n_short = 0
    btc_clamped = 0.0
    bench_cr: set = set()
    gate_net: dict = {}
    pool = 0.0
    floor_usd = 0.0
    own_w = None                      # BTC own weight when the floor injected; None = not injected
    floor_target_usd = None           # exact-dollar floor for the BTC leg (how='floor', non-degenerate)
    hurdle_applied = False
    liq_cr = float((crypto_params or {}).get('liquidity_param', 1.0))

    def _load_s_m():
        # Crypto comparator (None ⇒ no hurdle, fail-open like the SPY path).
        # 2026-12-01 ruling: the crypto ACTIVATION BENCH (S_beta_btc's in-regime
        # backtest Sharpe); no forward-S_m fallback (None ⇒ no hurdle + ERROR).
        try:
            v, src = _bsz.sizing_comparator(crypto_regime_state, date.today(),
                                            instrument_class='crypto', benchmark='BTC-USD')
            if v is not None:
                logger.info('crypto_sizing: comparator[%s]=%.3f src=%s', crypto_regime_state, v, src)
            return v
        except Exception as e:  # noqa: BLE001
            logger.warning('crypto_sizing: comparator failed (%s); no hurdle', e)
            return None

    if meta or sleeve_acting:
        w: dict = {}
        if meta:
            try:
                from execution import strategy_similarity as _ss
                groups = _ss.load_groups(crypto_regime_state)
            except Exception as e:  # noqa: BLE001
                logger.warning('crypto_sizing: load_groups failed (%s)', e)
                groups = None
            _sim = (groups or {}).get('matrix') or {}
            from execution import orthogonalization as _ogtf
            _twf_on = trade_weight_factor_enabled()
            _anchor = _load_trade_factor_anchor() if _twf_on else None
            _f = {sid: (_ogtf.trade_weight_factor(n_by.get(sid), anchor=_anchor) if _twf_on else 1.0)
                  for sid in w_by}
            _gamma = _tangency_gamma_for_cycle(groups) if _tangency_sadj_enabled() else None
            gate_net, size_adj, _, _ = _corr_adjusted_maps(
                meta, {s: w * _f[s] for s, w in w_by.items()},
                {s: w * _f.get(s, 1.0) for s, w in eff_by.items()}, _sim, gamma=_gamma, diag={})
            net_sign = _net_signs(gate_net, dict(naive_w))
            acting = _acting_counts(meta, net_sign)
            bench_cr = _bsl.benchmark_tickers(meta, bench_ids, net_sign=net_sign)
            w = dict(size_adj)
            min_acting = _resolve_min_acting_strategies(crypto_params)
            if min_acting > MIN_ACTING_STRATEGIES_LO:
                for t in [t for t in w if acting.get(t, 0) < min_acting and t not in bench_cr]:
                    w.pop(t, None)
        s_m = _load_s_m()
        # A sleeve with no weight row (S_m <= 0, or S_m None on a cache miss)
        # leaves bench_cr empty, so alts skip rule C here. A no-op: the hurdle
        # is max(S_m, 0) = 0 for S_m <= 0, and S_m None means no hurdle anyway.
        hurdle_applied = bool(bench_cr) and s_m is not None
        if hurdle_applied:
            hurdled, dropped = _bsz.apply_benchmark_hurdle(w, s_m, bench_cr, floor_zero=True)
            if _bsz.crypto_beta_budget_enabled():
                hurdled, pool = _bsz.apply_beta_budget(w, hurdled, max(float(s_m), 0.0), bench_cr)
            w = hurdled
        # BTC sleeve floor: inject the weight that lands the post-normaliser
        # BTC dollars at frac·NAV (S_m-independent; never lowers own conviction).
        if sleeve_acting:
            frac = _bsz.benchmark_min_nav_frac(instrument_class='crypto')
            w_btc = float(w.get(BTC_TICKER, 0.0))
            other = sum(abs(v) for t, v in w.items() if t != BTC_TICKER)
            # k = λ·liq_eq: the floor is a beta allocation and takes the EQUITY scale
            # below, so equity gives up exactly frac·NAV in every crypto regime.
            w_new, how = _ps.floor_weight(w_btc, frac, eq_gross=eq_gross, cr_gross_other=other,
                                          lam_global=lam_global, liq_floor=liq_eq, liq_own=liq_cr)
            if how in ('floor', 'unit'):
                w[BTC_TICKER] = w_new
                own_w = max(w_btc, 0.0)   # net-short alpha BTC is not own conviction
                degenerate = lam_global * min(1.0, max(0.0, liq_eq)) <= frac
                # exact dollar floor (continuous with the 'own' branch); degenerate
                # and 'unit' keep w·scale_eq (the caller's clamp bounds them)
                floor_target_usd = frac * nav if (how == 'floor' and not degenerate) else None
                logger.info('crypto_sizing.floor: how=%s frac=%.3f w_btc %.4f -> %.4f',
                            how, frac, w_btc, w_new)
                if how == 'floor' and degenerate:
                    logger.warning('crypto_sizing.floor: degenerate (lambda*liq <= frac); '
                                   'using half-book weight')
        w = {t: v for t, v in w.items() if v}
        res['gross_w'] = sum(abs(v) for v in w.values())
        if w:
            scale_eq, scale_cr = _ps.pooled_scales(eq_gross=eq_gross, cr_gross=res['gross_w'],
                                                   lam_global=lam_global, liq_eq=liq_eq,
                                                   liq_cr=liq_cr, nav=nav)
            targets = {t: v * scale_cr for t, v in w.items()}
            if own_w is not None:
                # floored BTC leg at the equity scale (beta allocation, undiscounted
                # by the crypto regime); own conviction above the floor stays on scale_cr
                targets[BTC_TICKER] = (floor_target_usd if floor_target_usd is not None
                                       else w[BTC_TICKER] * scale_eq)
                floor_usd = max(0.0, targets.get(BTC_TICKER, 0.0) - own_w * scale_cr)
            for t in _dust_tickers(targets, DUST_FLOOR_USD):
                targets.pop(t, None)
            before_usd = dict(targets)
            exempt = bench_cr if hurdle_applied else set()
            # the injected floor is exempt from the per-ticker and cluster caps
            # (the BTC D-4' clamp, gross cap, funding and hold-flat still bind)
            cap_exempt = set(exempt) | ({BTC_TICKER} if own_w is not None else set())
            if os.environ.get('OPENCLAW_EOD_RECONCILE') == '1' or os.environ.get('OPENCLAW_INTRADAY_REDEPLOY') == '1':
                for t, usd in list(targets.items()):
                    gs = gate_net.get(t)
                    if t in cap_exempt or gs is None:
                        continue
                    cap = PER_TICKER_CAP_SHARPE_FRAC * (abs(gs) + 1.0) * lam_global * nav
                    if abs(usd) > cap:
                        targets[t] = math.copysign(cap, usd)
            targets = _apply_asset_corr_cap(targets, gate_net, nav, lam=lam_global, exclude=cap_exempt)
            targets = _apply_benchmark_corr_removal(targets, exempt, nav)
            # BTC 25 % NAV cap BY TICKER (final-review ruling): BTC-USD is
            # clamped whenever it carries a crypto target, sleeve-qualified or
            # not; the S_m hurdle alone stays sleeve-dependent.
            max_btc = _bsz.benchmark_max_nav_frac(instrument_class='crypto') * nav
            for t in set(bench_cr) | ({BTC_TICKER} & set(targets)):
                usd = targets.get(t)
                if usd is not None and abs(usd) > max_btc:
                    btc_clamped += abs(usd) - max_btc
                    targets[t] = math.copysign(max_btc, usd)
            targets, n_short = _ps.clamp_long_only(targets)
            targets, shaved = _ps.crypto_gross_cap(
                targets, nav, _bsz.crypto_gross_max_nav_frac(),
                protect={BTC_TICKER} if sleeve_acting else None)
            _nmbp = (account_state or {}).get('non_marginable_buying_power')
            targets, shortfall = _ps.funding_pass(
                targets, _nmbp, current=_crypto_held_usd() if _nmbp is not None else None)
            if shortfall is None:
                logger.info('crypto_sizing.funding_bind=unknown (non_marginable_buying_power absent)')
            elif shortfall > 0:
                logger.warning('crypto_sizing.funding_bind=%.0f (crypto scaled pro-rata to nmbp)', shortfall)
        else:
            res['empty_reason'] = 'gated' if meta else 'no_signals'
    else:
        res['empty_reason'] = 'no_signals'
    try:
        hs = _load_crypto_hold_state()
    except Exception as e:  # noqa: BLE001
        logger.warning('crypto_sizing: hold-state read failed (%s); not held', e)
        hs = {}
    hold = bool((hs or {}).get('sleeve'))
    targets, n_held = _ps.apply_hold_flat(targets, hs)
    # 2026-12-02 operator ruling: BTC is BOUND TO ITS CONVICTION. The sleeve's
    # BTC signal is live (sleeve_acting) yet nothing sized BTC — the sleeve's
    # in-regime bench is ≤ 0 (no weight row), the hurdle zeroed it, or caps
    # removed it ⇒ a HELD BTC position has no conviction behind it and is
    # CLOSED by the emission tail's orphan pass (never HELD on the old I1
    # rule). HOLD remains for a failed block (the wrapper returns None), the
    # breaker's hold-flat, and TRUE data absence: no sleeve signal in the
    # window while the sleeve's in-regime bench is positive or unresolvable
    # (the sleeve WOULD size BTC if its row were there).
    # 2026-12-07 follow-up: the sleeve's row is minted once a trading day at
    # the 15:00 ET signals step, so the 24/7 crypto lane finds NO live sleeve
    # signal on weekends and before 20:00Z — the 12-06 06:00Z CRISIS→HIGH_VOL
    # flip left BTC HELD ~1.5 days with bench −0.49 until the 12-07 15:00 ET
    # cycle closed it. A REGISTERED always-on sleeve whose in-regime bench is
    # ≤ 0 has zero conviction whether or not today's row exists ⇒ resolve the
    # comparator for a held BTC and close.
    zero_conv: set = set()
    if (sleeve_acting or sleeve_ids) and not hold and n_held == 0 \
            and float(targets.get(BTC_TICKER) or 0.0) == 0.0:
        try:
            _held_btc = float((_crypto_held_usd() or {}).get(BTC_TICKER) or 0.0)
        except Exception as e:  # noqa: BLE001
            logger.warning('crypto_sizing: held-crypto read failed (%s); BTC not zero-targeted', e)
            _held_btc = 0.0
        if abs(_held_btc) > 0:
            if sleeve_acting:
                no_conviction = True
            else:
                if s_m is None:
                    s_m = _load_s_m()
                no_conviction = s_m is not None and s_m <= 0.0
            if no_conviction:
                zero_conv = {BTC_TICKER}
                logger.warning('crypto_sizing: %s held (%.0f) with NO conviction in %s (bench=%s%s) — '
                               'bound to conviction ⇒ target 0 (close)', BTC_TICKER, _held_btc,
                               crypto_regime_state, _ps._fmt_s_m(s_m),
                               '' if sleeve_acting else ', no live sleeve row')
            else:
                logger.info('crypto_sizing: %s held (%.0f) with no live sleeve row and bench=%s in %s — '
                            'HELD (data absence: the sleeve would size it)', BTC_TICKER, _held_btc,
                            _ps._fmt_s_m(s_m), crypto_regime_state)
    res['zero_conviction'] = zero_conv
    # The acting sleeve attributes its BTC target and supplies its own bracket
    # (the -40 % / +400 % buy-and-hold stop, never an alpha's 2xATR), even
    # when it has no weight row (meta built from w_by only). Attached here,
    # after S_adj / acting counts / hurdle / caps / the line, so none of those
    # see it; weight 0.0 keeps it out of any max-weight bracket pick.
    sleeve_btc = set()
    if sleeve_sig is not None and float(targets.get(BTC_TICKER) or 0.0) > 0:
        _sid = sleeve_sig['strategy_id']
        m = meta.setdefault(BTC_TICKER, {'strategies': [], 'directions': [], 'brackets': []})
        if _sid not in m['strategies']:
            _e, _st = sleeve_sig.get('entry_price'), sleeve_sig.get('stop_loss')
            _t1, _t2 = sleeve_sig.get('target_1'), sleeve_sig.get('target_2')
            if _stop_norm:
                _st, _t1, _t2 = _bs.daily_normalized_levels(_e, _st, _t1, _t2, cad_by.get(_sid, 1.0))
            m['strategies'].append(_sid)
            m['directions'].append(1)
            m['brackets'].append({'sid': _sid, 'direction': 1, 'weight': 0.0,
                                  'entry': _e, 'stop': _st, 't1': _t1, 't2': _t2})
        sleeve_btc = {BTC_TICKER}
    res['targets'] = targets
    res['ticker_meta'] = {t: m for t, m in meta.items() if t in targets}
    res['gate_net_sharpe'] = {t: v for t, v in gate_net.items() if t in targets}
    # emission-only: bench_cr itself (hurdle, corr-removal exemption, line) is unchanged
    res['bench_tkrs'] = set(bench_cr) | sleeve_btc
    res['bench_ids'] = set(bench_ids or ())
    res['eff_by'] = dict(eff_by)
    res['line'] = _ps.shadow_line(
        crypto_regime_state, s_m, before_usd, targets, dropped, bench_cr, lam_global * nav,
        gross_cap_shaved=shaved, funding_shortfall=shortfall, hold_flat=hold, mode=mode,
        nav=nav, stable_excluded=n_stable, hold_zeroed=n_held, short_clamped=n_short,
        eq_scale_ratio=(eq_gross / (eq_gross + res['gross_w'])) if eq_gross > 0 else None,
        btc_clamped_usd=btc_clamped, floor_usd=floor_usd, pool=pool)
    if zero_conv:
        res['line'] += ' zero_conviction=%s' % sorted(zero_conv)
    res['floor_usd'] = floor_usd
    res['pool'] = pool
    logger.info(res['line'])
    if os.environ.get('OPENCLAW_INTRADAY_REDEPLOY') != '1':
        _post_crypto_sizing_line(res['line'])
    _write_crypto_sizing_last_line(res['line'])
    return res


def _crypto_book(crypto_regime_state, crypto_params, *, nav, lam_global, eq_gross,
                 liq_eq, account_state):
    """Fail-open wrapper: any error ⇒ None (equity path untouched, logged)."""
    try:
        from execution import benchmark_sleeve as _bsl
        return _crypto_pooled_block(
            crypto_regime_state=crypto_regime_state, crypto_params=crypto_params, nav=nav,
            lam_global=lam_global, eq_gross=eq_gross, liq_eq=liq_eq,
            account_state=account_state, bench_ids=_bsl.load_benchmark_sleeve_ids(),
            classes=_strategy_classes(),
            mode='apply' if pooled_sizing_enabled() else 'shadow')
    except Exception as e:  # noqa: BLE001
        logger.warning('crypto_sizing: block failed (%s: %s); crypto skipped this cycle',
                       type(e).__name__, e)
        return None


def _log_crypto_held(reason: str) -> None:
    logger.warning('crypto_sizing: block unavailable (reason=%s) — crypto HELD', reason)


def _crypto_only_orders(cb, flatten_orders, *, crypto_regime_state,
                        nav, confirmer, ortho_groups, account_state):
    """APPLY mode, equity book empty: emit the crypto sub-book against the
    CRYPTO-ONLY broker book (held equities stay on HOLD unless the equity
    flatten already produced their closes in `flatten_orders`)."""
    out = list(flatten_orders or [])
    if cb is None:
        _log_crypto_held('block_failed')
        return out
    rows = cb['rows']
    w = {r['strategy_id']: float(r['daily_weight']) for r in rows}
    sh = {r['strategy_id']: float(r['effective_sharpe']) for r in rows}
    eff = dict(cb['eff_by']) or w
    if cb['targets']:
        broker = _filter_broker_by_class(_load_broker_positions_usd(), 'crypto')
        # defaultdict: a target without a meta entry must never KeyError the
        # trade step (it emits unattributed rather than failing the cycle)
        from collections import defaultdict
        meta = defaultdict(lambda: {'strategies': [], 'directions': [], 'brackets': []})
        meta.update(cb['ticker_meta'])
        out += _emit_orders_from_targets(
            dict(cb['targets']), meta, nav, confirmer, ortho_groups,
            sh, eff, [], w, 0.0, account_state, broker=broker,
            gate_net_sharpe=cb['gate_net_sharpe'], bench_ids=cb['bench_ids'], bench_tkrs=cb['bench_tkrs'])
    else:
        fl = None
        if cb['empty_reason'] == 'gated':
            # Healthy crypto set fully gated ⇒ per-class flatten (its own floor +
            # kill-switch checks); a data-absent crypto day HOLDs.
            fl = _maybe_flatten_zero_conviction(
                cb['active'], crypto_regime_state, {}, nav, confirmer, ortho_groups,
                sh, eff, w, account_state, [], instrument_class='crypto')
        if fl:
            out += fl
        elif cb.get('zero_conviction'):
            out += _close_zero_conviction_crypto(cb, nav, confirmer, ortho_groups, sh, eff, w,
                                                 account_state)
    return out


def _close_zero_conviction_crypto(cb, nav, confirmer, ortho_groups, sh, eff, w, account_state):
    """2026-12-02 ruling (BTC bound to its conviction): the block produced no
    crypto targets but flagged held crypto positions with a live signal and no
    conviction (cb['zero_conviction']) — emit their closes through the ONE
    emission tail (orphan pass over a broker book restricted to those tickers ⇒
    `__close_orphan__`, tier-0, dedup-safe in the same-day lane)."""
    from collections import defaultdict
    broker = _filter_broker_by_class(_load_broker_positions_usd(), 'crypto')
    broker = {t: v for t, v in broker.items() if t in cb['zero_conviction'] and v}
    if not broker:
        return []
    logger.warning('crypto_sizing: closing %d crypto position(s) with no conviction: %s',
                   len(broker), sorted(broker))
    meta = defaultdict(lambda: {'strategies': [], 'directions': [], 'brackets': []})
    return _emit_orders_from_targets(
        {}, meta, nav, confirmer, ortho_groups, sh, eff, [], w, 0.0, account_state,
        broker=broker, gate_net_sharpe={}, bench_ids=cb['bench_ids'], bench_tkrs=cb['bench_tkrs'])


def _crypto_alone_orders(account_state, params, confirmer, crypto_regime_state, crypto_params,
                         regime_state=None):
    """Equity produced nothing this cycle (no weights / no approved or handoff
    equity signals): the crypto book still runs — crypto fills unused NAV on
    equity risk-off days (fix round 1). Shadow ⇒ the line only, return [] (the
    equity early-return value, unchanged); apply ⇒ crypto orders against the
    crypto-only broker book (equities HELD)."""
    nav = float(account_state.get('equity') or 100_000.0)
    liq = float(params.get('liquidity_param', 1.0)) if params else 1.0
    cb = _crypto_book_from_equity(crypto_regime_state, crypto_params, nav=nav, lam_global=_load_lambda(),
                                  eq_gross=0.0, liq_eq=liq, account_state=account_state,
                                  regime_state=regime_state, n_tickers=0)
    if not pooled_sizing_enabled():
        return []
    if cb is None:
        _log_crypto_held('block_failed')
        return []
    return _crypto_only_orders(cb, [], crypto_regime_state=crypto_regime_state, nav=nav,
                               confirmer=confirmer, ortho_groups=None,
                               account_state=account_state)


def _emit_pooled(cb, target_usd, ticker_meta, nav, confirmer, ortho_groups,
                 sharpe_by_strat, eff_weight_by_strat, opt_active, weight_by_strat, scale,
                 account_state, broker, gate_net_sharpe, bench_ids, bench_tkrs, *,
                 crypto_regime_state):
    """APPLY mode emission of the pooled book: equity + crypto targets through
    the one emission tail. Crypto ids take their crypto-regime weight rows
    (pooled_sizing.merge_weights) for brackets/attribution. No crypto target
    this cycle ⇒ crypto positions are HELD (dropped from the broker book the
    tail nets against) unless the per-class crypto flatten fires.
    (The equity beta-budget shed alert stays on the non-pooled path; the budget
    is OFF in production.)"""
    from execution import pooled_sizing as _ps
    merged = _ps.merge_weights(
        [{'strategy_id': s, 'daily_weight': weight_by_strat[s],
          'effective_sharpe': sharpe_by_strat.get(s, 0.0)} for s in weight_by_strat],
        cb['rows'], cb['crypto_ids'])
    w = {r['strategy_id']: float(r['daily_weight']) for r in merged}
    sh = {r['strategy_id']: float(r['effective_sharpe']) for r in merged}
    eff = dict(eff_weight_by_strat)
    eff.update(cb['eff_by'])          # size-scalar-adjusted, exactly what sized the crypto book
    tgt = dict(target_usd)
    meta = ticker_meta
    extra: list = []
    if cb['targets']:
        tgt.update(cb['targets'])
        for t, m in cb['ticker_meta'].items():
            meta[t] = m
    else:
        broker = _filter_broker_by_class(
            broker if broker is not None else _load_broker_positions_usd(), 'equity')
        extra = _crypto_only_orders(cb, [], crypto_regime_state=crypto_regime_state, nav=nav,
                                    confirmer=confirmer, ortho_groups=ortho_groups,
                                    account_state=account_state)
    gns = dict(gate_net_sharpe)
    gns.update(cb['gate_net_sharpe'])
    return _emit_orders_from_targets(
        tgt, meta, nav, confirmer, ortho_groups, sh, eff, opt_active, w, scale,
        account_state, broker=broker, gate_net_sharpe=gns,
        bench_ids=set(bench_ids or ()) | cb['bench_ids'],
        bench_tkrs=set(bench_tkrs or ()) | cb['bench_tkrs']) + extra


def _sharpe_cadence_path(signals, account_state, regime_state, params, confirmer,
                         crypto_regime_state: str | None = None,
                         crypto_params: dict | None = None):
    """Sharpe × cadence × direction sizer with cadence-window aggregation
    AND broker-position netting.

    Steps:
      1. Pull per-(strategy, regime) daily_weight from
         strategy_weights_by_regime (load_current).
      2. Pull every still-relevant open signal from the DB (any open
         signal whose age is within its strategy's cadence_days). Latest
         signal per (strategy, ticker) wins.
      3. For each ticker, sum daily_weight × direction → ticker_weight.
      4. Normalize so Σ |target_usd| = λ × NAV exactly. No per-ticker
         caps and no minimum-notional floor — high-conviction tickers
         (multi-strategy agreement) receive proportional allocation.
      5. **Rebalance step**: read broker positions; the order_delta for
         each ticker = target_usd − current_position_usd. Tickers held
         but no longer signalled → emit close orders. This keeps daily
         PV consumption = λ × NAV instead of stacking.
      6. TradeJohn keep|cancel on the surviving deltas.
      7. Emit orders in the sized-handoff payload shape.

    The `signals` parameter (today's emissions) is now ignored in favour
    of the DB query — anything emitted today is already persisted to
    execution_signals by the signals step earlier in the pipeline.

    Crypto engine Phase 3 (spec §5.3a): crypto_regime_state None ⇒ the whole
    crypto block is skipped (sizing exactly as before). Given ⇒ the crypto
    sub-book is computed by _crypto_book on its own regime/params/S_m and
    logged as `crypto_sizing.{shadow|apply}[…]`; it joins target_usd (one
    λ·NAV normaliser) ONLY when OPENCLAW_CRYPTO_POOLED_SIZING=1. With the flag
    unset nothing the equity path reads or emits is touched.
    """
    from execution import strategy_weights as _sw
    _crypto_on = crypto_regime_state is not None
    _pooled = _crypto_on and pooled_sizing_enabled()

    nav = float(account_state.get('equity') or 100_000.0)

    def _crypto_alone():
        return _crypto_alone_orders(account_state, params, confirmer,
                                    crypto_regime_state, crypto_params, regime_state=regime_state)

    rows = _sw.load_current(regime_state)
    if not rows:
        logger.info('regime_blended_sizer.sharpe_cadence: no current weights for %s', regime_state)
        if _crypto_on:
            return _crypto_alone()
        return []
    weight_by_strat   = {r['strategy_id']: float(r['daily_weight']) for r in rows}
    sharpe_by_strat   = {r['strategy_id']: float(r['effective_sharpe']) for r in rows}
    cadence_by_strat  = {r['strategy_id']: float(r['cadence_days']) for r in rows}
    # Per-regime backtest trade count for the trade-count weight factor (replaced
    # the √(ln N) breadth factor 2026-07-16). None/missing → passed through as-is;
    # trade_weight_factor maps it to a NEUTRAL 1.0 (never zeroes the weight).
    trade_count_by_strat = {r['strategy_id']: r.get('bt_n') for r in rows}
    # size_scalar wiring (default-OFF). Approved per-(strategy,regime) scalars
    # (raw; missing → 1.0) multiply daily_weight = the ALLOCATION term only;
    # the cum-sharpe gate (sharpe_by_strat) + fold representative stay raw.
    # The bracket-leader pick also stays on raw conviction.
    _size_scalar_on = os.environ.get('OPENCLAW_STRATEGY_SIZE_SCALAR') == '1'
    _cadence_stop_norm_on = _ortho_enabled('OPENCLAW_STRATEGY_CADENCE_STOP_NORM')
    if _cadence_stop_norm_on:
        from execution import bracket_stacking as _bs
    try:
        from execution import regime_param_resolver as _rpr
        # Always load (raw): the ON path applies them; the OFF path logs a shadow diff.
        _size_scalars = _rpr.size_scalars_for_regime(regime_state)
    except Exception as e:
        logger.warning('size_scalar: load failed (%s); treating all as 1.0', e)
        _size_scalars = {}
    eff_weight_by_strat = _apply_size_scalars(weight_by_strat, _size_scalars, _size_scalar_on)
    # Trade-count weight factor — DEFAULT-OFF as of spec D3 (2026-08-29); set
    # OPENCLAW_TRADE_WEIGHT_FACTOR=1 to restore it (trade_weight_factor_enabled()).
    # History: introduced DEFAULT-ON by operator directive 2026-07-16, REPLACING
    # the regime-independent √(ln N_universe) breadth factor. When enabled,
    # √(ln n / ln anchor) upweights strategies whose per-regime Sharpe rests on more
    # backtest trades (realized breadth + estimation confidence). Applied ONLY inside
    # the corr cum-Sharpe calc below (both gate + sizing weights), NOT to the global
    # weight_by_strat/eff_weight_by_strat — FOLD + bracket-leader stay on raw
    # conviction (mirrors the breadth factor's old scope). n per (strategy,regime)
    # comes from strategy_weights_by_regime.bt_n (loaded above); missing → 1.0.
    # Anchor is dashboard-tunable (pipeline_config, default ≈ median regime count);
    # it is the scale knob paired with a conviction-floor recheck — it only matters
    # when the flag is on.
    _trade_factor_anchor = _load_trade_factor_anchor()
    # Effective leverage = global λ × per-regime liquidity_param.
    # liquidity_param is a per-regime DAMPENER (∈ [0, 1.0]); paired with
    # lam_global ∈ [0.10, 2.00] this guarantees effective lam ≤ 2.0 (Reg T
    # overnight rule, 50% initial margin). The 1.0 cap matches the DB CHECK
    # constraint on regime_sizer_params.liquidity_param so a misconfigured
    # row can't slip past the sizer. Historically sharpe_cadence skipped
    # liquidity_param entirely; operator added it 2026-05-16 so per-regime
    # target gross matches the documented intent (TRANSITIONING 1.5×, etc.).
    lam_global   = _load_lambda()   # ONE λ for every lane (operator ruling 2026-08-12)
    liq_regime   = float(params.get('liquidity_param', 1.0)) if params else 1.0
    lam = lam_global * max(0.0, min(1.0, liq_regime))

    # Signal loading: EOD mode loads the APPROVED carried set (SP-6 Phase A),
    # now aggregated across each strategy's CADENCE WINDOW rather than
    # today-only (operator directive 2026-07-25) so low-cadence sleeves persist
    # and accumulate into the overlap. Still APPROVED-only — see the invariants
    # in _load_approved_carried_signals. Gate OFF is the legacy
    # _load_active_window_signals call, unchanged.
    #
    # 2026-07-31: these three branches used to be spelled
    # `OPENCLAW_EOD_RECONCILE == '1'` — the exact conflation d573e45 (2026-07-29)
    # fixed in regime_blended_sizer_live.py but never propagated HERE. The
    # wrapper's own comment predicted the failure verbatim: "Keying off
    # OPENCLAW_EOD_RECONCILE here would send the same-day chain down the
    # self-load branch and size an EMPTY carried set against a live book."
    # That is precisely what happened. MEASURED 2026-07-31:
    #   • the same-day 15:00 chain writes execution_signals as COMPUTED, and
    #     NOTHING in same-day mode ever writes APPROVED — premarket_gate is the
    #     only APPROVED writer and in protect mode it scores the BOOK ("the
    #     signal register is empty every morning in this mode"), ic_gate is
    #     default-OFF;
    #   • so this branch self-loaded a set the lane never writes and returned []
    #     every day, surviving only on the decaying 07-27 EOD-era approval
    #     inventory: 121 in-window on 07-30 -> 6 on 07-31 -> ~1 next;
    #   • 0 orders => no <date>_sized.json => the 15:55 executor aborts. No
    #     alpaca_submissions rows at all for 07-30 or 07-31.
    # In EOD mode BOTH flags are 1, so that lane is byte-identical.
    if _eod_signal_register_lane():
        active = _load_approved_carried_signals(weight_by_strat, cadence_by_strat,
                                                regime_state=regime_state)
    else:
        # Fix A: aggregate across cadence-window, not today-only.
        active = _load_active_window_signals(regime_state, weight_by_strat, cadence_by_strat)
    if not active:
        if _eod_signal_register_lane():
            # EOD mode: an empty APPROVED set means every carried signal was
            # vetoed (or none were computed). Do NOT fall back to the handoff
            # signals — those may contain COMPUTED/legacy rows the pre-market
            # gate deliberately rejected. Zero orders here is correct; the
            # run_reconcile step (Task 8b) handles the flatten path when
            # appropriate.
            logger.info('regime_blended_sizer.sharpe_cadence: EOD mode — no APPROVED carried signals; '
                        'zero orders (flatten handled by run_reconcile if needed)')
            if _crypto_on:
                return _crypto_alone()
            return []
        # Legacy fallback: use today's `signals` parameter (e.g. force_all day-1
        # of regime, before signals are persisted)
        active = signals or []
        logger.info('regime_blended_sizer.sharpe_cadence: active-window empty, using today\'s signals (%d)', len(active))
    else:
        if _eod_signal_register_lane():
            logger.info('regime_blended_sizer.sharpe_cadence: EOD mode — %d APPROVED carried signals', len(active))
        else:
            logger.info('regime_blended_sizer.sharpe_cadence: %d active-window signals across all cadences', len(active))

    # SP-5.1a (G1 prong 1): partition by instrument_class at the source. Option
    # contributors (signal_params carries an option_spec) are pulled OUT of `active`
    # so the entire equity pipeline below runs UNCHANGED on the equity partition.
    # When no option signals exist (production today) opt_active is empty and this is
    # a provable no-op — `active` is identical and every equity order is byte-identical
    # (the dead SP-5.1c attribution + emission blocks have been removed accordingly).
    # Runs in BOTH legacy and EOD modes (it follows whichever loader populated `active`).
    # Deliberately BEFORE the orthogonalization fold: option signals must never
    # participate in equity strategy-similarity folding (a fold_map grouping an
    # option sid with an equity representative would otherwise silently DROP the
    # option contributor before it could reach the partition).
    opt_active = [s for s in active
                  if ((s.get('signal_params') or {}).get('option_spec'))]
    if opt_active:
        _opt_ids = {id(s) for s in opt_active}
        active = [s for s in active if id(s) not in _opt_ids]
        logger.info('regime_blended_sizer.sharpe_cadence: partitioned %d option-class '
                    'contributor(s) out of the equity book', len(opt_active))

    # Crypto engine Phase 3: with pooled sizing APPLIED the equity loaders admit
    # crypto symbols (_tradable_classes); crypto-class strategies and crypto
    # symbols are sized ONLY by the crypto block (own regime, S_m, caps), never
    # in the equity book. Flag unset ⇒ skipped (equity inputs untouched).
    if pooled_sizing_enabled():
        _cls_eq = _strategy_classes()
        _n0 = len(active)
        active = [s for s in active
                  if _cls_eq.get(s.get('strategy_id')) != 'crypto'
                  and not _is_crypto_key(s.get('ticker'))]
        if len(active) != _n0:
            logger.info('crypto_sizing: %d crypto contribution(s) moved out of the equity book',
                        _n0 - len(active))

    # Strategy similarity matrix — loaded unconditionally because the
    # corr-adjusted S_adj sizing always needs it; also consumed by the
    # FOLD / ORTHO_SHADOW / BRACKET_STACK features when their flags are on.
    # A load failure degrades the corr gate to sparse-default correlations
    # (treat pairs as ~independent), never crashes the sizer.
    _ortho_groups = None
    try:
        from execution import strategy_similarity as _ss
        _ortho_groups = _ss.load_groups(regime_state)
    except Exception as e:
        logger.warning('orthogonalization: load_groups failed (%s); proceeding without', e)
        _ortho_groups = None

    if _ortho_groups and _ortho_enabled('OPENCLAW_STRATEGY_FOLD'):
        from execution import orthogonalization as _og
        before = len(active)
        active = _og.fold_active_contributions(
            active, _ortho_groups['fold_map'], _ortho_groups['rep_map'], sharpe_by_strat)
        logger.info('orthogonalization.fold: %d -> %d contributions', before, len(active))

    # Aggregate the naive signed ticker_weight (Σ effective_weight × direction)
    # across signalling strategies. This is the pre-corr sizing basis; the corr
    # gate block below REPLACES ticker_w with the correlation-adjusted S_adj. It
    # is retained here as `live_ticker_w` for the #botjohn-log sign-flip diagnostic.
    from collections import defaultdict
    ticker_w = defaultdict(float)
    ticker_meta = defaultdict(lambda: {'strategies': [], 'directions': [], 'brackets': []})
    for s in active:
        sid = s.get('strategy_id')
        tkr = s.get('ticker')
        if not sid or not tkr or sid not in weight_by_strat:
            continue
        d = _dir_to_int(s.get('direction'))
        if d == 0:
            continue
        ticker_w[tkr] += eff_weight_by_strat[sid] * d
        ticker_meta[tkr]['strategies'].append(sid)
        ticker_meta[tkr]['directions'].append(d)
        # Direction-leader bracket pick (Phase 1 spec #6): the largest-weight
        # contribution in the *winning* direction wins. We keep every
        # (direction, weight, bracket) tuple here; final selection happens
        # after ticker_w sign is known.
        _b_entry = s.get('entry_price')
        _b_stop  = s.get('stop_loss')
        _b_t1    = s.get('target_1')
        _b_t2    = s.get('target_2')
        if _cadence_stop_norm_on:
            # Normalize each bracket gap-from-entry to a single-day equivalent
            # (÷√cadence), mirroring daily_weight = sharpe/√cadence, so corroborated
            # stops/TPs share the horizon of the daily-rebalanced book. Entry (the
            # fill anchor) is never scaled. Combine logic downstream is unchanged.
            _b_stop, _b_t1, _b_t2 = _bs.daily_normalized_levels(
                _b_entry, _b_stop, _b_t1, _b_t2, cadence_by_strat.get(sid, 1.0))
        ticker_meta[tkr]['brackets'].append({
            'sid':        sid,
            'direction':  d,
            'weight':     weight_by_strat[sid],   # raw conviction: bracket-leader by sharpe, NOT size_scalar
            'entry':      _b_entry,
            'stop':       _b_stop,
            't1':         _b_t1,
            't2':         _b_t2,
        })
        # SP-5.1a (G1 prong 1): option contributors are partitioned out of `active`
        # above, so they never reach this equity loop. The former SP-5.1c per-ticker
        # option_spec attribution block lived here; it is now dead and removed —
        # equity orders therefore NEVER carry option_spec/instrument_class by
        # construction (option orders are built by _consolidate_option_orders below).

    if not ticker_w:
        logger.info('regime_blended_sizer.sharpe_cadence: no eligible signals after weight filter')
        _warn_options_dropped_no_equity_scale(opt_active, 'no eligible equity signals after weight filter')
        if _crypto_on:
            _cb = _crypto_book_from_equity(crypto_regime_state, crypto_params, nav=nav, lam_global=lam_global,
                                           eq_gross=0.0, liq_eq=liq_regime, account_state=account_state,
                                           regime_state=regime_state, n_tickers=0)
            if _pooled:
                return _crypto_only_orders(_cb, [], crypto_regime_state=crypto_regime_state, nav=nav,
                                           confirmer=confirmer, ortho_groups=_ortho_groups,
                                           account_state=account_state)
        return []

    # Sizing quantity: the correlation-adjusted cumulative Sharpe (closed-form
    # Sharpe-weighted combination Sharpe, S_adj). S_adj drives the sizing weight
    # (ticker_w is rebuilt from it) and the per-ticker (|S|+1) cap. Ticker
    # SELECTION is the acting-strategy gate below (2026-08-22) — S_adj no longer
    # gates anything.
    _sim = (_ortho_groups or {}).get('matrix') or {}
    # Trade-count-scale the weights fed to the corr calc — DEFAULT-OFF (spec D3,
    # 2026-08-29); OPENCLAW_TRADE_WEIGHT_FACTOR=1 restores the pre-D3 (2026-07-16)
    # behaviour. Scoped here so only the corr sizing sees the √(ln n) factor when
    # enabled; FOLD/bracket stay raw either way.
    # Folding f into the weight vector makes the existing quadratic form correct
    # with NO special-casing: num = Σ f²w²d, q = Σ fᵢfⱼwᵢwⱼdᵢdⱼρ — i.e. (f∘w) in
    # the same form. A missing bt_n → factor 1.0 (neutral), never 0.
    from execution import orthogonalization as _ogtf
    _twf_on = trade_weight_factor_enabled()
    _twf = {sid: (_ogtf.trade_weight_factor(trade_count_by_strat.get(sid), anchor=_trade_factor_anchor)
                  if _twf_on else 1.0)
            for sid in set(weight_by_strat) | set(eff_weight_by_strat)}
    _cw_gate = {sid: w * _twf.get(sid, 1.0) for sid, w in weight_by_strat.items()}
    _cw_size = {sid: w * _twf.get(sid, 1.0) for sid, w in eff_weight_by_strat.items()}
    _n_tf = sum(1 for f in _twf.values() if abs(f - 1.0) > 1e-9)
    logger.info('trade_weight: %s; applied √(ln n) factor to %d/%d strategies (anchor n=%d)',
                'ON' if _twf_on else 'OFF (spec D3 2026-08-29)', _n_tf, len(_twf), _trade_factor_anchor)
    # Task P1b: resolve the tangency shrinkage gamma once for this cycle
    # (env override > LW-armed artifact gamma > TANGENCY_SHRINK_DEFAULT).
    # With OPENCLAW_TANGENCY_LW/OPENCLAW_TANGENCY_SHRINK both unset this
    # always resolves to 0.10 — byte-identical to the pre-wiring constant.
    # Gated on _tangency_sadj_enabled() (review fix, 2026-08-24): under the
    # OPENCLAW_TANGENCY_SADJ=0 legacy killswitch _corr_adjusted_maps ignores
    # gamma entirely, so resolving (and possibly logging would_use_gamma /
    # rejected-gamma) it there would be noise for a value nothing consumes.
    _gamma = _tangency_gamma_for_cycle(_ortho_groups) if _tangency_sadj_enabled() else None
    _tan_diag: dict = {}
    gate_net_sharpe, _size_adj, _nb_g, _nb_s = _corr_adjusted_maps(
        ticker_meta, _cw_gate, _cw_size, _sim, gamma=_gamma, diag=_tan_diag)
    # Conviction gate (2026-08-22): per-regime MINIMUM ACTING-STRATEGY COUNT.
    # A ticker is taken only when at least `min_acting` DISTINCT strategies
    # act on it in its net direction. Replaces the S_adj floor
    # (min_corr_cum_sharpe), which is no longer read anywhere in the sizer.
    min_acting = _resolve_min_acting_strategies(params)
    _net_sign = _net_signs(gate_net_sharpe, dict(ticker_w))
    acting_n = _acting_counts(ticker_meta, _net_sign)
    # Live diagnostics: |S_adj| distribution, acting-count distribution and the
    # names clearing the current minimum, per-ticker cap binding, and direction
    # flips of the corr sizing vs the naive pre-replacement ticker_w. The legacy
    # floor argument is pinned to 0.0 (every ticker is a "live keep" for the
    # S_adj stats; selection is reported through acting_keep). Logged AND
    # best-effort posted to #botjohn-log (daily lane only).
    try:
        _m = _corr_cumsharpe_shadow_metrics(
            gate_net_sharpe, _size_adj, gate_net_sharpe, dict(ticker_w),
            0.0, lam, nav, _nb_g, _nb_s, lam_cap=lam_global)
        _adist = {}
        for _c in acting_n.values():
            _adist[_c] = _adist.get(_c, 0) + 1
        _akeep = sum(1 for _c in acting_n.values() if _c >= min_acting)
        from execution import orthogonalization as _og_diag
        _line = ('corr_cumsharpe.live[%s]: dist=%s acting_min=%d acting_dist=%s '
                 'acting_keep=%d/%d rec_floor=%.4f cap_binds=%d gross_after_cap=%.3f '
                 'sign_flips=%s backstop=%s top_dollar_moves=%s %s' % (
                     regime_state, {k: round(v, 4) for k, v in _m['dist'].items()},
                     min_acting, dict(sorted(_adist.items())), _akeep, len(acting_n),
                     _m['rec_floor'], _m['cap_binds'], _m['gross_after_cap_frac'],
                     _m['sign_flips'], _m['backstop_fires'], _m['top_dollar_moves'],
                     _og_diag.tangency_diag_token(_tan_diag)))
        logger.info(_line)
        # Post once per daily cycle only (skip the every-5-min intraday redeploy lane
        # to avoid #botjohn-log spam); the post self-expires via pipeline_config.
        if os.environ.get('OPENCLAW_INTRADAY_REDEPLOY') != '1' and not _REDEPLOY_QUIET:
            _post_corr_cumsharpe_log(_line)
    except Exception as e:
        logger.warning('corr_cumsharpe.live diag failed (%s)', e)
    # Sizing: rebuild ticker_w from S_adj.
    ticker_w = defaultdict(float, _size_adj)
    logger.info('corr_cumsharpe: sizing rebuilt from S_adj for %d tickers '
                '(non-PSD backstop fires gate=%d size=%d)',
                len(gate_net_sharpe), _nb_g, _nb_s)

    # Benchmark (beta) sleeve tickers — spec 2026-08-29 §2.4. Read once per
    # cycle from the registry; fail-open to "no benchmark tickers" (logged in
    # the loader). Used by the acting gate below, the S_adj − S_m hurdle and
    # both caps further down.
    from execution import benchmark_sleeve as _bsl
    from execution import benchmark_sizing as _bsz
    _bench_ids = _bsl.load_benchmark_sleeve_ids()
    _bench_tkrs = _bsl.benchmark_tickers(ticker_meta, _bench_ids, net_sign=_net_sign)
    if _bench_tkrs:
        logger.info('bench_sleeve: %d benchmark ticker(s) %s from sleeves %s',
                    len(_bench_tkrs), sorted(_bench_tkrs), sorted(_bench_ids))
    # B3 (final fix wave, 2026-08-29): the per-ticker cap exemption and the
    # cluster-cap exclude= below must NOT go live before rule C itself does —
    # otherwise the promotion of S_beta_spy silently uncaps the beta sleeve
    # while the hurdle is still SHADOW. The acting-gate exemption (below) is
    # deliberately EXCLUDED from this gate (ungated, by ruling): the promoted
    # sleeve should appear, cap-bounded, ahead of the flip.
    _bench_exempt = _bench_tkrs if _bsz.bench_relative_sizing_enabled() else set()

    # Acting-strategy gate (MOVED ABOVE rule C, operator directive 2026-09-08):
    # drop tickers fewer than `min_acting` distinct strategies act on in the
    # net direction BEFORE the hurdle/beta budget run, so a gate-dropped
    # ticker neither keeps weight NOR hands its min(|S|, S_m) base to the
    # benchmark pool — λ·NAV distributes over the SURVIVORS and alpha can
    # fill the book even at min_acting > 1. (Measured 2026-09-08 pre-move:
    # 196/207 gate-dropped names fed pool=164 ⇒ SPY raw target 176% NAV,
    # clamped to 100%, alpha squeezed to $24k of the $200k budget.)
    # At the floor setting (1) the block is skipped — book byte-identical.
    # Benchmark tickers that are net-direction-qualified (spec §2.4 i) are
    # exempt (their conviction is the market's own). Deliberately UNGATED on
    # OPENCLAW_BENCH_RELATIVE_SIZING (B3 ruling, unlike the two caps below and
    # the D9 similarity rule): the promoted sleeve should appear here,
    # cap-bounded, ahead of the rule-C flip.
    if min_acting > MIN_ACTING_STRATEGIES_LO:
        gated_out = [tkr for tkr in list(ticker_w.keys())
                     if acting_n.get(tkr, 0) < min_acting and tkr not in _bench_tkrs]
        for tkr in gated_out:
            ticker_w.pop(tkr, None)
            ticker_meta.pop(tkr, None)
        if gated_out:
            logger.info('regime_blended_sizer.sharpe_cadence: dropped %d tickers below '
                        'min_acting_strategies=%d (kept=%d): %s',
                        len(gated_out), min_acting, len(ticker_w), sorted(gated_out)[:20])

    # Rule C — benchmark-relative sizing (spec 2026-08-29 §2.5). Alpha tickers
    # are sized on |S_adj| − S_m (sign preserved), benchmark tickers keep S_adj.
    # Runs on the POST-acting-gate survivor set (directive 2026-09-08): the
    # beta budget sweeps only survivors' bases.
    # SHADOW unless OPENCLAW_BENCH_RELATIVE_SIZING=1. Whole block fail-open.
    # _bench_applied_dropped defaults to 0 here (not inside the try) so the
    # name always exists for the "no tickers cleared the acting-strategy gate"
    # branch below, even if this block raises before assigning it.
    # Amendment 1: S_m is forward/entry-tagged at horizon pipeline_config.benchmark_horizon_days (default 1).
    _bench_applied_dropped = 0
    _beta_budget_applied = False
    _bench_hurdle_applied = False   # amendment 2026-10-26: the §3.4 NAV clamp keys off THIS, not the budget
    _beta_pool = 0.0            # same reason as _bench_applied_dropped: read at the emission tail
    try:
        # 2026-12-01 ruling: the comparator is the ACTIVATION BENCH (S_beta_spy's
        # in-regime backtest Sharpe — the same number eligibility is judged
        # against and the sleeve's own weight). No forward-S_m fallback: a
        # missing bench row ⇒ None ⇒ raw S_adj + an ERROR line (maintenance
        # item). Survivors are sized on the excess |S_adj| − bench.
        _s_m, _s_m_src = _bsz.sizing_comparator(regime_state, date.today(), instrument_class='equity')
        _h = None
        _before = dict(ticker_w)
        _hurdled, _bench_dropped = _bsz.apply_benchmark_hurdle(_before, _s_m, _bench_tkrs)
        # Beta budget (spec 2026-08-30 §3.1/§3.2): the conviction rule C removed
        # is redirected to the benchmark ticker(s) so Σ|w| is conserved and the
        # book degrades toward buy-and-hold SPY instead of re-normalized alpha.
        # Applies ONLY when rule C applies AND OPENCLAW_BENCH_BETA_BUDGET=1.
        _budgeted, _beta_pool = _bsz.apply_beta_budget(_before, _hurdled, _s_m, _bench_tkrs)
        _bench_on = _bsz.bench_relative_sizing_enabled()
        _budget_on = _bsz.beta_budget_enabled()
        # B1 (final fix wave, controller ruling — D5's premise is beta as the
        # base): flag ON with NO net-direction-qualified benchmark ticker this
        # cycle (sleeve silent, or net-cancelled) must NOT apply the hurdle —
        # a healthy day where every alpha sits at/below S_m would otherwise
        # empty ticker_w straight into the ARMED zero-conviction flatten with
        # no beta base to fall back on. Only apply when both the flag is ON
        # AND there is at least one qualified benchmark ticker.
        _apply_hurdle = _bench_on and bool(_bench_tkrs)
        _apply_budget = _apply_hurdle and _budget_on
        # Final fix wave (2026-08-30) #3: beta_usd_budget is PRE-cap; pass the §3.4
        # dollar cap so the line also carries the figure the book would actually
        # carry. Inside rule C's try -> the reader's own fail-open (1.0) applies
        # and a raise here still lands on "sized on raw S_adj".
        _bline = _bsz.shadow_line(regime_state, _s_m, _before, _hurdled, _bench_dropped,
                                  _bench_tkrs, lam * nav, mode='apply' if _apply_hurdle else 'shadow', h=_h,
                                  budgeted=_budgeted, beta_pool=_beta_pool,
                                  budget_mode='apply' if _apply_budget else 'shadow',
                                  beta_usd_cap=_bsz.benchmark_max_nav_frac() * nav, src=_s_m_src)
        logger.info(_bline)
        if os.environ.get('OPENCLAW_INTRADAY_REDEPLOY') != '1' and not _REDEPLOY_QUIET:
            _post_corr_cumsharpe_log(_bline)
        if _bench_on and not _bench_tkrs:
            logger.warning('bench_sizing: flag ON but no net-direction-qualified benchmark ticker '
                           'this cycle; rule C NOT applied (sized on raw S_adj) — '
                           'dropped-if-applied=%d/%d', len(_bench_dropped), len(_before))
        if _apply_hurdle:
            for _t in _bench_dropped:
                ticker_meta.pop(_t, None)
            ticker_w = defaultdict(float, _budgeted if _apply_budget else _hurdled)
            _bench_applied_dropped = len(_bench_dropped)
            _beta_budget_applied = _apply_budget
            _bench_hurdle_applied = True
            if _bench_applied_dropped and _bench_applied_dropped == len(_before) - len(_bench_tkrs):
                if _apply_budget:
                    logger.info('bench_sizing: beta budget moved the whole book to beta (pool=%.1f, dropped=%d)',
                                _beta_pool, _bench_applied_dropped)
                else:
                    # Amendment 2026-10-26 (budget OFF): the benchmark's own un-hurdled
                    # conviction is all that is left; the λ·NAV normalizer would hand it
                    # the whole gross, so the §3.4 clamp below bounds it at frac×NAV.
                    logger.info('bench_sizing: rule C dropped every alpha name (dropped=%d); benchmark %s '
                                'alone carries the book, clamped at %.2f×NAV',
                                _bench_applied_dropped, sorted(_bench_tkrs), _bsz.benchmark_max_nav_frac())
    except Exception as e:
        logger.warning('bench_sizing: failed (%s: %s); sizing on raw S_adj', type(e).__name__, e)

    # (Acting-strategy gate formerly ran HERE — moved above rule C on the
    # 2026-09-08 operator directive so gate-dropped conviction never reaches
    # the beta pool or the λ·NAV normalizer.)
    if not ticker_w:
        logger.info('regime_blended_sizer.sharpe_cadence: no tickers cleared the '
                    'acting-strategy gate (min_acting_strategies=%d) bench_dropped=%d',
                    min_acting, _bench_applied_dropped)
        # B2 (final fix wave, 2026-08-29): when rule C itself is what emptied
        # the book (as opposed to the acting-strategy gate above), say so —
        # otherwise this log + the flatten it triggers misattribute the cause.
        if _bench_applied_dropped > 0:
            logger.warning('bench_sizing: rule C emptied the book (dropped %d, bench_tickers=%s) — '
                           'zero-conviction path follows', _bench_applied_dropped, sorted(_bench_tkrs))
        # FLATTEN-ON-ZERO-CONVICTION (daily lanes only, default-OFF kill-switch). A
        # HEALTHY carried set that is FULLY rejected by the acting-strategy gate
        # means the book has no conviction behind it — go flat rather than silently
        # HOLD the inherited positions. (2026-07 incident: ~14% gross was held for 3
        # days because this early-return fired BEFORE the delta/orphan-close tail.)
        # _maybe_flatten_zero_conviction returns orphan_close orders for every held
        # position when armed, else None (→ historical HOLD). The pre-gate empty
        # check ("no eligible signals after weight filter", above) and the Case-B
        # empty-carried check are DELIBERATELY untouched — those are data-absence,
        # not conviction-rejection.
        if _crypto_on:
            _cb = _crypto_book_from_equity(crypto_regime_state, crypto_params, nav=nav, lam_global=lam_global,
                                           eq_gross=0.0, liq_eq=liq_regime, account_state=account_state,
                                           regime_state=regime_state, n_tickers=0)
        if _pooled:
            # Per-class flatten (§5.3a): equity rows only; the crypto sub-book
            # is emitted against the crypto-only broker book.
            _flatten_orders = _maybe_flatten_zero_conviction(
                active, regime_state, ticker_meta, nav, confirmer, _ortho_groups,
                sharpe_by_strat, eff_weight_by_strat, weight_by_strat, account_state,
                opt_active, instrument_class='equity')
            return _crypto_only_orders(_cb, _flatten_orders, crypto_regime_state=crypto_regime_state,
                                       nav=nav, confirmer=confirmer, ortho_groups=_ortho_groups,
                                       account_state=account_state)
        if pooled_sizing_enabled():
            # Flag ON but no crypto regime (wrapper failed open): HOLD crypto —
            # the flatten is equity-scoped. Flag unset ⇒ the call below, unchanged.
            _log_crypto_held('no_crypto_regime')
            _flatten_orders = _maybe_flatten_zero_conviction(
                active, regime_state, ticker_meta, nav, confirmer, _ortho_groups,
                sharpe_by_strat, eff_weight_by_strat, weight_by_strat, account_state,
                opt_active, instrument_class='equity')
        else:
            _flatten_orders = _maybe_flatten_zero_conviction(
                active, regime_state, ticker_meta, nav, confirmer, _ortho_groups,
                sharpe_by_strat, eff_weight_by_strat, weight_by_strat, account_state,
                opt_active)
        if _flatten_orders is not None:
            return _flatten_orders
        _warn_options_dropped_no_equity_scale(opt_active, 'no equity tickers cleared the acting-strategy gate')
        return []

    gross = sum(abs(w) for w in ticker_w.values())
    if gross <= 0:
        _warn_options_dropped_no_equity_scale(opt_active, 'equity gross is zero')
        if _crypto_on:
            _cb = _crypto_book_from_equity(crypto_regime_state, crypto_params, nav=nav, lam_global=lam_global,
                                           eq_gross=0.0, liq_eq=liq_regime, account_state=account_state,
                                           regime_state=regime_state, n_tickers=0)
            if _pooled:
                return _crypto_only_orders(_cb, [], crypto_regime_state=crypto_regime_state, nav=nav,
                                           confirmer=confirmer, ortho_groups=_ortho_groups,
                                           account_state=account_state)
        return []
    _cb = None
    if _crypto_on:
        _cb = _crypto_book_from_equity(crypto_regime_state, crypto_params, nav=nav, lam_global=lam_global,
                                       eq_gross=gross, liq_eq=liq_regime, account_state=account_state,
                                       regime_state=regime_state, n_tickers=len(ticker_w))
    scale = (lam * nav) / gross
    if _pooled and _cb is not None and _cb['gross_w'] > 0:
        # One λ·NAV normaliser over both classes (pooled_sizing.pooled_scales):
        # reduces to the line above when the crypto gross is zero.
        scale = (lam * nav) / (gross + _cb['gross_w'])

    # Pure formulation (2026-05-14): target_usd = ticker_w × (λ × NAV / Σ|ticker_w|).
    # High-conviction tickers (sum of contributing strategy weights × direction)
    # get proportionally more allocation; no per-ticker cap, no redistribute
    # pool. The operator explicitly accepts the concentration trade-off in
    # exchange for honest expression of conviction.
    target_usd: dict[str, float] = {tkr: w * scale for tkr, w in ticker_w.items()}
    # B6: QP-shadow tracking target h = post-scale PRE-cap snapshot (before dust,
    # per-ticker cap, cluster cap, bench-corr removal, SPY NAV clamp).
    try:
        _qp_h = dict(target_usd) if (_qps.qp_shadow_enabled() and not _REDEPLOY_QUIET) else None
    except Exception:  # noqa: BLE001 — shadow must never raise into sizing
        _qp_h = None

    # Hard dust floor (2026-06-08). The per-regime min-notional PARAMETER
    # (regime_sizer_params.min_signal_notional_*, $100-500, regime-varying) was
    # removed: it dropped sub-threshold tickers and RENORMALIZED the survivors,
    # concentrating into fewer/larger names and capping diversification. We keep
    # only a single fixed floor at Alpaca's ~$1 fractional minimum and do NOT
    # renormalize — dropping true dust must not push capital into larger names,
    # so every meaningful small position survives. The skip exists purely so we
    # never emit an order the broker would reject.
    for tkr in _dust_tickers(target_usd, DUST_FLOOR_USD):
        target_usd.pop(tkr, None)
        ticker_w.pop(tkr, None)
        ticker_meta.pop(tkr, None)

    # SHADOW: when the gate is OFF, log what size_scalars WOULD do to per-ticker
    # dollar targets without moving money (mirrors OPENCLAW_STRATEGY_ORTHO_SHADOW).
    if not _size_scalar_on and _size_scalars:
        try:
            survivors = {tkr: list(zip(meta['strategies'], meta['directions']))
                         for tkr, meta in ticker_meta.items()}
            diff = _scaled_target_diff(survivors, weight_by_strat, _size_scalars,
                                       target_usd,
                                       lam_nav=sum(abs(v) for v in target_usd.values()))  # normalize to the post-dust gross so the diff isolates the scalar effect, not the renorm gap
            moved = {t: round(v['delta_usd'], 2) for t, v in diff.items()
                     if abs(v['delta_usd']) >= 1.0}
            logger.info('size_scalar.shadow: %d scalars active; per-ticker Δusd=%s',
                        len(_size_scalars), dict(sorted(moved.items())))
        except Exception as e:
            logger.warning('size_scalar.shadow failed (%s)', e)

    # SP-6 per-ticker conviction cap (operator formula, 2026-06-04):
    #     cap_usd(t) = PER_TICKER_CAP_SHARPE_FRAC × (|gate_net_sharpe(t)|+1) × λ × NAV
    # Bounds the few-survivor concentration failure: Σ|target| = λ×NAV
    # renormalizes onto whatever cleared the cum-sharpe gate, so a 1-survivor
    # day would otherwise put the ENTIRE λ×NAV into one name (2026-06-03
    # diagnosis: $224.8k = 2× equity into STX; see
    # /root/sp6_phaseA_conviction_gate_diagnosis_2026-06-04.md §4). The cap
    # scales with the SAME conviction measure the gate uses (deflated when
    # OPENCLAW_STRATEGY_CORR_WEIGHT is on, raw otherwise) so high-conviction
    # names keep proportionally more headroom. Shaved capital is deliberately
    # NOT redistributed (no renorm-up — that would re-concentrate elsewhere);
    # on capped days gross simply lands below λ×NAV. The concentration the cap
    # bounds comes from the conviction weighting itself on few-survivor days
    # (the old min-notional drop+renorm that used to feed it was removed
    # 2026-06-08). Applied BEFORE the cap-exempt option hedge injection +
    # broker netting. Fires on EOD mode (OPENCLAW_EOD_RECONCILE=1) AND on
    # intraday redeploy (OPENCLAW_INTRADAY_REDEPLOY=1; W3 F2c); the cap's λ
    # is lam_global — position_sizing_lambda (ONE λ for every lane since the
    # 2026-08-12 ruling), NEVER the regime-blended lam (operator ruling
    # 2026-08-11: liquidity_param de-levers gross, not the caps). The plain
    # daily cadence path (neither flag) stays byte-identical (its multi-day
    # accumulation makes few-survivor days structurally rare).
    # Missing gate value → fail-open (target untouched).
    if os.environ.get('OPENCLAW_EOD_RECONCILE') == '1' or os.environ.get('OPENCLAW_INTRADAY_REDEPLOY') == '1':
        _capped = []
        for _tkr, _usd in list(target_usd.items()):
            if _tkr in _bench_exempt:
                continue            # spec D6: no beta cap, gated on OPENCLAW_BENCH_RELATIVE_SIZING (B3)
            _gs = gate_net_sharpe.get(_tkr)
            if _gs is None:
                continue
            # GLOBAL λ (operator ruling 2026-08-11, same as the cluster cap):
            # the per-regime liquidity_param dampener de-levers GROSS (via the
            # blended `lam` in `scale` above) but must not shrink the cap.
            # (|S|+1) — operator formula 2026-08-12; S is SIGNED (net-short
            # tickers negative) so the +1 rides the magnitude, never the sign.
            _cap = PER_TICKER_CAP_SHARPE_FRAC * (abs(_gs) + 1.0) * lam_global * nav
            if abs(_usd) > _cap:
                target_usd[_tkr] = _cap if _usd > 0 else -_cap
                _capped.append((_tkr, _usd, target_usd[_tkr]))
        if _capped:
            logger.info(
                'regime_blended_sizer.sharpe_cadence: per-ticker cap '
                '(%g·(|sharpe|+1)·λ·NAV) clamped %d ticker(s): %s',
                PER_TICKER_CAP_SHARPE_FRAC, len(_capped),
                [(t, round(o), round(n)) for t, o, n in _capped[:10]])

    # Asset-correlation cluster cap (gated, default-OFF). De-grosses correlated
    # same-direction clusters by releasing low-conviction redundancy (no renorm),
    # mirroring the per-ticker cap above but at the cluster level. Applied BEFORE
    # the cap-exempt option-hedge injection + broker netting.
    # Cap = cap_pct × λ_GLOBAL × NAV (operator ruling 2026-08-11): the GLOBAL
    # sizing lambda (position_sizing_lambda; ONE λ for every lane since
    # 2026-08-12), NOT the regime-dampened effective lam used for gross
    # scaling above — the per-regime liquidity_param is a separate de-leverage
    # control, unrelated to λ, and must not shrink the cluster cap.
    # Benchmark tickers (operator ruling 2026-12-04, pipeline_config
    # asset_corr_bench_mode): default anchor_counted — SPY stays IN the
    # clustering as a PINNED member (never trimmed; rule C / the beta share own
    # its size) and its gross is charged against its cluster's cap first, so
    # alpha names highly correlated with SPY are capped like any other
    # correlated cluster. anchor_only = pinned but not charged; excluded =
    # legacy spec 2026-08-29 D6 (SPY removed before clustering). The set is
    # _bench_exempt (not the raw _bench_tkrs, B3): gated on
    # OPENCLAW_BENCH_RELATIVE_SIZING like the per-ticker cap exemption above.
    _acc_mode = _asset_corr_bench_mode()
    if _acc_mode == 'excluded':
        target_usd = _apply_asset_corr_cap(target_usd, gate_net_sharpe, nav,
                                           lam=lam_global, exclude=_bench_exempt)
    else:
        target_usd = _apply_asset_corr_cap(target_usd, gate_net_sharpe, nav,
                                           lam=lam_global, pinned=_bench_exempt,
                                           pinned_counts=(_acc_mode == 'anchor_counted'))

    # Benchmark-correlation removal (operator directive 2026-09-04): with the
    # beta budget holding the market through SPY, an alpha name highly
    # correlated with the benchmark is redundant beta — remove it outright
    # instead of leaving it to the 20% cluster budget, which can no longer see
    # SPY (benchmark tickers are excluded from clustering, D6 above). Gated on
    # the same _bench_exempt set (empty while rule C is shadow); skipped when
    # the benchmark is premarket-vetoed or carries no target (no replacement
    # beta to hold that day). Fail-open: targets unchanged.
    target_usd = _apply_benchmark_corr_removal(target_usd, _bench_exempt, nav)

    # Benchmark NAV cap (spec 2026-08-30 §3.4, D-4; amendment 2026-10-26 D-4'):
    # the reference portfolio is UNLEVERED, so a benchmark ticker never exceeds
    # benchmark_max_nav_frac × NAV (default 1.0). Shaved, never redistributed
    # (same philosophy as the two caps above). Applies whenever rule C applied
    # this cycle — budget on OR off: with the budget off the benchmark competes
    # on its own un-hurdled conviction and still owns the whole λ·NAV gross on a
    # day every alpha name is dropped (operator directive 2026-10-26: SPY is the
    # full book when nothing else qualifies, never a levered one). Fail-open: an
    # unreadable frac falls back to 1.0 in the reader.
    if _bench_hurdle_applied:
        _max_bench = _bsz.benchmark_max_nav_frac() * nav
        for _t in _bench_tkrs:
            _usd = target_usd.get(_t)
            if _usd is not None and abs(_usd) > _max_bench:
                logger.info('bench_sizing: benchmark %s clamped %.0f -> %.0f (%.2f×NAV)',
                            _t, _usd, math.copysign(_max_bench, _usd), _max_bench / nav)
                target_usd[_t] = math.copysign(_max_bench, _usd)

    # SP-5.1b-ii: inject option delta-hedge targets ON TOP of the normalized
    # equity target_usd (post-normalization, cap-exempt). Gate default-OFF:
    # equity target_usd is byte-identical when gate is unset.
    if os.environ.get('OPENCLAW_OPTION_DELTA_HEDGE') == '1':
        import psycopg2
        with psycopg2.connect(os.environ['POSTGRES_URI']) as _hc:
            with _hc.cursor() as _hcur:
                target_usd = _inject_option_hedge_targets(_hcur, target_usd, account_state)

    # Rebalance against current broker positions. Each ticker is classified as
    # one of four emission kinds:
    #   • delta         — single order; close_only auto-detected downstream
    #                     when the delta direction has no aligned bracket.
    #   • orphan_close  — ticker held but absent from current targets;
    #                     strategy_id='__close_orphan__', tier-0 in executor.
    #   • flip_close    — current and target have OPPOSITE signs. Liquidates
    #                     the existing position fully. Tier-1 in executor.
    #                     Paired with flip_open below; flip_open must wait
    #                     for the close to fill (executor polls). Alpaca
    #                     bracket orders do not support auto-reverse so we
    #                     CANNOT submit a single oversize bracket — the
    #                     legacy delta path emitted exactly that and Alpaca
    #                     silently rejected it (or filled only the close
    #                     portion).
    #   • flip_open     — the paired new-direction open following flip_close.
    #                     Tier-2 (short) or tier-3 (long) in executor.
    # W3 F2a — signal-set-health gate: abort intraday redeploy if the active
    # signal set is abnormally thin vs a recent baseline (thin/bad-data guard).
    # `return []` here means ZERO orders → _classify_position_deltas never runs
    # → no orphan-closes computed against the broker book.  The zero-signal case
    # (active is completely empty) is already handled earlier; this gate catches
    # the partial-thin case where some signals arrive but not enough to trust.
    # Runs only when OPENCLAW_INTRADAY_REDEPLOY=1 — daily/EOD lane is untouched.
    if os.environ.get('OPENCLAW_INTRADAY_REDEPLOY') == '1':
        from execution.signal_set_health import is_signal_set_thin, recent_baseline
        _baseline = recent_baseline(_recent_active_counts(lookback=10))
        if is_signal_set_thin(len(active), _baseline, floor=SIGNAL_SET_MIN_FLOOR, frac=SIGNAL_SET_MIN_FRAC):
            logger.warning('ABORT intraday redeploy sizing: active=%d < gate(floor=%d, %.0f%%*baseline=%.1f) — leaving book intact (no orphan-close)',
                           len(active), SIGNAL_SET_MIN_FLOOR, SIGNAL_SET_MIN_FRAC*100, _baseline)
            return []

    # B6 (R5): SHADOW ONLY — the tracking-QP never routes an order; it logs one
    # [qp_shadow] line comparing its solution with the cascade. It is a hook, not
    # a pipeline step, because it needs the cascade's in-memory caps/targets.
    # h_usd=_qp_h is the post-scale PRE-cap snapshot (the QP's tracking target);
    # target_usd (positional) is the cascade's FINAL dict handed to
    # _emit_orders_from_targets, used for the gross/spy/l1_dist cascade tokens.
    # Option delta-hedge names injected after the snapshot are NOT in h, so they
    # are outside the shadow tokens (the QP and its comparison cover equity names only).
    _qp_broker = None
    if _qps.qp_shadow_enabled() and not _REDEPLOY_QUIET:
        try:
            _qp_broker = _load_broker_positions_usd()
            _net_on, _net_frac = _load_net_cap_cfg()
            # caps over the pre-cap names; names the cascade removed/zeroed
            # between snapshot and hook enter the QP with cap 0 (l1_dist counts the gap)
            _qp_base = _qp_h if _qp_h is not None else target_usd
            _qp_caps = _qps.build_caps(
                _qp_base, nav=nav, lam_global=lam_global, gate_net_sharpe=gate_net_sharpe,
                bench_tkrs=_bench_tkrs, bench_exempt=_bench_exempt,
                bench_frac=_bsz.benchmark_max_nav_frac(),
                cap_active=(os.environ.get('OPENCLAW_EOD_RECONCILE') == '1'
                            or os.environ.get('OPENCLAW_INTRADAY_REDEPLOY') == '1'),
                bench_clamp=bool(_bench_hurdle_applied))  # cascade clamps SPY whenever rule C applied (D-4')
            for _t in _qp_base:
                if not target_usd.get(_t):
                    _qp_caps[_t] = 0.0
            _qps.run_qp_shadow(
                target_usd, _qp_broker, nav=nav, lam_nav=lam * nav,
                caps=_qp_caps,
                bench_tkrs=_bench_tkrs, net_frac=_net_frac if _net_on else None,
                tau=_qps.resolve_tau(), h_usd=_qp_h)
        except Exception as _e:          # shadow must never break sizing
            try:
                _qps.emit_status(f'error:{type(_e).__name__}')
            except Exception:  # noqa: BLE001
                pass

    if pooled_sizing_enabled() and _cb is None:
        # I1 (review round 2): flag ON with no crypto book (block raised, or no
        # crypto regime) ⇒ HOLD crypto: net the tail against the EQUITY-only
        # broker book so the pooled orphan pass cannot close held crypto.
        _log_crypto_held('block_failed' if _crypto_on else 'no_crypto_regime')
        _qp_broker = _filter_broker_by_class(
            _qp_broker if _qp_broker is not None else _load_broker_positions_usd(), 'equity')
    if _pooled and _cb is not None:
        return _emit_pooled(
            _cb, target_usd, ticker_meta, nav, confirmer, _ortho_groups,
            sharpe_by_strat, eff_weight_by_strat, opt_active, weight_by_strat, scale,
            account_state, _qp_broker, gate_net_sharpe, _bench_ids, _bench_tkrs,
            crypto_regime_state=crypto_regime_state)

    _orders = _emit_orders_from_targets(
        target_usd, ticker_meta, nav, confirmer, _ortho_groups,
        sharpe_by_strat, eff_weight_by_strat, opt_active, weight_by_strat,
        scale, account_state, broker=_qp_broker, gate_net_sharpe=gate_net_sharpe,
        bench_ids=_bench_ids, bench_tkrs=_bench_tkrs)

    # Final fix wave (2026-08-30) #2: under the beta budget the benchmark ticker
    # carries the conviction rule C took off ~every alpha name (≈78 % of NAV on
    # the 08-30 replay). _emit_orders_from_targets then runs the asset-
    # eligibility, entry-hygiene and net-exposure gates, any of which can drop or
    # shrink that one ticker — which silently destroys the whole redirected pool
    # and leaves a book that is neither rule C's nor the budget's. Never silent.
    if _beta_budget_applied and _beta_pool > 0:
        _bench_survived = any(o.get('ticker') in _bench_tkrs
                              and o.get('action') not in ('close_long', 'close_short')
                              for o in _orders)
        if not _bench_survived:
            _shed_line = ('bench_sizing: beta budget applied but no benchmark ticker survived to '
                          'the emitted orders (bench=%s) — redirected pool NOT deployed'
                          % (sorted(_bench_tkrs),))
            logger.warning(_shed_line)
            try:
                if not _REDEPLOY_QUIET:
                    _post_ops_alert('⚠️ ' + _shed_line)
            except Exception as _e:      # belt-and-braces: an alert must never abort sizing
                logger.warning('bench_sizing: shed-benchmark alert post skipped (%s)', _e)
    return _orders


# ── Asset-eligibility execution gate (operator directive 2026-07-23) ─────────
# Positions are only allowed in equities that are active + tradable +
# easy_to_borrow + fractionable on Alpaca (notional sizing needs fractional
# orders; universe predicates enforce this upstream for ladder tiers, but
# sp500/r3000/no_otc universes still admit non-fractionable names — this gate
# is the execution-side backstop). It NEVER blocks an exit: ineligible
# tickers can only shed exposure. OPENCLAW_SIZER_ASSET_GATE=0 disables.

def _asset_gate_enabled() -> bool:
    return os.environ.get('OPENCLAW_SIZER_ASSET_GATE', '1') != '0'


def _load_asset_eligibility(symbols):
    """symbol -> eligible bool for plain-equity symbols. Returns None when the
    lookup itself fails — the gate then fails OPEN with a loud warning (a DB
    blip must not brick the whole trade step). Symbols the table has never
    seen map to False: 'asked and absent' is a real answer, unlike
    'couldn't ask'."""
    # crypto pairs ('BTC-USD') are never marginable/borrowable by design —
    # out of the equity gate's scope, never asked
    symbols = [s for s in symbols if not str(s).endswith('-USD')]
    if not symbols:
        return {}
    try:
        import psycopg2
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c, c.cursor() as cur:
            cur.execute(
                """SELECT symbol, (status = 'active' AND tradable
                                   AND easy_to_borrow AND fractionable)
                   FROM alpaca_tradable_universe WHERE symbol = ANY(%s)""",
                (list(symbols),))
            found = dict(cur.fetchall())
        return {s: bool(found.get(s, False)) for s in symbols}
    except Exception as e:
        logger.warning('regime_blended_sizer.asset_gate: eligibility lookup '
                       'failed (%s) — gate SKIPPED this cycle (fail-open)', e)
        return None


def _apply_asset_eligibility_gate(target_usd, broker, eligibility=None):
    """Clamp targets so ineligible equities can only shed exposure.

    Per ineligible ticker: not held → target dropped (open blocked);
    opposite-sign target → zeroed (the close leg survives, the re-open leg
    dies); same-sign larger target → capped at the held size (no growth);
    same-sign smaller target → untouched (reduction is an exit). Orphan
    closes never enter target_usd, so exits are structurally unblockable.
    OCC option symbols and crypto pairs ('/' broker form, '-USD' internal
    form) are out of scope. Returns a new dict; `eligibility` is injectable
    for tests."""
    if not _asset_gate_enabled() or not target_usd:
        return target_usd
    equity_syms = [t for t in target_usd if not _is_occ_symbol(t) and '/' not in t
                   and not str(t).endswith('-USD')]
    if eligibility is None:
        eligibility = _load_asset_eligibility(equity_syms)
    if eligibility is None:                     # lookup failure → fail-open
        return target_usd
    out = dict(target_usd)
    blocked, unflipped, capped = [], [], []
    for tkr in equity_syms:
        # missing key = 'asked and absent' → ineligible (fail-closed);
        # only a whole-lookup failure (None map, handled above) fails open
        if eligibility.get(tkr, False):
            continue
        target, current = out[tkr], broker.get(tkr, 0.0)
        if current == 0.0:
            del out[tkr]
            blocked.append(tkr)
        elif (target > 0 > current) or (target < 0 < current):
            out[tkr] = 0.0
            unflipped.append(tkr)
        elif abs(target) > abs(current):
            out[tkr] = (1.0 if current > 0 else -1.0) * abs(current)
            capped.append(tkr)
    if blocked or unflipped or capped:
        logger.warning(
            'regime_blended_sizer.asset_gate: ineligible equities gated — '
            'opens blocked=%s, flips converted to close-only=%s, '
            'increases capped at held size=%s',
            sorted(blocked), sorted(unflipped), sorted(capped))
    return out


# ── Book-level net-exposure cap (fix 8, 2026-07-27) ──────────────────────────
# June 2026 lesson: the corr de-gross caps CLUSTER gross, but nothing stopped
# the whole fleet from being one momentum bet at 1.6x NET long (06/22 book:
# $217k long / $14k short → −$17k overnight gap). This caps |net| at
# max_net_frac × gross by scaling the HEAVY side down (de-lever, never force-
# grow the light side). Sector caps are blocked on data — ticker_metadata
# sector is 100% NULL; the corr de-gross remains the statistical stand-in.
# Dashboard-switched (operator 2026-07-27 v2): pipeline_config
# 'net_exposure_cap_enabled' (ABSENT/0 → OFF — the cap is PARKED by default)
# + 'max_net_frac' (0.6), both on the Portfolio Risk & Sizing panel and
# re-read every cycle. Env OPENCLAW_NET_EXPOSURE_CAP is a hard override for
# tests/emergencies: '0' force-off, '1' force-on.

_MAX_NET_FRAC_DEFAULT = 0.6


def _load_net_cap_cfg(default_frac: float = _MAX_NET_FRAC_DEFAULT):
    """(enabled, max_net_frac). Env hard-overrides the switch; otherwise
    pipeline_config decides with ABSENT → OFF. Value clamped to [0, 1];
    fail-safe to (env-or-off, default) on any DB error."""
    env = os.environ.get('OPENCLAW_NET_EXPOSURE_CAP')
    enabled = True if env == '1' else False if env == '0' else None
    frac = default_frac
    try:
        import psycopg2
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c, c.cursor() as cur:
            cur.execute("SELECT key, value FROM pipeline_config "
                        "WHERE key IN ('net_exposure_cap_enabled', 'max_net_frac')")
            rows = dict(cur.fetchall())
        if enabled is None and 'net_exposure_cap_enabled' in rows:
            enabled = str(rows['net_exposure_cap_enabled']).strip().lower() in ('1', 'true', 'on')
        if 'max_net_frac' in rows:
            v = float(rows['max_net_frac'])
            if 0.0 <= v <= 1.0:
                frac = v
    except Exception:
        pass
    return (bool(enabled) if enabled is not None else False), frac


def _apply_net_exposure_cap(target_usd, max_net_frac=None):
    """Scale the heavy side so |Σtarget| <= max_net_frac × Σ|target|. Returns a
    new dict; a one-sided book de-levers to max_net_frac of its intended gross
    (that IS the policy — an all-long fleet is one factor bet). `max_net_frac`
    injectable for tests."""
    if not target_usd:
        return target_usd
    enabled, cfg_frac = _load_net_cap_cfg()
    if not enabled:
        return target_usd
    if max_net_frac is None:
        max_net_frac = cfg_frac
    longs = sum(v for v in target_usd.values() if v > 0)
    shorts = sum(-v for v in target_usd.values() if v < 0)
    gross = longs + shorts
    net = longs - shorts
    cap = max_net_frac * gross
    if gross <= 0 or abs(net) <= cap + 0.01:
        return target_usd
    if net > 0:
        f = (cap + shorts) / longs
        out = {t: (v * f if v > 0 else v) for t, v in target_usd.items()}
    else:
        f = (cap + longs) / shorts
        out = {t: (v * f if v < 0 else v) for t, v in target_usd.items()}
    logger.warning(
        'regime_blended_sizer.net_cap: |net| $%.0f > %.0f%% of gross $%.0f — '
        '%s side scaled ×%.3f (book de-levered to $%.0f gross)',
        abs(net), max_net_frac * 100, gross,
        'long' if net > 0 else 'short', f,
        sum(abs(v) for v in out.values()))
    return out


# ── Entry-hygiene gate (fix 5, 2026-07-27) ───────────────────────────────────
# Three churn/liquidity rules applied to TARGETS with only-shed semantics
# (exits structurally unblockable, mirrors _apply_asset_eligibility_gate):
#   1. Stop-out cooldown — a ticker stopped out within `stopout_cooldown_days`
#      cannot re-enter in the SAME direction (the 2026-07 CENN/NVNO churn loop:
#      stopped → re-shorted at 15:55 the same day → stopped again).
#   2. Liquidity floor — entries blocked where median close < entry_min_price_usd
#      or ADV$ < entry_min_adv_usd (measured spread+impact there exceeds any
#      plausible edge; mirrors unified_backtest.load_bt_asset_gate's floor).
#   3. Participation cap — |target| capped at entry_participation_frac × ADV$
#      (never force-shrinks an existing larger position — that would be churn).
# Data: pipeline_config knobs; data/derived/ticker_cost_bps.json (adv/med_close,
# regenerated by scripts/build_ticker_cost_model.py); signal_pnl stop closures.
# Master kill switch: OPENCLAW_ENTRY_HYGIENE=0. Every leg fails OPEN with a log.

_ENTRY_HYGIENE_DEFAULTS = {
    'stopout_cooldown_days': 7.0,        # calendar days (~5 trading)
    # Circuit-breaker fires and forced liquidations, in calendar days. Separate
    # knob from the stop-out window so the operator can tune the two risk-exit
    # classes independently; same default.
    'risk_exit_cooldown_days': 7.0,
    'entry_min_price_usd': 2.0,
    'entry_min_adv_usd': 400_000.0,
    'entry_participation_frac': 0.01,    # 1% of median daily dollar volume
}
_COST_ARTIFACT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   '..', '..', 'data', 'derived', 'ticker_cost_bps.json')


def _load_entry_hygiene_params() -> dict:
    """pipeline_config overrides for the entry-hygiene knobs; defaults on any error."""
    out = dict(_ENTRY_HYGIENE_DEFAULTS)
    try:
        import psycopg2
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c, c.cursor() as cur:
            cur.execute("SELECT key, value FROM pipeline_config WHERE key = ANY(%s)",
                        (list(_ENTRY_HYGIENE_DEFAULTS),))
            for k, v in cur.fetchall():
                try:
                    out[k] = float(v)
                except (TypeError, ValueError):
                    pass
    except Exception:
        pass
    return out


def _load_recent_risk_exits(days: float) -> dict:
    """{ticker: +1/-1 direction} for CIRCUIT-BREAKER fires and forced
    liquidations in the window — the risk exits that leave no usable
    close_reason.

    WHY NOT close_reason (operator item, 2026-07-29): the breaker closed 8 of
    10 SNDK for risk at 13:40Z and the 15:00 chain re-bought 5 the same
    afternoon (avg entry 1292 -> 1083). The stop-out cooldown could never have
    caught it — a PARTIAL flatten leaves signal_pnl 'open', so no close_reason
    is written at all. Measured: one `circuit_breaker` close_reason row in the
    last 60 days, dated 07-01, while the breaker fired repeatedly on 07-28/29.
    `circuit_breaker_fires` is the authoritative record; its `position_qty` is
    signed, which is the direction we need.

    FAILED fires count. A 403 "insufficient qty" fire still means the position
    breached the loss threshold — adding to it is exactly the behaviour the
    cooldown exists to stop. DRY-RUN rows do NOT: nothing was exited.

    Fail-open ({}) on any error, matching _load_recent_stopouts.

    WAIVERS (operator 2026-12-01): pipeline_config.risk_exit_cooldown_waivers is
    a JSON list of {"from": iso-utc, "to": iso-utc, "reason": str}. Fires /
    liquidations whose timestamp falls inside a waiver window do NOT start a
    cooldown. First use: the 2026-11-27 09:30 ET account-breaker whole-book
    flatten (73 fires / 68 tickers) was a TIMING incident (the 11-25 execute
    spill-over), not ticker movement — a 7-day re-entry ban on 68 names was
    the wrong lesson. Audit rows are never edited; the waiver is read-side."""
    out: dict = {}
    try:
        import psycopg2
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c, c.cursor() as cur:
            waivers = _load_risk_exit_waivers(cur)
            cur.execute('''
                SELECT ticker, position_qty, ts_utc
                FROM circuit_breaker_fires
                WHERE ts_utc >= NOW() - (%s || ' days')::interval
                  AND COALESCE(close_result_json->>'dry_run', 'false') <> 'true'
                  AND position_qty IS NOT NULL
                  AND position_qty <> 0
            ''', (int(max(1, days)),))
            waived = 0
            for tkr, qty, ts in cur.fetchall():
                if _in_waiver(ts, waivers):
                    waived += 1
                    continue
                out[tkr] = 1 if float(qty) > 0 else -1
            if waived:
                logger.info('entry_hygiene: %d breaker fire(s) inside a risk_exit_cooldown_waivers '
                            'window ignored (%d waiver window(s))', waived, len(waivers))
            # Forced liquidations (operator-only since the 2026-05-19 redeploy
            # switch). side_closed names the side that WAS held.
            cur.execute('''
                SELECT symbol, side_closed, triggered_at
                FROM alpaca_liquidations
                WHERE triggered_at >= NOW() - (%s || ' days')::interval
                  AND result_status IN ('closed', 'filled')
            ''', (int(max(1, days)),))
            for sym, side, ts in cur.fetchall():
                if _in_waiver(ts, waivers):
                    continue
                out[sym] = -1 if str(side or '').startswith('short') else 1
    except Exception as e:  # noqa: BLE001
        logger.warning('entry_hygiene: risk-exit lookup failed (%s) — '
                       'breaker/liquidation cooldown skipped', e)
        return {}
    return out


RISK_EXIT_WAIVERS_KEY = 'risk_exit_cooldown_waivers'


def _load_risk_exit_waivers(cur) -> list:
    """[(from_dt, to_dt)] in UTC from pipeline_config.risk_exit_cooldown_waivers
    (JSON list of {"from","to","reason"}). Malformed entries are skipped with a
    WARN; a missing/unreadable row ⇒ [] (no waiver — the cooldown stands)."""
    import json as _json
    from datetime import datetime as _dt, timezone as _tz
    try:
        cur.execute('SELECT value FROM pipeline_config WHERE key = %s', (RISK_EXIT_WAIVERS_KEY,))
        row = cur.fetchone()
        if not row or row[0] is None:
            return []
        raw = row[0] if isinstance(row[0], list) else _json.loads(row[0])
    except Exception as e:  # noqa: BLE001
        logger.warning('entry_hygiene: %s unreadable (%s) — no waiver applied', RISK_EXIT_WAIVERS_KEY, e)
        return []
    out = []
    for w in raw if isinstance(raw, list) else []:
        try:
            a = _dt.fromisoformat(str(w['from']).replace('Z', '+00:00'))
            b = _dt.fromisoformat(str(w['to']).replace('Z', '+00:00'))
            if a.tzinfo is None:
                a = a.replace(tzinfo=_tz.utc)
            if b.tzinfo is None:
                b = b.replace(tzinfo=_tz.utc)
            if b >= a:
                out.append((a, b))
        except Exception as e:  # noqa: BLE001
            logger.warning('entry_hygiene: skipping malformed waiver %r (%s)', w, e)
    return out


def _in_waiver(ts, waivers: list) -> bool:
    """True when ts (tz-aware or naive-UTC) falls inside any (from, to) window."""
    if not waivers or ts is None:
        return False
    from datetime import timezone as _tz
    if getattr(ts, 'tzinfo', None) is None:
        ts = ts.replace(tzinfo=_tz.utc)
    return any(a <= ts <= b for a, b in waivers)


def _load_recent_stopouts(days: float) -> dict:
    """{ticker: +1/-1 direction of the stopped trade} for stop_loss closures in
    the window. Same-direction re-entries are the churn loop; opposite-direction
    entries stay allowed. Fail-open ({}) on any error."""
    try:
        import psycopg2
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c, c.cursor() as cur:
            cur.execute('''
                SELECT es.ticker, es.direction, MAX(sp.closed_at)
                FROM signal_pnl sp
                JOIN execution_signals es ON es.id = sp.signal_id
                WHERE sp.close_reason = 'stop_loss'
                  AND sp.closed_at >= CURRENT_DATE - (%s || ' days')::interval
                GROUP BY es.ticker, es.direction
            ''', (int(max(1, days)),))
            out = {}
            for tkr, d, _last in cur.fetchall():
                out[tkr] = _dir_to_int(d)
            return out
    except Exception as e:
        logger.warning('entry_hygiene: stop-out lookup failed (%s) — cooldown skipped', e)
        return {}


def _ownership_block_on() -> bool:
    """Stream B item 15 enforcement flag. Unset (or anything other than '1')
    means report-only: the ledger is written and logged, sizing is untouched."""
    return os.environ.get('OPENCLAW_OWNERSHIP_BLOCK') == '1'


def _ownership_blocklist_from(status_map, *, enforcing=None, cycle_date=None) -> set:
    """Pure: {ticker: ownership status} -> the set the hygiene gate sheds.

    ALWAYS logs the `[ownership]` line so the trade step shows the finding even
    in report-only mode, and returns an EMPTY set unless enforcing — so an unset
    OPENCLAW_OWNERSHIP_BLOCK leaves today's sizing byte-identical.

    Fix round 1 item 1: this line reports the RESOLVER's candidates, labeled
    `candidates=` (was unlabeled `not ok=`) precisely because `enforcing=True`
    here does NOT mean anything was actually shed — this fires before the
    hygiene gate's own early return (OPENCLAW_ENTRY_HYGIENE=0 short-circuits
    the gate with nothing shed) and before the call site's benchmark-sleeve
    subtraction. `_apply_entry_hygiene_gate`'s own `applied=`/`n_applied=` line
    is the one that reports EFFECT."""
    from execution.position_ownership import STATUS_OK
    if enforcing is None:
        enforcing = _ownership_block_on()
    bad = {t for t, s in (status_map or {}).items() if s and s != STATUS_OK}
    logger.info('[ownership] candidates=%s n_candidates=%d enforcing=%s cycle_date=%s',
                sorted(bad)[:20], len(bad), bool(enforcing), cycle_date)
    return bad if enforcing else set()


_OWNERSHIP_MAX_AGE_DAYS_DEFAULT = 3


def _load_ownership_blocklist() -> tuple:
    """Read the newest position_ownership cycle and resolve the blocklist.
    Returns (blocklist, cycle_date, enforcing).

    `enforcing` (fix round 2) is the EFFECTIVE state, not the raw env flag:
    flag on AND the ledger is fresh (not stale) AND the load path raised no
    exception. No rows at all is still "enforcing" when the flag is on —
    there's nothing to block, which is not the same failure as staleness.
    This is what `_apply_entry_hygiene_gate`'s `applied=` line prints; the
    resolver's own `candidates=` line (`_ownership_blocklist_from`) keeps
    reporting the raw flag, except on the stale branch, where this loader
    forces `enforcing=False` into it (see below) — the two lines are
    intentionally different views (intent vs. effect), see both docstrings.

    Fail-open (empty set, None, False) on ANY error — including one raised by
    the resolve step itself (fix round 1 item 3: the prior code called
    `_ownership_blocklist_from(status_map)` AFTER the try/except, so a bug in
    the resolver would propagate uncaught instead of failing open; the resolve
    now happens inside the try). A ledger read must never stop the book from
    trading.

    Fix round 1 item 2 — staleness bound: an unbounded MAX(cycle_date) lets a
    reconcile hook that silently stops running freeze a stale blocklist in
    place while it keeps gating order flow. age_days is computed by Postgres
    (`CURRENT_DATE - cycle_date`, same construction as broker.py's
    `_position_ownership_clean` system check) — deliberately the DB's clock,
    not this process's `date.today()`, to avoid the exact host/DB timezone
    drift class `_load_premarket_vetoes` (above) documents for the same
    reason. Past OPENCLAW_OWNERSHIP_MAX_AGE_DAYS (default 3, matching
    `_position_ownership_clean`) the ledger counts as stale: log a WARNING and
    still run the resolver — with `enforcing=False` forced regardless of the
    flag, so the candidates= line keeps showing what the stale ledger claims
    without the enforcing=True/nothing-applied lie item 1 exists to kill —
    then return its (empty, by construction) result — `enforcing=False`,
    fix round 2. No rows at all (cycle_date is None) skips the age check
    entirely: `set()` as today, `enforcing=` still the raw flag."""
    try:
        import psycopg2
        from execution.position_ownership import latest_status_map_with_date
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c, c.cursor() as cur:
            status_map, cycle_date = latest_status_map_with_date(cur)
            age_days = None
            if cycle_date is not None:
                cur.execute('SELECT CURRENT_DATE - %s', (cycle_date,))
                age_days = int((cur.fetchone() or [0])[0] or 0)
        if age_days is not None:
            try:
                max_age = int(os.environ.get('OPENCLAW_OWNERSHIP_MAX_AGE_DAYS',
                                             _OWNERSHIP_MAX_AGE_DAYS_DEFAULT))
            except (TypeError, ValueError):
                max_age = _OWNERSHIP_MAX_AGE_DAYS_DEFAULT
            if age_days > max_age:
                logger.warning('[ownership] ledger stale age_days=%d (> %d) — not enforcing',
                               age_days, max_age)
                return (_ownership_blocklist_from(status_map, enforcing=False,
                                                  cycle_date=cycle_date),
                        cycle_date, False)
        return (_ownership_blocklist_from(status_map, cycle_date=cycle_date),
                cycle_date, _ownership_block_on())
    except Exception as e:  # noqa: BLE001
        logger.warning('[ownership] latest-status lookup failed (%s) — no block applied', e)
        return set(), None, False


def _load_liquidity_stats():
    """(adv_usd, med_close) dicts from the derived cost artifact, or None."""
    try:
        with open(os.path.normpath(_COST_ARTIFACT_PATH)) as f:
            art = json.load(f)
        adv, px = art.get('adv_usd') or {}, art.get('med_close') or {}
        if not adv:
            return None
        return adv, px
    except Exception as e:
        logger.warning('entry_hygiene: cost artifact unavailable (%s) — liquidity legs skipped', e)
        return None


def _load_premarket_vetoes():
    """Tickers this morning's pre-market news gate vetoed (same-day protect
    mode). Fail-open (empty) on any error — the veto tightens entries, and a
    lookup failure must not be able to widen them either way."""
    try:
        import psycopg2
        from datetime import datetime as _dt, timezone as _tz
        # Bind the UTC date explicitly rather than CURRENT_DATE: the gate stamps
        # target_date from datetime.now(utc), and CURRENT_DATE follows the DB
        # session TimeZone. They agree today (both UTC) — a silent drift would
        # disable the re-entry block with no error anywhere.
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c, c.cursor() as cur:
            cur.execute("""
                SELECT DISTINCT ticker
                FROM signal_gate_verdicts
                WHERE gate_type = 'premarket_hold'
                  AND verdict = 'REJECTED'
                  AND target_date = %s
                  AND ticker IS NOT NULL
            """, (_dt.now(_tz.utc).date(),))
            return {r[0] for r in cur.fetchall()}
    except Exception as e:  # noqa: BLE001
        logger.warning('entry_hygiene: premarket-veto lookup failed (%s) — '
                       'same-day re-entry NOT blocked', e)
        return set()


def _apply_entry_hygiene_gate(target_usd, broker, *, stopouts=None, liq=None, params=None,
                              premarket_vetoes=None, risk_exits=None,
                              ownership_blocked=None, ownership_cycle_date=None,
                              ownership_enforcing=None):
    """Apply premarket veto + cooldowns + liquidity floor + participation cap to
    targets. Only-shed semantics per blocked ticker: not held → target dropped;
    flip → close-only; same-sign increase → capped at held size. The
    participation cap reduces target magnitude to max(cap, |held|). Inputs
    injectable for tests.

    Four cooldown classes, all same-direction-only except the news veto and
    ownership:
      premarket veto  — this name is dangerous TODAY (direction-agnostic)
      stop-out        — this side of this name just hit its stop
      risk exit       — the circuit breaker fired on it, or it was liquidated
      ownership       — the broker's share count and the open signals' claim
                       disagree on this name (Stream B item 15). Direction-
                       agnostic like the news veto: the finding says "we do not
                       know who owns these shares", not "this side lost". Opt-in
                       via OPENCLAW_OWNERSHIP_BLOCK=1; the default resolves to an
                       empty set, so unset == today's behaviour.

    `ownership_cycle_date` (fix round 1) is a separate, logging-only param —
    the ledger's own cycle_date, carried through so the `[ownership]
    applied=...` line can report which day's ledger produced the (possibly
    empty) block.

    `ownership_enforcing` (fix round 2) is a separate, logging-only param —
    the EFFECTIVE enforcing state (see the ownership loader's docstring):
    the raw flag AND ledger-fresh AND no load exception. Omitted
    callers (the direct-call tests in test_entry_hygiene_gate.py and
    test_sameday_premarket_protection.py) fall back to `_ownership_block_on()`
    — the raw flag — which keeps those tests valid since they never exercise
    staleness. The printed `enforcing=` on the `applied=` line is this value
    AND-ed with "the hygiene gate is actually active": always `False` on the
    OPENCLAW_ENTRY_HYGIENE=0 / empty-target early return below, since nothing
    CAN be applied on that path regardless of the flag.

    The premarket veto is what makes pre-market protection actually protective.
    Without it the 09:25 reconcile closes a news-vetoed position at the open and
    the SAME DAY's 15:00 chain re-opens it six hours later — the pattern
    observed on SNDK 2026-07-29, where a risk close was re-bought within hours.
    Direction-agnostic on purpose, unlike the stop-out cooldown: the veto says
    "this name is dangerous today", not "this side of it lost"."""
    if os.environ.get('OPENCLAW_ENTRY_HYGIENE', '1') == '0' or not target_usd:
        # Fix round 1 item 1: nothing is shed on this early-return path, so the
        # effect line must say so — n_applied=0 — even though the resolver's
        # own candidates= line (logged before this gate ever runs) may say
        # enforcing=True. Always fires exactly once here.
        #
        # Fix round 2: enforcing= is hardcoded False here, NOT the raw flag
        # and NOT ownership_enforcing — the hygiene gate itself is not active
        # on this path, so nothing can be applied regardless of flag/ledger
        # state. This is deliberate, not a placeholder: do not "fix" it back
        # to _ownership_block_on() or ownership_enforcing. One consequence:
        # the zero-conviction flatten path (_emit_orders_from_targets calling
        # this gate with target_usd={}) always hits this branch, so it always
        # prints enforcing=False here even on a cycle where enforcement is
        # genuinely armed — that is correct (nothing is ever shed on an
        # empty-target call), not a bug.
        logger.info('[ownership] applied=[] n_applied=0 enforcing=False cycle_date=%s',
                    ownership_cycle_date)
        return target_usd
    params = params or _load_entry_hygiene_params()
    if stopouts is None:
        stopouts = _load_recent_stopouts(params['stopout_cooldown_days'])
    if premarket_vetoes is None:
        premarket_vetoes = _load_premarket_vetoes()
    if risk_exits is None:
        risk_exits = _load_recent_risk_exits(
            params.get('risk_exit_cooldown_days',
                       _ENTRY_HYGIENE_DEFAULTS['risk_exit_cooldown_days']))
    if liq is None:
        liq = _load_liquidity_stats()
    ownership_blocked = ownership_blocked or frozenset()
    # Fix round 2: `is None`, never `or` — a caller (the production call
    # site) legitimately passes False (a stale or failed ledger with the flag
    # on), and `ownership_enforcing or _ownership_block_on()` would silently
    # restore True for that exact case, which is the bug this round fixes.
    if ownership_enforcing is None:
        ownership_enforcing = _ownership_block_on()
    adv, px = liq if liq else ({}, {})
    out = dict(target_usd)
    cooled, illiquid, part_capped, vetoed, risk_cooled, own_blocked = [], [], [], [], [], []

    def _shed(tkr):
        target, current = out[tkr], broker.get(tkr, 0.0)
        if current == 0.0:
            del out[tkr]
        elif (target > 0 > current) or (target < 0 < current):
            out[tkr] = 0.0
        elif abs(target) > abs(current):
            out[tkr] = (1.0 if current > 0 else -1.0) * abs(current)

    # Crypto (internal 'BTC-USD' or broker '/') is out of scope: the hygiene
    # gate is equity-designed (final-review ruling 2026-11-12).
    for tkr in [t for t in target_usd if not _is_occ_symbol(t) and not _is_crypto_key(t)]:
        if tkr not in out:
            continue
        target = out[tkr]
        if tkr in premarket_vetoes and target != 0.0:
            _shed(tkr)
            vetoed.append(tkr)
            continue
        if tkr in ownership_blocked and target != 0.0:
            _shed(tkr)
            own_blocked.append(tkr)
            continue
        stop_dir = stopouts.get(tkr)
        if stop_dir and (target > 0) == (stop_dir > 0) and target != 0.0:
            _shed(tkr)
            cooled.append(tkr)
            continue
        risk_dir = risk_exits.get(tkr)
        if risk_dir and (target > 0) == (risk_dir > 0) and target != 0.0:
            _shed(tkr)
            risk_cooled.append(tkr)
            continue
        if tkr in adv and (float(adv.get(tkr) or 0.0) < params['entry_min_adv_usd']
                           or float(px.get(tkr) or 0.0) < params['entry_min_price_usd']):
            _shed(tkr)
            illiquid.append(tkr)
            continue
        a = float(adv.get(tkr) or 0.0)
        if a > 0:
            cap = params['entry_participation_frac'] * a
            held = abs(broker.get(tkr, 0.0))
            limit = max(cap, held)
            if abs(target) > limit + 0.01:
                out[tkr] = (1.0 if target > 0 else -1.0) * limit
                part_capped.append(tkr)
    if cooled or illiquid or part_capped or vetoed or risk_cooled or own_blocked:
        logger.warning(
            'regime_blended_sizer.entry_hygiene: premarket-veto blocked=%s, '
            'stop-out cooldown blocked=%s, risk-exit cooldown blocked=%s, '
            'ownership blocked=%s, liquidity floor blocked=%s, '
            'participation-capped=%s',
            sorted(vetoed), sorted(cooled), sorted(risk_cooled), sorted(own_blocked),
            sorted(illiquid), sorted(part_capped))
    # Fix round 1 item 1: report EFFECT, not intent. own_blocked is exactly the
    # set of tickers the ownership branch above actually _shed() — a ticker
    # shed by an earlier branch (premarket veto, cooldown) `continue`s before
    # ever reaching the ownership check, so it correctly never lands here; a
    # bench-exempt ticker never reaches here either, since the call site
    # subtracts bench_tkrs from ownership_blocked before calling this gate.
    # Always logs once, even when own_blocked is empty, so this line can never
    # be conflated with the resolver's candidates=/enforcing=True intent line.
    #
    # Fix round 2: enforcing= is the resolved ownership_enforcing (EFFECTIVE
    # state — see the docstring), not a fresh _ownership_block_on() read. The
    # gate reaches this line only when it is actually active, so this is the
    # "AND the hygiene gate is active" half of the AND already satisfied —
    # ownership_enforcing alone is the correct value to print.
    logger.info('[ownership] applied=%s n_applied=%d enforcing=%s cycle_date=%s',
                sorted(own_blocked), len(own_blocked), bool(ownership_enforcing),
                ownership_cycle_date)
    return out


# ── Only-shed clamp, shared by the C1 breaker gate and the C3 event gate ────
# Same semantics as _apply_entry_hygiene_gate's inner _shed (above), lifted
# to module scope so the two new gates cannot drift from it: not held -> drop the
# target (an open is refused); opposite sign -> zero it (the close leg survives,
# the re-open leg dies); same-sign larger -> cap at the held size (no growth);
# same-sign smaller -> untouched (a reduction is an exit and is never blocked).
def _clamp_to_held(out: dict, tkr: str, broker: dict) -> str:
    """Mutates `out[tkr]` in place. Returns 'blocked' | 'unflipped' | 'capped'
    | 'none' so callers can report exactly what they did."""
    target = out.get(tkr)
    if target is None:
        return 'none'
    current = (broker or {}).get(tkr, 0.0)
    if current == 0.0:
        del out[tkr]
        return 'blocked'
    if (target > 0 > current) or (target < 0 < current):
        out[tkr] = 0.0
        return 'unflipped'
    if abs(target) > abs(current):
        out[tkr] = (1.0 if current > 0 else -1.0) * abs(current)
        return 'capped'
    return 'none'


def _load_account_breaker_halted() -> bool:
    """account_breaker_state.halted (spec 2026-09-12 C1).

    Fix round 1 item 3, belt-and-braces: short-circuits to False, with no DB
    read at all, unless OPENCLAW_ACCOUNT_BREAKER=1 is armed. halted can only
    ever be SET by the breaker's own save_state, whose caller gates on
    account_breaker.armed() — so this is a redundant guard against a stray or
    stale row, not a new way to reach True.

    FAIL-OPEN (False) on any error, matching _load_recent_risk_exits: the hard
    stop is the breaker's own flatten, which runs in its own 5-minute process.
    A Postgres hiccup must not silently freeze the whole fleet's entries."""
    if os.environ.get('OPENCLAW_ACCOUNT_BREAKER') != '1':
        return False
    try:
        with psycopg2.connect(os.environ['POSTGRES_URI'], connect_timeout=5) as c, \
                c.cursor() as cur:
            cur.execute('SELECT halted FROM account_breaker_state WHERE id = 1')
            row = cur.fetchone()
            return bool(row and row[0])
    except Exception as e:  # noqa: BLE001
        logger.warning('[account_breaker] halted lookup failed (%s: %s); '
                       'treating as NOT halted', type(e).__name__, e)
        return False


def _apply_account_breaker_gate(target_usd, broker, *, halted=None,
                                bench_tkrs=None):
    """While the account breaker is halted, alpha OPENS and ADDS are refused.

    Exits, reductions and orphan closes are structurally unblockable (orphan
    closes never enter target_usd). Benchmark-sleeve tickers are exempt: ruling
    R2 halts the ALPHA book, and S_beta_spy positions and entries stay
    untouched. Option legs and crypto pairs are out of scope. `halted` and
    `bench_tkrs` are injectable for tests."""
    if not target_usd:
        return target_usd
    if halted is None:
        halted = _load_account_breaker_halted()
    if not halted:
        return target_usd

    bench_tkrs = set(bench_tkrs or ())
    out = dict(target_usd)
    blocked, unflipped, capped = [], [], []
    for tkr in [t for t in target_usd
                if t not in bench_tkrs and not _is_occ_symbol(t) and not _is_crypto_key(t)]:
        # crypto skipped: it has its own Phase 2 breaker (final-review ruling)
        action = _clamp_to_held(out, tkr, broker)
        if action == 'blocked':
            blocked.append(tkr)
        elif action == 'unflipped':
            unflipped.append(tkr)
        elif action == 'capped':
            capped.append(tkr)
    if blocked or unflipped or capped:
        logger.warning(
            '[account_breaker] HALTED — alpha opens blocked=%s, flips converted '
            'to close-only=%s, adds capped at held size=%s (benchmark exempt=%s)',
            sorted(blocked), sorted(unflipped), sorted(capped), sorted(bench_tkrs))
    return out


# ── C3 (spec 2026-09-12 §3, ruling R3): T-1..T macro-event entry block ─────
EVENT_GATE_ENV = 'OPENCLAW_EVENT_GATE'
EVENT_GATE_EXEMPT_BENCH_ENV = 'OPENCLAW_EVENT_GATE_EXEMPT_BENCH'


def _event_gate_enabled() -> bool:
    return os.environ.get(EVENT_GATE_ENV) == '1'


def _event_gate_exempt_bench() -> bool:
    """Operator switch, ruling R3: the benchmark sleeve is NOT exempt by
    default (consistent with the 09-04 premarket-veto ruling)."""
    return os.environ.get(EVENT_GATE_EXEMPT_BENCH_ENV) == '1'


def _load_macro_event_gating(session):
    """lib.macro_events.gating_event(session), isolated to a single call site
    so conftest can stub it the same way as _load_account_breaker_halted /
    _load_ownership_blocklist above (Task 6 / Task 8's idiom) — without this
    indirection, every sizer e2e test that reaches the emission tail would
    read the real data/master/macro_events.parquet off disk on every run.
    The import stays INSIDE this function rather than hoisted to module
    scope: test_macro_event_gate.py's calendar-failure test patches
    lib.macro_events.gating_event directly, which only takes effect if the
    name is looked up fresh on every call.

    Returns (events, status) — fix round 1 item 2. status is one of:
      'ok'      — gating_event(session) completed without raising AND the
                  master exists. `events` may still be None (no listed
                  release gates this session — the normal, common case).
      'missing' — the master parquet is absent on disk. `events` is always
                  None here: lib.macro_events.load_events() already
                  degrades a missing file to [] internally, so
                  gating_event() itself never raises for this — presence is
                  checked separately, AFTER the read call below, precisely
                  so a raising gating_event() (mocked or real) is still
                  caught as 'failed' first, even on a box where the master
                  is absent (checking existence FIRST would swallow that
                  case as 'missing' and make 'failed' unreachable here).
      'failed'  — gating_event(session) itself raised: import failure, a
                  bug, or any error lib.macro_events did not already
                  swallow internally.
    status exists ONLY to change what the shadow line PRINTS
    (`events=unavailable:<status>` vs `events=<value|none>`). The caller
    must never branch on status as a truthy sentinel — only the `events`
    value (always None on 'missing'/'failed') gates anything, so a
    calendar/master outage fails OPEN, never closed.

    Logged at ERROR, not WARNING, on 'failed' — mirrors the T8/T10 ERROR
    bump on lib.macro_events._t_minus_one: a calendar failure here must be
    loud, not papered over. Prefixed `[event_gate]` (fix round 1 item 4) for
    grep parity with the shadow/armed summary line below."""
    try:
        from lib.macro_events import gating_event, master_path
        events = gating_event(session)
    except Exception as e:  # noqa: BLE001
        logger.error('[event_gate] calendar/master unreadable (%s: %s); inert',
                     type(e).__name__, e)
        return None, 'failed'
    try:
        exists = master_path().exists()
    except Exception as e:  # noqa: BLE001
        logger.error('[event_gate] calendar/master unreadable (%s: %s); inert',
                     type(e).__name__, e)
        return None, 'failed'
    return (events, 'ok') if exists else (None, 'missing')


def _apply_macro_event_gate(target_usd, broker, *, session=None, events=None,
                            bench_tkrs=None):
    """Ruling R3: drop every NEW open/add from T-1 through the release session
    of a high-importance macro event (FOMC_DECISION, CPI, NFP).

    Exits, reductions and orphan closes are untouched (orphan closes never
    enter target_usd). ALWAYS ACTIVE, independent of any market-condition
    classification — this function takes no branch on it. Benchmark tickers
    are included unless OPENCLAW_EVENT_GATE_EXEMPT_BENCH=1. The bench_exempt=
    token on the line below reports this SWITCH, not the outcome (fix round
    1 item 4): if bench_tkrs arrives here empty — e.g. a benchmark-registry
    lookup failure upstream — the switch can read 1 while every ticker,
    including the sleeve, is gated anyway; fail-closed for the sleeve, the
    same class as the other gates.

    SHADOW unless OPENCLAW_EVENT_GATE=1: the ORIGINAL dict is returned and
    only the `[event_gate] shadow ...` line is emitted, so routing is
    byte-identical. The line is emitted on EVERY cycle, including non-event
    sessions (events=none) — its absence must mean "the sizer did not run",
    never "nothing was gated".

    Blocked conviction is SHAVED, not redistributed (same philosophy as the
    per-ticker and cluster caps). `session`, `events` and `bench_tkrs` are
    injectable for tests; a calendar/master outage is inert (see
    _load_macro_event_gating) and renders on the line as
    events=unavailable:<missing|failed> rather than silently reading as
    events=none (fix round 1 item 2) — `if events:` below still branches on
    the events VALUE only, never on status, so an outage cannot fail
    closed."""
    if session is None:
        # Fix round 1 item 1: this host's clock is UTC. date.today() rolls
        # to the next calendar day at 00:00 UTC — hours before an Eastern
        # midnight — so a cycle run after 19:00 local Eastern time would key
        # on TOMORROW's date instead of today's. Use the Eastern calendar
        # date directly, exactly as account_breaker.py:902 does.
        session = datetime.now(ZoneInfo('America/New_York')).date()
    if events is None:
        events, status = _load_macro_event_gating(session)
    else:
        status = 'ok'

    applying = _event_gate_enabled()
    exempt_bench = _event_gate_exempt_bench()
    exempt = set(bench_tkrs or ()) if exempt_bench else set()

    work = dict(target_usd or {})
    blocked, capped = [], []
    if events:
        for tkr in [t for t in (target_usd or {})
                    if t not in exempt and not _is_occ_symbol(t) and not _is_crypto_key(t)]:
            # crypto skipped: equity-designed macro calendar (final-review ruling)
            action = _clamp_to_held(work, tkr, broker)
            if action in ('blocked', 'unflipped'):
                # both are "this entry is refused"; the shadow line reports
                # them together under blocked= (byte-exact contract, plan
                # lines 141-168). Divergence from _apply_account_breaker_gate's
                # three-bucket line is intentional here — flagged for review.
                blocked.append(tkr)
            elif action == 'capped':
                capped.append(tkr)

    affected = sorted(set(blocked) | set(capped))
    # Fix round 1 item 2: status ('missing'/'failed') renders as
    # unavailable:<status> instead of the misleading events=none a bare
    # falsy `events` would otherwise print — 'ok' keeps the byte-exact
    # events=<value|none> token healthy cycles print today.
    events_token = (events or 'none') if status == 'ok' else f'unavailable:{status}'
    logger.info('[event_gate] %s session=%s events=%s blocked=%d capped=%d '
                'tickers=%s bench_exempt=%d',
                'armed' if applying else 'shadow', session, events_token,
                len(blocked), len(capped), ','.join(affected[:20]),
                int(exempt_bench))
    return work if applying else target_usd


def _emit_orders_from_targets(target_usd, ticker_meta, nav, confirmer, _ortho_groups,
                              sharpe_by_strat, eff_weight_by_strat, opt_active,
                              weight_by_strat, scale, account_state, broker=None,
                              gate_net_sharpe=None, bench_ids=None, bench_tkrs=None):
    """Order-emission tail shared by the normal sizing path AND the zero-conviction
    flatten path (extracted 2026-07-08, byte-identical to the prior in-line tail).

    Fetches the broker book (unless `broker` is supplied pre-fetched — the flatten
    path passes it so it can size the alert first), classifies target_usd vs the
    book into delta/flip/orphan_close emissions via _classify_position_deltas,
    optionally runs an injected `confirmer` over new-exposure emissions (the
    TradeJohn LLM confirmer was retired 2026-07-20 — `confirmer` is None in
    production; news-veto now lives in the pre-market gate), builds the
    sized-handoff order dicts, appends option orders, and returns the order list.

    The flatten path calls this with target_usd={} (→ every held ticker becomes an
    orphan_close), opt_active=[] (a zero-conviction flatten must never OPEN new
    option structures), scale=0.0 and a pre-fetched non-empty `broker`."""
    if broker is None:
        broker = _load_broker_positions_usd()
    target_usd = _apply_asset_eligibility_gate(target_usd, broker)
    # Stream B item 15: the `[ownership]` line is emitted every cycle (report-only
    # by default) because the loader runs HERE, not inside the gate — the gate
    # short-circuits on OPENCLAW_ENTRY_HYGIENE=0 and would swallow the line. The
    # returned set is empty unless OPENCLAW_OWNERSHIP_BLOCK=1. Benchmark-sleeve
    # tickers (bench_tkrs) are exempted here, not inside the gate: this task's
    # constraints forbid ever blocking the benchmark sleeve, and the sleeve is a
    # deliberate S_m-vs-book proxy the ownership ledger has no opinion on.
    # Fix round 1 item 5: a registry lookup failure (load_benchmark_sleeve_ids /
    # benchmark_tickers, above) yields an EMPTY _bench_tkrs, so this subtraction
    # removes nothing that cycle — the sleeve then fails CLOSED here (treated
    # like any other ticker, exemption lost), the same fail-direction class as
    # the sleeve bracket and the cap/similarity exemptions. Intentional, no
    # code change.
    # Fix round 2: _load_ownership_blocklist() now returns a third value —
    # the EFFECTIVE enforcing state (flag on AND ledger fresh AND no load
    # exception) — threaded straight through so the gate's applied= line
    # never claims enforcing=True on a stale or failed ledger.
    _ownership_raw, _ownership_cycle_date, _ownership_enforcing = _load_ownership_blocklist()
    target_usd = _apply_entry_hygiene_gate(
        target_usd, broker,
        ownership_blocked=_ownership_raw - set(bench_tkrs or ()),
        ownership_cycle_date=_ownership_cycle_date,
        ownership_enforcing=_ownership_enforcing)
    # C1 (spec 2026-09-12): while the account breaker is halted, alpha opens and
    # adds are refused. Benchmark tickers are exempt (ruling R2 halts the ALPHA
    # book). Inert when not halted — byte-identical routing.
    target_usd = _apply_account_breaker_gate(target_usd, broker,
                                             bench_tkrs=bench_tkrs)
    # C3 (spec 2026-09-12, ruling R3): T-1..T macro-event entry block. All
    # regimes; benchmark included unless OPENCLAW_EVENT_GATE_EXEMPT_BENCH=1.
    # SHADOW (line only) unless OPENCLAW_EVENT_GATE=1.
    target_usd = _apply_macro_event_gate(target_usd, broker, bench_tkrs=bench_tkrs)
    # Net cap runs LAST: the per-name gates above can re-skew net (dropping an
    # unshortable short leg raises net-long) — the emitted book must respect it.
    target_usd = _apply_net_exposure_cap(target_usd)
    emissions = _classify_position_deltas(target_usd, broker, ticker_meta)
    flip_tickers = {tkr for tkr, _, kind in emissions if kind == 'flip_close'}
    logger.info(
        'regime_blended_sizer.sharpe_cadence: targets=%d, broker=%d, emissions=%d (flips=%d)',
        len(target_usd), len(broker), len(emissions), len(flip_tickers))

    # TradeJohn keep|cancel — proposed ONLY for new-exposure emissions
    # (delta, flip_open). Closes (orphan_close, flip_close) always execute:
    # orphan closes have no current signal to veto; flip closes are the
    # first leg of an atomic flip and a cancel on the matched flip_open
    # drops the flip_close below so the existing position is preserved.
    exposure_emissions = [(tkr, usd, kind) for (tkr, usd, kind) in emissions
                          if kind in ('delta', 'flip_open')]
    proposals = [{
        'ticker': tkr,
        'preliminary_size_usd': usd,
        'direction': 1 if usd >= 0 else -1,
        'contributions': [{'strategy_id': sid, 'attribution_weight': 1.0 / max(1, len(ticker_meta[tkr]['strategies']))}
                          for sid in ticker_meta[tkr]['strategies']],
        'bracket': {'entry_price': None, 'stop_loss': None, 'take_profit_1': None},
        'context': {'news_headlines': [], '30d_veto_history_for_ticker': 0,
                    'sector': '', 'hv30d': None},
    } for (tkr, usd, kind) in exposure_emissions]
    actions = {}
    if confirmer:
        try:
            actions = confirmer(proposals) or {}
        except Exception as e:
            logger.warning('regime_blended_sizer.sharpe_cadence: confirmer failed (%s); keeping all', e)

    canceled_deltas = {tkr for (tkr, _, kind) in emissions
                       if kind == 'delta' and (actions.get(tkr) or {}).get('action') == 'cancel'}
    canceled_flips = {tkr for tkr in flip_tickers
                      if (actions.get(tkr) or {}).get('action') == 'cancel'}
    emissions = [e for e in emissions
                 if not (e[2] == 'delta' and e[0] in canceled_deltas)
                 and not (e[2] in ('flip_close', 'flip_open') and e[0] in canceled_flips)]
    if canceled_flips:
        logger.info('regime_blended_sizer.sharpe_cadence: %d flips canceled by confirmer; existing positions preserved',
                    sorted(canceled_flips))

    # Emit orders. flip_close uses a dedicated strategy_id ('__flip_close__')
    # so the (run_date, strategy_id, ticker) UNIQUE constraint on
    # alpaca_submissions never collides with the matched flip_open row
    # (whose strategy_id is the real joined contributing IDs). The executor
    # detects flip_close by strategy_id, polls Alpaca until the close fills,
    # and only then submits the flip_open — Alpaca cannot transition
    # long↔short in a single bracket order.
    orders = []
    for tkr, usd, kind in emissions:
        dir_sign = 1 if usd >= 0 else -1
        if kind in ('orphan_close', 'flip_close'):
            bracket = {}     # forces close_only=True downstream
        else:
            # Benchmark-sleeve tickers (bench_tkrs: a sleeve contributor acting
            # in the ticker's net direction) take the sleeve's own bracket.
            _bids = bench_ids if (bench_ids and bench_tkrs and tkr in bench_tkrs) else None
            bracket = _choose_bracket(ticker_meta[tkr].get('brackets', []),
                                      dir_sign, _ortho_groups, sharpe_by_strat,
                                      bench_ids=_bids)
            if _bids and bracket and bracket.get('sid') in _bids:
                try:
                    _e = float(bracket['entry'])
                    logger.info('bench_sleeve_bracket: %s <- %s stop=%.2f (%+.1f%%) t1=%.2f (%+.1f%%)',
                                tkr, bracket['sid'], float(bracket['stop']),
                                (float(bracket['stop']) / _e - 1) * 100,
                                float(bracket['t1']), (float(bracket['t1']) / _e - 1) * 100)
                except (TypeError, ValueError, KeyError, ZeroDivisionError):
                    logger.info('bench_sleeve_bracket: %s <- %s', tkr, bracket.get('sid'))
        real_sid = '|'.join(sorted(set(ticker_meta[tkr]['strategies'])))[:120]
        if kind == 'flip_close':
            sid_out = '__flip_close__'
            out_target = 0.0
            out_current = broker.get(tkr, 0.0)
        elif kind == 'orphan_close':
            # Reserved sid for the SAME two reasons as __flip_close__ above:
            # (a) the executor's already_executed() dedup keys on
            #     (run_date, strategy_id, ticker) — in the same-day lane the
            #     morning open already wrote a row under real_sid, so an
            #     attributed close is swallowed as "already executed". The
            #     2026-08-07 zero-conviction flatten emitted 47 closes and
            #     liquidated $0 exactly this way.
            # (b) executor tier-0 (closes first, freeing buying power) detects
            #     orphan closes BY this sid (_exec_priority_for_test).
            # Strategy attribution is not lost — contributing_strategies /
            # contributions below still carry ticker_meta's real strategies.
            sid_out = '__close_orphan__'
            out_target = 0.0
            out_current = broker.get(tkr, 0.0)
        elif kind == 'flip_open':
            sid_out = real_sid
            out_target = target_usd.get(tkr, 0.0)
            out_current = 0.0          # post-close perspective; matches the broker state the open will see
        else:
            sid_out = real_sid
            out_target = target_usd.get(tkr, 0.0)
            out_current = broker.get(tkr, 0.0)
        _order = {
            'ticker':                  tkr,
            'strategy_id':             sid_out,
            'direction':               'long' if dir_sign > 0 else 'short',
            'notional_usd':            abs(usd),
            'pct_nav':                 abs(usd) / nav,
            'shares':                  0,
            'entry':                   bracket.get('entry'),
            'stop':                    bracket.get('stop'),
            't1':                      bracket.get('t1'),
            't2':                      bracket.get('t2'),
            'kelly_final':             abs(usd) / nav,
            'source_mode':             'sharpe_cadence',
            'target_usd':              out_target,
            'current_usd':             out_current,
            'contributing_strategies': ticker_meta[tkr]['strategies'],
            'contributions':           _build_contributions(
                                           ticker_meta[tkr]['strategies'],
                                           ticker_meta[tkr]['directions'],
                                           eff_weight_by_strat),
            # Signed per-ticker corr-adjusted cumulative Sharpe (S_adj) — the
            # conviction this emission was gated/sized at. Persisted to
            # cycle_contributing_strategies for the dashboard position tiles
            # (2026-07-14). None for closes of tickers outside today's targets.
            'corr_cum_sharpe':         (gate_net_sharpe or {}).get(tkr),
            # Distinct strategies acting in the emitted direction — the quantity
            # the per-regime conviction gate compares against
            # min_acting_strategies (2026-08-22). None for closes.
            'acting_strategies':       (None if kind in ('orphan_close', 'flip_close')
                                        else _acting_counts({tkr: ticker_meta[tkr]},
                                                            {tkr: dir_sign}).get(tkr)),
            'flip_action':             kind if kind in ('flip_close', 'flip_open') else None,
            'action':                  _derive_action(kind, out_current, out_target, dir_sign),
        }
        # SP-5.1a (G1 prong 1): the former SP-5.1c option_spec/instrument_class
        # attachment block lived here. Option contributors are partitioned out of
        # `active` so they never reach this equity loop — equity orders are now
        # byte-identical by construction (no option keys). Option orders are built
        # by _consolidate_option_orders below.
        orders.append(_order)

    # SP-5.1a (G1 prong 1 + G2): build option orders from the partitioned option
    # contributors, per-UNDERLYING and option-only. `scale` is the SAME λ×NAV/gross
    # rate the equity path computed (per-unit-weight USD parity). `equity_gross` is
    # the actual Σ|target_usd| (equity + any injected hedge) the option gross adds on
    # top of. When opt_active is empty (production today) this returns [] and `orders`
    # is byte-identical.
    _equity_gross = sum(abs(v) for v in target_usd.values())
    _opt_orders = _consolidate_option_orders(
        opt_active, weight_by_strat, sharpe_by_strat, scale, nav,
        account_state, _equity_gross)

    # SP-5 Phase 1b (G4b) + SP-5.3 (C2/C4): option position lifecycle. The equity book
    # logic above is OCC-filtered (G1 prong 2) so it is structurally blind to held
    # option legs. Inside the gate:
    #   • held + NOT in today's targets → orphan close (G4b, unchanged)
    #   • held + in targets            → SUPPRESS the open (SP-5.3 C2 stacking guard:
    #     _consolidate_option_orders emits plain opens with no held-awareness — without
    #     suppression a persistent signal re-submits a fresh mleg structure EVERY day)
    #   • fetch error (None ≠ flat {})  → fail-closed: suppress ALL opens this cycle
    #     (SP-5.3 C4 — cannot prove any underlying flat; closes also skipped, they
    #     re-emit next cycle and doctor option_expiry_floor backstops)
    # Gated on OPENCLAW_OPTION_EXEC=1 so production today (gate off) makes ZERO extra
    # CLI calls and emits the unmodified _opt_orders — byte-identical inert.
    if os.environ.get('OPENCLAW_OPTION_EXEC') == '1':
        _held = _held_option_underlyings()
        if _held is None:
            if _opt_orders:
                logger.error('regime_blended_sizer.sharpe_cadence: held-option fetch '
                             'FAILED — suppressing ALL %d option open(s) this cycle '
                             '(cannot prove underlyings flat)', len(_opt_orders))
            _opt_orders = []
        else:
            _opt_target_tickers = {str(o['ticker']).upper() for o in _opt_orders}
            _expiry_threshold = _expiry_close_dte()
            for _underlying, _legs in _held.items():
                if _underlying in _opt_target_tickers:
                    # SP-5.3 (C3): held AND still-targeted — force-close approaching
                    # expiry (T−7, operator-locked). The open stays suppressed below,
                    # so a close NEVER co-emits with an open (structurally no
                    # same-cycle flatten-the-new-legs hazard); the strategy's own
                    # next signal reopens at fresh dte_target once the book is flat
                    # (the organic roll). Retry-by-construction: still-held legs
                    # re-emit this close every cycle until flat.
                    _dte = min(_occ_dte(_o) for _o in _legs)
                    if _dte <= _expiry_threshold:
                        logger.info('regime_blended_sizer.sharpe_cadence: option EXPIRY '
                                    'close for %s (min DTE=%d <= %d; %d held leg(s))',
                                    _underlying, _dte, _expiry_threshold, len(_legs))
                        orders.append({
                            'ticker':                  _underlying,
                            'strategy_id':             '__close_option_expiry__',
                            'direction':               'long',
                            'notional_usd':            0.0,
                            'pct_nav':                 0.0,
                            'shares':                  0,
                            'entry':                   None,
                            'stop':                    None,
                            't1':                      None,
                            't2':                      None,
                            'kelly_final':             0.0,
                            'source_mode':             'sharpe_cadence',
                            'target_usd':              0.0,
                            'current_usd':             0.0,
                            'contributing_strategies': ['__close_option_expiry__'],
                            'flip_action':             None,
                            'action':                  'CLOSE',
                            'instrument_class':        'option',
                            'option_spec':             {'underlying': _underlying, 'structure': 'held_legs'},
                        })
                    continue
                logger.info('regime_blended_sizer.sharpe_cadence: option orphan-close for %s '
                            '(%d held leg(s), no live option target)', _underlying, len(_legs))
                orders.append({
                    'ticker':                  _underlying,
                    'strategy_id':             '__close_option_orphan__',
                    'direction':               'long',
                    'notional_usd':            0.0,
                    'pct_nav':                 0.0,
                    'shares':                  0,
                    'entry':                   None,
                    'stop':                    None,
                    't1':                      None,
                    't2':                      None,
                    'kelly_final':             0.0,
                    'source_mode':             'sharpe_cadence',
                    'target_usd':              0.0,
                    'current_usd':             0.0,
                    'contributing_strategies': ['__close_option_orphan__'],
                    'flip_action':             None,
                    'action':                  'CLOSE',
                    'instrument_class':        'option',
                    'option_spec':             {'underlying': _underlying, 'structure': 'held_legs'},
                })
            # SP-5.3 (C2): suppress opens whose underlying already has held legs.
            _suppressed = sorted({o['ticker'] for o in _opt_orders if str(o['ticker']).upper() in _held})
            if _suppressed:
                logger.info('regime_blended_sizer.sharpe_cadence: option open SUPPRESSED '
                            'for %s — structure already held (SP-5.3 stacking guard)',
                            _suppressed)
                _opt_orders = [o for o in _opt_orders if str(o['ticker']).upper() not in _held]
    orders.extend(_opt_orders)
    return orders


def _select_bracket(candidates: list[dict], dir_sign: int) -> dict:
    """Direction-leader bracket pick. From the contributing-signal pool,
    keep entries with matching direction, then pick the largest-weight
    bracket whose entry/stop/t1 are all populated *and finite* (NaN
    rejected — some strategies write Decimal('NaN') into execution_signals
    when their entry/stop math degenerates). Returns an empty dict if no
    usable bracket exists.
    """
    import math
    def _finite(x) -> bool:
        if x is None:
            return False
        try:
            return math.isfinite(float(x))
        except (TypeError, ValueError):
            return False

    if not candidates:
        return {}
    aligned = [b for b in candidates if b.get('direction') == dir_sign]
    usable  = [b for b in aligned
               if _finite(b.get('entry')) and _finite(b.get('stop'))
               and _finite(b.get('t1'))]
    if not usable:
        return {}
    usable.sort(key=lambda b: float(b.get('weight') or 0.0), reverse=True)
    return usable[0]


# Asset-correlation cap threshold band. Below ~0.50 even loosely-related names
# collapse into one cluster (over-de-grossing); above ~0.95 only literally-
# identical series cluster (no-op). The slider + clamp both live in this band.
_ASSET_CORR_THR_MIN = 0.50
_ASSET_CORR_THR_MAX = 0.95
_ASSET_CORR_THR_DEFAULT = 0.70

# Per-cluster gross cap as a fraction of NAV. 0.20 matches the give-back
# calibration (thr=0.6 → 1.82x→1.31x); band guards operator-pasted garbage.
_ASSET_CORR_CAP_PCT_MIN = 0.05
_ASSET_CORR_CAP_PCT_MAX = 0.50
_ASSET_CORR_CAP_PCT_DEFAULT = 0.22
# Benchmark tickers in the cluster cap (operator ruling 2026-12-04):
#   anchor_counted — SPY takes part in the clustering, is never trimmed, and its
#                    gross is charged against its cluster's cap first (default)
#   anchor_only    — SPY takes part and is never trimmed; the cap binds the
#                    correlated alpha names alone
#   excluded       — legacy spec 2026-08-29 D6: SPY removed before clustering
_ASSET_CORR_BENCH_MODES = ('anchor_counted', 'anchor_only', 'excluded')
_ASSET_CORR_BENCH_MODE_DEFAULT = 'anchor_counted'
ASSET_CORR_BENCH_MODE_KEY = 'asset_corr_bench_mode'


def _asset_corr_bench_mode() -> str:
    """How benchmark tickers enter the asset-correlation cluster cap.
    pipeline_config.asset_corr_bench_mode wins (operator control, re-read every
    cycle), env OPENCLAW_ASSET_CORR_BENCH_MODE is the fallback, then the
    default. Unknown values and any DB error fall to the layer below — this
    can never raise out of the sizer hot path."""
    mode = os.environ.get('OPENCLAW_ASSET_CORR_BENCH_MODE', '').strip().lower()
    if mode not in _ASSET_CORR_BENCH_MODES:
        mode = _ASSET_CORR_BENCH_MODE_DEFAULT
    try:
        import psycopg2
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c:
            with c.cursor() as cur:
                cur.execute("SELECT value FROM pipeline_config WHERE key = %s",
                            (ASSET_CORR_BENCH_MODE_KEY,))
                row = cur.fetchone()
        if row and row[0] is not None:
            v = str(row[0]).strip().lower()
            if v in _ASSET_CORR_BENCH_MODES:
                mode = v
    except Exception:
        pass
    return mode


def _load_asset_corr_cfg(default_thr: float = _ASSET_CORR_THR_DEFAULT,
                         default_cap_pct: float = _ASSET_CORR_CAP_PCT_DEFAULT):
    """Resolve the asset-correlation cap's (enabled, threshold, cap_pct).

    Source precedence: pipeline_config (operator dashboard slider, re-read every
    sizer cycle so a change/kill takes effect next cycle with NO johnbot restart)
    wins; legacy env vars OPENCLAW_ASSET_CORR_CAP / _THR / _CAP_PCT are the
    fallback; then hard defaults. Mirrors _load_lambda's pipeline_config read.

    FAILS OFF: any DB error or absent config leaves the env/default layer, and
    this read can never raise out of the sizer hot path (a risk-reducer silently
    not firing is strictly safer than a DB hiccup throwing mid-sizing). thr is
    clamped to [_ASSET_CORR_THR_MIN, _ASSET_CORR_THR_MAX], cap_pct to
    [_ASSET_CORR_CAP_PCT_MIN, _ASSET_CORR_CAP_PCT_MAX]."""
    # Layer 1 — legacy env gates (preserved as fallback + shadow soak path).
    enabled = os.environ.get('OPENCLAW_ASSET_CORR_CAP') == '1'
    try:
        thr = float(os.environ.get('OPENCLAW_ASSET_CORR_THR', default_thr))
    except (TypeError, ValueError):
        thr = default_thr
    try:
        cap_pct = float(os.environ.get('OPENCLAW_ASSET_CORR_CAP_PCT', default_cap_pct))
    except (TypeError, ValueError):
        cap_pct = default_cap_pct
    # Layer 2 — pipeline_config wins when the row is present (operator control).
    try:
        import psycopg2
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c:
            with c.cursor() as cur:
                cur.execute(
                    "SELECT key, value FROM pipeline_config "
                    "WHERE key IN ('asset_corr_cap_enabled', 'asset_corr_cap_thr', "
                    "'asset_corr_cap_pct')")
                rows = dict(cur.fetchall())
        if 'asset_corr_cap_enabled' in rows:
            enabled = str(rows['asset_corr_cap_enabled']).strip().lower() in ('1', 'true', 'on')
        if 'asset_corr_cap_thr' in rows:
            thr = float(rows['asset_corr_cap_thr'])
        if 'asset_corr_cap_pct' in rows:
            cap_pct = float(rows['asset_corr_cap_pct'])
    except Exception:
        pass  # fail-safe: keep the env/default layer
    if thr != thr:                                   # NaN guard
        thr = default_thr
    if cap_pct != cap_pct:                           # NaN guard
        cap_pct = default_cap_pct
    return (enabled,
            max(_ASSET_CORR_THR_MIN, min(_ASSET_CORR_THR_MAX, thr)),
            max(_ASSET_CORR_CAP_PCT_MIN, min(_ASSET_CORR_CAP_PCT_MAX, cap_pct)))


def _apply_benchmark_corr_removal(target_usd, bench_tickers, nav):
    """Benchmark-correlation removal (operator directive 2026-09-04). Every
    alpha ticker with |corr(t, bench)| >= pipeline_config
    benchmark_corr_removal_thr (default 0.60, same trailing-63d construction
    as the cluster cap) is REMOVED from the targets — held names orphan-close
    downstream, conviction is NOT redirected. Runs only when a benchmark
    ticker carries a nonzero target and is not premarket-vetoed this morning
    (on a veto day the replacement beta is absent, so correlated names are
    kept). Kill: OPENCLAW_BENCH_CORR_REMOVAL=0, or thr outside (0, 1).
    Fail-open: any error returns target_usd unchanged."""
    if os.environ.get('OPENCLAW_BENCH_CORR_REMOVAL', '1') == '0':
        return target_usd
    bench = sorted(t for t in (bench_tickers or ()) if target_usd.get(t))
    if not bench:
        return target_usd
    try:
        from execution import asset_correlation as _ac
        from execution import benchmark_sizing as _bsz
        thr = _bsz.bench_corr_removal_thr()
        if not (0.0 < thr < 1.0):
            return target_usd
        vetoed = _load_premarket_vetoes()
        if any(b in vetoed for b in bench):
            logger.info('bench_corr_removal: benchmark %s premarket-vetoed — '
                        'correlated names kept this cycle',
                        sorted(set(bench) & vetoed))
            return target_usd
        window = int(os.environ.get('OPENCLAW_ASSET_CORR_WINDOW', '63'))
        alpha = [t for t in target_usd if t not in set(bench) and target_usd[t]]
        # Element-wise max |rho| across benchmark tickers (one today: SPY).
        rho: dict = {}
        for b in bench:
            for t, r in _ac.benchmark_corr(alpha, b, window=window).items():
                if abs(r) > abs(rho.get(t, 0.0)):
                    rho[t] = r
        out, removed = _bsz.remove_benchmark_correlated(target_usd, bench[0], rho, thr)
        # remove_benchmark_correlated treats one bench name; re-insert any
        # other benchmark tickers untouched (they are never removal subjects).
        for b in bench:
            if b in target_usd:
                out[b] = target_usd[b]
                removed.pop(b, None)
        gross_removed = sum(abs(v) for v in removed.values())
        logger.info(
            'bench_corr_removal.%s: thr=%.2f bench=%s removed=%d/%d '
            'gross_removed=%.0f (%.1f%% NAV) top=%s',
            'apply', thr, bench, len(removed), len(alpha), gross_removed,
            100.0 * gross_removed / nav if nav else 0.0,
            sorted(((t, round(abs(v)), round(rho.get(t, 0.0), 2))
                    for t, v in removed.items()), key=lambda x: -x[1])[:10])
        return out
    except Exception as e:
        logger.warning('bench_corr_removal failed (%s); fail-open', e)
        return target_usd


def _apply_asset_corr_cap(target_usd, conviction, nav, lam=1.0, exclude=None,
                          pinned=None, pinned_counts=True):
    """Asset-correlation cluster cap (gated, post λ×NAV scaling, dollar terms).
    Enable + threshold resolve via _load_asset_corr_cfg (pipeline_config slider →
    env → default). Per-cluster cap = cap_pct·λ·NAV where λ is the GLOBAL
    position_sizing_lambda the caller passes (operator ruling 2026-08-11:
    the per-regime liquidity_param dampener is a separate de-leverage control,
    unrelated to λ — callers must NOT pass the blended effective lam).
    OPENCLAW_ASSET_CORR_CAP_SHADOW=1 logs the would-be cap without
    changing targets. Disabled (and no shadow) -> identity (no correlation work).
    Fail-open: any error returns target_usd unchanged.

    exclude (spec 2026-08-29 D6, legacy mode): tickers removed from the set
    BEFORE clustering and re-inserted untouched after — they never consume
    cluster budget and never cause alpha releases.

    pinned (operator ruling 2026-12-04, modes anchor_counted / anchor_only):
    benchmark tickers that stay IN the clustering so the alpha names
    correlated with them are capped like any other correlated cluster; the
    pinned names themselves are never trimmed or released (rule C / the beta
    share own their size). pinned_counts=True charges their gross against the
    cluster cap first (see asset_correlation_filter.cap_correlated_clusters).

    The line also carries corr_n (tickers with a correlation row) and
    pairs>=thr (same-direction pairs at/above the threshold) so a cycle that
    reports clusters>=2=0 can be told apart from a cycle whose correlation
    read came back empty."""
    apply_on, corr_thr, cap_pct = _load_asset_corr_cfg()
    shadow_on = os.environ.get('OPENCLAW_ASSET_CORR_CAP_SHADOW') == '1'
    if not (apply_on or shadow_on):
        return target_usd
    exclude = set(exclude or ())
    pinned = {t for t in (pinned or ()) if t not in exclude}
    kept = {t: v for t, v in target_usd.items() if t in exclude}
    work = {t: v for t, v in target_usd.items() if t not in exclude}
    if not work:
        return target_usd
    try:
        from execution import asset_correlation as _ac
        from execution import asset_correlation_filter as _acf
        window = int(os.environ.get('OPENCLAW_ASSET_CORR_WINDOW', '63'))
        corr = _ac.price_return_corr(list(work), window=window)
        capped, audit = _acf.cap_correlated_clusters(
            work, conviction, corr, nav, cap_pct=cap_pct, corr_thr=corr_thr,
            lam=lam, pinned=pinned, pinned_counts=pinned_counts)
        _sgn = {t: (1 if v > 0 else -1) for t, v in work.items()}
        pairs_at_thr = sum(
            1 for a in corr for b in corr[a]
            if a < b and a in _sgn and b in _sgn and _sgn[a] == _sgn[b]
            and abs(corr[a][b]) >= corr_thr)
        logger.info(
            'asset_corr_cap.%s: thr=%.2f cap_pct=%.2f lam=%.2f cap_usd=%.0f excluded=%s '
            'pinned=%s counted=%s corr_n=%d pairs>=thr=%d '
            'clusters>=2=%d gross %.0f->%.0f released=%.0f %s',
            'apply' if apply_on else 'shadow', corr_thr, cap_pct, lam,
            cap_pct * lam * nav, sorted(exclude),
            sorted(pinned), bool(pinned_counts) if pinned else '-', len(corr), pairs_at_thr,
            sum(1 for c in audit['clusters'] if len(c['members']) >= 2),
            audit['total_gross_before'], audit['total_gross_after'], audit['released_usd'],
            [(c['members'], round(c['gross_before']), round(c['gross_after']))
             for c in audit['clusters'] if c['released'] or c['trimmed']][:10])
        if not apply_on:
            return target_usd
        out = dict(capped)
        out.update(kept)
        return out
    except Exception as e:
        logger.warning('asset_corr_cap failed (%s); fail-open', e)
        return target_usd


def _choose_bracket(candidates: list[dict], dir_sign: int,
                    ortho_groups: dict | None, sharpe_by_strat: dict,
                    bench_ids: set | None = None) -> dict:
    """Gate decision for the bracket attached to an emission.
    Benchmark sleeve first (2026-09-10): when `bench_ids` names the sleeve
    strategies and one of them contributes a usable (finite, direction-aligned)
    bracket, that bracket wins outright — ahead of stacking and the max-weight
    pick — so buy-and-hold beta is never protected by an alpha strategy's ATR
    stop. Falls through to the legacy rules when no usable sleeve bracket
    exists or the kill switch is set.
    OPENCLAW_STRATEGY_BRACKET_STACK ON + block substrate present -> stacked bracket
    (falls back to the legacy max-weight _select_bracket if stacking yields nothing).
    OFF (or no substrate) -> _select_bracket, byte-identical to legacy.
    Under ORTHO_SHADOW (and stacking OFF) it logs the would-be stacked bracket."""
    if bench_ids and _bench_sleeve_bracket_on():
        sleeve = _select_bracket([b for b in candidates if b.get('sid') in bench_ids],
                                 dir_sign)
        if sleeve:
            return sleeve
    if ortho_groups and _ortho_enabled('OPENCLAW_STRATEGY_BRACKET_STACK'):
        from execution import bracket_stacking as _bs
        stacked = _bs.stacked_bracket(candidates, dir_sign,
                                      ortho_groups['block_map'], sharpe_by_strat)
        if stacked:
            return stacked
    selected = _select_bracket(candidates, dir_sign)
    if ortho_groups and _ortho_enabled('OPENCLAW_STRATEGY_ORTHO_SHADOW') \
            and not _ortho_enabled('OPENCLAW_STRATEGY_BRACKET_STACK'):
        try:
            from execution import bracket_stacking as _bs
            shadow_b = _bs.stacked_bracket(candidates, dir_sign,
                                           ortho_groups['block_map'], sharpe_by_strat)
            if shadow_b:
                logger.info(
                    'bracket_stack.shadow: selected(stop=%.2f t1=%.2f) vs '
                    'stacked(stop=%.2f t1=%.2f n=%d) %s',
                    float(selected.get('stop') or 0.0), float(selected.get('t1') or 0.0),
                    shadow_b['stop'], shadow_b['t1'], shadow_b['n_blocks'], shadow_b['why'])
        except Exception as _e:
            logger.warning('bracket_stack.shadow failed (%s)', _e)
    return selected
