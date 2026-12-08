"""Apply a per-(strategy, regime) stop/target override to a signal bracket.

Single shared implementation imported by both the backtest (unified_backtest)
and live execution (engine). Gated by OPENCLAW_BACKTEST_COUPLED_RECS: when the
gate is OFF, resolve_override() always returns None and brackets are untouched
(byte-identical to pre-coupling behaviour).

Override semantics: ABSOLUTE-REPLACE. stop_pct / target_pct are flat distances
from entry (fractions). Long: stop=entry*(1-stop_pct), target=entry*(1+target_pct);
mirrored for short.

Scale semantics (multiplicative, mc-stage2): stop_scale / target_scale multiply
the leg's distance from entry — the absolute stop_pct/target_pct distance when
set, else the signal's own distance. NULL/absent ⇒ ×1 (the leg is computed by
the exact pre-scale expression). A non-finite or ≤ 0 scale is ignored with one
log line; a leg whose own level is missing (≤ 0 / non-finite) is not scaled; a
scale that would put the leg at a non-positive level (scaled distance ≥ 100 %
on the downside leg) is ignored for that leg with one log line. Warnings are
deduplicated per (key, value) per process.
"""
from __future__ import annotations
import logging
import math
import os
from typing import Optional

logger = logging.getLogger(__name__)

GATE_ENV = 'OPENCLAW_BACKTEST_COUPLED_RECS'
_WARNED: set = set()


def _warn_once(key: str, raw, msg: str) -> None:
    tag = (key, repr(raw), msg)
    if tag in _WARNED:
        return
    _WARNED.add(tag)
    logger.warning('regime_param_override: ignoring %s=%r (%s)', key, raw, msg)


def gate_on() -> bool:
    return os.environ.get(GATE_ENV) == '1'


def direction_sign(direction) -> int:
    """Normalize a Signal.direction to +1 (long) / -1 (short) / 0 (skip).

    MUST stay in sync with the backtest normalizer
    `src/backtest/unified_backtest.py:_signal_to_long_short` — both live
    override application and backtest simulation classify direction the same
    way, or backtest↔live parity breaks. Mapping (mirrored exactly):
        LONG | BUY  | BUY_VOL  → +1
        SHORT | SELL | SELL_VOL → -1
        None / FLAT / unknown   →  0  (backtest skips these trades)
    """
    if direction is None:
        return 0
    u = str(direction).strip().upper()
    if u in ('LONG', 'BUY', 'BUY_VOL'):
        return 1
    if u in ('SHORT', 'SELL', 'SELL_VOL'):
        return -1
    return 0


def resolve_override(strategy_id: str, regime_state: str, *,
                     injected: Optional[dict] = None) -> Optional[dict]:
    """Return {'stop_pct'?, 'target_pct'?, 'stop_scale'?, 'target_scale'?} or None.
    - gate OFF → None.
    - injected map ({regime: {stop_pct, target_pct, stop_scale, target_scale}})
      → use it, ignore DB; a regime absent from the map gets NO override.
    - injected None → read persisted strategy_regime_params via regime_param_resolver.
    """
    if not gate_on():
        return None
    if injected is not None:
        row = injected.get(regime_state)
        return dict(row) if row else None
    from execution import regime_param_resolver as rpr
    stop = rpr.stop_pct_override(strategy_id, regime_state)
    target = rpr.target_pct_override(strategy_id, regime_state)
    stop_scale = rpr.stop_scale_override(strategy_id, regime_state)
    target_scale = rpr.target_scale_override(strategy_id, regime_state)
    out = {}
    if stop is not None:
        out['stop_pct'] = stop
    if target is not None:
        out['target_pct'] = target
    if stop_scale is not None:
        out['stop_scale'] = stop_scale
    if target_scale is not None:
        out['target_scale'] = target_scale
    return out or None


def _valid_scale(override: dict, key: str) -> Optional[float]:
    """The override's finite, > 0 scale for `key`; None when absent. A bad
    value is ignored with one warning (never a NaN level downstream)."""
    raw = override.get(key)
    if raw is None:
        return None
    try:
        v = float(raw)
    except (TypeError, ValueError):
        v = float('nan')
    if not math.isfinite(v) or v <= 0:
        _warn_once(key, raw, 'must be finite and > 0')
        return None
    return v


def _positive_or_none(level: float, key: str, raw) -> Optional[float]:
    """The scaled level, or None (scale ignored for this leg) when it is not
    a finite positive price."""
    if math.isfinite(level) and level > 0:
        return level
    _warn_once(key, raw, 'scaled distance >= 100% gives a non-positive level')
    return None


def apply_override(*, entry_price: float, direction: int,
                   stop_loss: float, target_1: float,
                   override: Optional[dict]) -> tuple[float, float]:
    """Return (stop_loss, target_1) after applying the override (or unchanged
    when override is None / a leg absent). direction: +1 long, -1 short."""
    if not override:
        return stop_loss, target_1
    s, t = stop_loss, target_1
    sp = override.get('stop_pct')
    tp = override.get('target_pct')
    ss = _valid_scale(override, 'stop_scale')
    ts = _valid_scale(override, 'target_scale')
    if sp is not None:
        scaled = None
        if ss is not None:
            scaled = _positive_or_none(
                entry_price * (1 - sp * ss) if direction > 0 else entry_price * (1 + sp * ss),
                'stop_scale', override.get('stop_scale'))
        if scaled is None:
            s = entry_price * (1 - sp) if direction > 0 else entry_price * (1 + sp)
        else:
            s = scaled
    elif ss is not None and math.isfinite(s) and s > 0:
        # signed own distance: a wrong-side stop stays wrong-side
        dist = direction * (entry_price - s)
        scaled = _positive_or_none(entry_price - direction * dist * ss,
                                   'stop_scale', override.get('stop_scale'))
        if scaled is not None:
            s = scaled
    if tp is not None:
        scaled = None
        if ts is not None:
            scaled = _positive_or_none(
                entry_price * (1 + tp * ts) if direction > 0 else entry_price * (1 - tp * ts),
                'target_scale', override.get('target_scale'))
        if scaled is None:
            t = entry_price * (1 + tp) if direction > 0 else entry_price * (1 - tp)
        else:
            t = scaled
    elif ts is not None and math.isfinite(t) and t > 0:
        dist = direction * (t - entry_price)
        scaled = _positive_or_none(entry_price + direction * dist * ts,
                                   'target_scale', override.get('target_scale'))
        if scaled is not None:
            t = scaled
    return s, t
