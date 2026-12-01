"""Strategies-tagged check: the activation bench rows exist and are complete.

Since 2026-12-01 (operator ruling) the sizer's rule C comparator and the
benchmark sleeves' conviction are pipeline_config.strategy_activation_bench_sharpe
(equity/ETP/option classes) and strategy_activation_bench_sharpe_crypto (crypto),
with NO fallback: a missing row or regime makes execution.benchmark_sizing.
sizing_comparator return None, rule C is skipped for that class and the sizer
sizes on raw S_adj. That is a maintenance defect, not a sizing mode — the rows
are stamped by every successful `activation_assigner --all` apply (daily 15:00
ET `activation` step, weekly Mon 00:00 ET), so the fix is to run it.

Precedence: DB unavailable -> SKIP; a row missing or any canonical regime
non-finite -> FAIL (names the key/regimes); the crypto row missing while the
manifest has no crypto strategies -> PASS (nothing reads it); else PASS.
"""
from __future__ import annotations
import contextlib
import json
import math
import os
from pathlib import Path

from ..registry import check
from ..types import Status

CANONICAL = ('LOW_VOL', 'TRANSITIONING', 'HIGH_VOL', 'CRISIS')
KEYS = {'equity': 'strategy_activation_bench_sharpe',
        'crypto': 'strategy_activation_bench_sharpe_crypto'}
MANIFEST = Path(__file__).resolve().parents[3] / 'src' / 'strategies' / 'manifest.json'


def _rows() -> dict:
    import psycopg2
    with contextlib.closing(psycopg2.connect(os.environ['POSTGRES_URI'], connect_timeout=5)) as conn:
        with conn, conn.cursor() as cur:
            cur.execute('SELECT key, value FROM pipeline_config WHERE key = ANY(%s)', (list(KEYS.values()),))
            return {k: v for k, v in cur.fetchall()}


def _manifest_has_crypto() -> bool:
    try:
        strategies = json.loads(MANIFEST.read_text()).get('strategies', {}) or {}
        return any((r or {}).get('instrument_class') == 'crypto' and (r or {}).get('state') in ('live', 'monitoring')
                   for r in strategies.values())
    except Exception:
        return True   # unknown ⇒ demand the row


def _missing_regimes(raw) -> list:
    try:
        d = raw if isinstance(raw, dict) else json.loads(raw)
    except Exception:
        return list(CANONICAL)
    out = []
    for r in CANONICAL:
        v = d.get(r) if isinstance(d, dict) else None
        try:
            ok = v is not None and math.isfinite(float(v))
        except (TypeError, ValueError):
            ok = False
        if not ok:
            out.append(r)
    return out


@check(name='activation_bench_rows', tags=['strategies', 'pipeline'], requires=['db'])
def _activation_bench_rows():
    """FAIL when the rule C comparator rows are missing/incomplete (no fallback exists)."""
    try:
        rows = _rows()
    except Exception as e:  # noqa: BLE001
        return Status.SKIP, f'pipeline_config unreadable: {type(e).__name__}: {str(e)[:80]}'
    problems = []
    for cls, key in KEYS.items():
        if key not in rows or rows[key] is None:
            if cls == 'crypto' and not _manifest_has_crypto():
                continue
            problems.append(f'{key} MISSING')
            continue
        bad = _missing_regimes(rows[key])
        if bad:
            problems.append(f'{key} lacks {",".join(bad)}')
    if problems:
        return Status.FAIL, ('; '.join(problems) + ' — rule C/sleeve conviction has NO fallback: run '
                             'python3 -m backtest.activation_assigner --all to restamp')[:200]
    return Status.PASS, 'equity + crypto activation bench rows present, all 4 regimes finite'
