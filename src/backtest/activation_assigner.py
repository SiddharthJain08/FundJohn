#!/usr/bin/env python3
"""src/backtest/activation_assigner.py — Strategy Activation backend.

Derives per-(strategy, regime) SIZER eligibility (`strategy_regime_params.
eligible` — the column `strategy_weights._load_active_strategies` reads)
from each strategy's latest `primary_window=TRUE` unified_backtest run.

Design: docs/archive/superpowers/specs/2026-07-05-strategy-activation-slider-design.md
(superseded) → docs/specs/2026-09-25-activation-bench-relative-spec.md (RULED,
current). Operator directive (2026-09-25, verbatim): "remove the activation
slider entirely and instead activate in regime if strategy sharpe is >= to
beta_spy, so around the same in low vol but looser in transitioning/high vol
and tighter in crisis." Rule (spec §1, §5-A/B):
  eligible[r] = QUALIFIES[r] AND (sharpe[r] >= bench[r]              if the cell is NOT
                                   currently eligible in strategy_regime_params
                                   else sharpe[r] >= bench[r] - ACTIVATION_HYSTERESIS)
  where QUALIFIES[r] is the shared per-regime promotion/activation rule
  (backtest.regime_qualification / promotion_service.js judgeRegimeSleeve):
      sharpe[r] STRICTLY > 0
      AND max_dd_pct[r] <= class ceiling (equity/etp 20, option 30, crypto 70)
      AND trade_count[r] >= 100
  bench[r] = S_beta_spy's (registry `parameters.benchmark_sleeve=true`; the
             literal 'S_beta_spy' only if that lookup fails)
             strategy_backtest_regimes.sharpe for regime r from ITS latest
             primary_window run (see load_bench_sharpe). Fail-safe per
             regime (spec §2): missing sleeve run/row → the last-applied
             vector in pipeline_config.strategy_activation_bench_sharpe;
             neither → DEFAULT_MIN_SHARPE (0.5) + a WARN naming the regime.
             Never widens to "everything eligible". ACTIVATION_HYSTERESIS =
             0.10: a cell that is ALREADY eligible keeps that state until
             sharpe drops a full 0.10 below bench (spec §5-B); the class
             gate legs (>0, DD, trades) are never hysteretic — any of them
             failing deactivates immediately. Instrument class comes from
             the manifest (default equity).
  Benchmark sleeves (registry `parameters.benchmark_sleeve`) are always
  eligible in all four regimes (Amendment 1 D-D1) — the bench rule never
  touches them.

  The `threshold` parameter/CLI flag (`--min-sharpe`)/`pipeline_config.
  strategy_activation_min_sharpe` slider is REMOVED as of Task 2 of that
  spec (2026-09-25): `compute_eligible`/`apply_one` no longer accept a
  `threshold` argument at all (a stale positional call raises TypeError,
  not a silent no-op), `get_activation_threshold`/`CONFIG_KEY` are gone,
  and `main()`'s printed header/summary lines display the LOW_VOL bench
  value under the same `threshold=` token for back-compat with anything
  still reading it (byte-shape pinned by activation_preview.js). The
  `pipeline_config.strategy_activation_min_sharpe` row itself is left in
  place, unread (append-only, CLAUDE.md core invariant). The min-TRADES
  slider (`strategy_activation_min_trades`) is UNCHANGED and still reads
  from pipeline_config below.

Unlike the legacy manifest-writing `eligibility_assigner` (which REFUSES to
wipe `eligible_regimes` to empty), this deriver is authoritative for the
LIVE sizer store and DOES set all 4 canonical regimes to eligible=FALSE
when zero regimes clear the bar (auto-dormancy, operator-approved). Manifest
/ registry status is left completely untouched — a strategy can sit
`state=live` with all 4 regimes dormant simultaneously until a later
re-backtest lifts a regime back over threshold.

Only strategies with a latest `primary_window=TRUE` run that ALSO has
>=1 `strategy_backtest_regimes` child row are touched. A strategy with a
`primary_window` row but zero regime rows (malformed/partial backtest
write) is treated the same as "no run at all": SKIPPED, not wiped. A
strategy with no `primary_window` run whatsoever is likewise skipped.
Skipped strategies' `strategy_regime_params` rows are left byte-identical.

Upsert pattern matched verbatim from `src/strategies/eligibility_manager.
py` (~line 158, `set_params`) and `src/channels/api/server.js` (~line
1595, the picker's `strategy_regime_params` sync): same 4-column INSERT +
`ON CONFLICT (strategy_id, regime_state) DO UPDATE SET eligible, set_at,
set_by`, paired with an audit row in `strategy_regime_param_changes`. The
no-op write guard mirrors server.js's `if (before && before.eligible ===
isElig) continue;` EXACTLY: a write is skipped only when a prior row
EXISTS and already matches — a strategy/regime with no prior row always
gets an explicit write (even eligible=False) so eligibility is fully
determined for all 4 canonical regimes, never left implicit-by-omission.

CLI:
  python3 -m backtest.activation_assigner --strategy-id S_xxx [--dry-run] [--min-trades N] [--notify]
  python3 -m backtest.activation_assigner --all [--dry-run] [--min-trades N] [--notify] [--trigger LABEL]

--dry-run computes the full prior->new diff and prints it but performs NO
database writes whatsoever (the write helper is never called).
--notify (default OFF, so tests/dry-runs stay silent) posts the newly-
dormant + net-change summary to #botjohn-log via the existing webhook
lookup pattern (`agent_registry.webhook_urls->>'botjohn-log'`), mirroring
`regime_blended_sizer._post_corr_cumsharpe_log` / `fold_report.py`.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import psycopg2
import psycopg2.extras

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))

from backtest.regime_qualification import class_thresholds, dd_leg_passes  # noqa: E402

CANONICAL_REGIMES = ('LOW_VOL', 'TRANSITIONING', 'HIGH_VOL', 'CRISIS')

# pipeline_config.strategy_activation_min_sharpe (the removed "min-Sharpe
# slider", Task 2 of spec 2026-09-25-activation-bench-relative) is no
# longer read anywhere in this module. The row itself is left in place
# (append-only, CLAUDE.md core invariant) -- just unread. DEFAULT_MIN_SHARPE
# below is unrelated: it is tier 3 of the BENCH fail-safe (spec §2), not
# the old slider's default.
DEFAULT_MIN_SHARPE = 0.5

# Activation bench-relative (spec 2026-09-25-activation-bench-relative-spec.md
# §1, §2, §5-A/B; replaces the `sharpe >= threshold` leg above). ACTIVATION_
# HYSTERESIS is the deactivate-only band: a currently-eligible cell keeps its
# state until sharpe falls a full 0.10 below bench (never widens activation --
# the ACTIVATE edge is always the strict `sharpe >= bench` comparison).
ACTIVATION_HYSTERESIS = 0.10
# Fail-safe tier 2 (spec §2): the last-applied bench vector, persisted by
# every successful --all apply so a later run with a missing/stale sleeve
# backtest still has a real comparator instead of falling straight to
# DEFAULT_MIN_SHARPE for every regime.
CONFIG_KEY_BENCH_SHARPE = 'strategy_activation_bench_sharpe'
# Per-class bench (2026-11-18 btc-sleeve-floor-and-class-bench, Task 4): the
# tier-2 fail-safe vector for CRYPTO-class strategies, stamped from the crypto
# sleeve's (S_beta_btc) run. Crypto never falls back to the equity key above.
CONFIG_KEY_BENCH_SHARPE_CRYPTO = 'strategy_activation_bench_sharpe_crypto'
# Registry `strategy_registry.parameters ->> 'benchmark_sleeve' = 'true'`
# parameter key (same key execution.benchmark_sleeve.PARAM_KEY reads) and the
# literal sleeve id used ONLY when that registry lookup fails or returns
# nothing (spec §1: "sleeve id ... not hard-coded; fall back to the literal
# only if the registry lookup fails").
BENCH_SLEEVE_PARAM_KEY = 'benchmark_sleeve'
# Audit rule for a cell forced OFF by a current Monte Carlo `fail` verdict.
MC_FAIL_RULE = 'mc_verdict_fail'
# Operator hold (2026-12-09): pipeline_config.activation_operator_hold = JSON
# list of {"strategy_id", "reason", "until_run_after": ISO timestamp}. While the
# strategy's latest primary_window run was created (run_at) AT OR BEFORE
# until_run_after -- or the field is absent -- ALL its regime cells are forced
# ineligible (audit rule 'operator_hold'), whatever the bench/MC verdict says.
# A newer primary run releases the hold by itself. Optional per-entry
# "require_config": {key: value, ...} -- the newer run releases the hold only if
# its config_json carries every key with exactly that value (key absent = no
# release), e.g. {"event_sameday_visible": false} so a run made on pre-fix code
# or under the kill switch cannot release a look-ahead hold. See load_operator_holds.
OPERATOR_HOLD_KEY = 'activation_operator_hold'
OPERATOR_HOLD_RULE = 'operator_hold'
BENCH_SLEEVE_FALLBACK_ID = 'S_beta_spy'
BENCH_SLEEVE_CLASS_KEY = 'instrument_class'   # registry parameters key; absent = equity
# min_trades resolution order (most specific wins):
#   explicit min_trades= / --min-trades  >  pipeline_config  >  class gate (100)
# The pipeline_config key makes the sample-size floor dashboard-adjustable, like
# its min-Sharpe sibling (operator directive 2026-07-16): it was previously
# reachable only from the shared per-regime gate (regime_qualification
# class_thresholds → 100) or a CLI flag, so tuning it needed a code change.
# The old fixed MIN_TRADES=20 is retired.
CONFIG_KEY_MIN_TRADES = 'strategy_activation_min_trades'
# 2026-12-01 (operator): crypto-class strategies get their OWN min-trades and
# excess sliders. Resolution per class: crypto key > equity key > class gate
# (min_trades) / 0.0 (excess) — an unset crypto row inherits the equity
# slider, so the day the keys were introduced nothing changed.
CONFIG_KEY_MIN_TRADES_CRYPTO = 'strategy_activation_min_trades_crypto'

# Activation EXCESS slider (spec Amendment 1, docs/specs/2026-09-25-
# activation-bench-relative-spec.md §8, operator-ruled 2026-09-27): a single
# global scalar added to the bench vector before the activate/deactivate
# comparison (threshold[r] = bench[r] + excess). Default 0.0 reproduces the
# §1/§5 bench-only rule byte-for-byte. Unlike CONFIG_KEY_MIN_TRADES/bench,
# this is NOT per-regime and has no fail-safe tiering of its own -- missing/
# malformed/non-finite always resolves to 0.0 (see get_activation_excess).
EXCESS_KEY = 'strategy_activation_excess_sharpe'
EXCESS_KEY_CRYPTO = 'strategy_activation_excess_sharpe_crypto'

ACTOR = 'activation_assigner'

# Last-applied marker (2026-08-22). Stamped by every NON-dry-run `--all` run
# that finished with zero per-strategy errors, so the daily compute chain's
# `activation` step (src/execution/activation_apply.py) can tell whether a
# dashboard slider (min-Sharpe / min-trades) moved since eligibility was last
# derived — if it did, the step re-runs this assigner + a weights rebuild
# BEFORE `signals`, so a slider change always takes effect at the next daily
# cycle instead of waiting for the Mon 00:00 ET weekly refresh. The weekly and
# Sunday-finale runs stamp it too, so a slider already applied by them is not
# re-applied the same day. pipeline_config.updated_at (server clock) is the
# comparison timestamp; the JSON value is for humans + the dashboard.
LAST_APPLIED_KEY = 'strategy_activation_last_applied'


def stamp_last_applied(conn, min_trades, activated: int,
                       deactivated: int, trigger: str = 'manual',
                       bench_sharpe: Optional[dict] = None,
                       bench_run_id=None,
                       bench_regime_source: Optional[dict] = None,
                       excess: Optional[float] = None,
                       bench_by_class: Optional[dict] = None,
                       excess_by_class: Optional[dict] = None,
                       min_trades_by_class: Optional[dict] = None) -> bool:
    """Upsert the last-applied marker. Non-fatal: returns False (and logs)
    on any failure — a marker miss only costs one redundant (idempotent)
    re-apply at the next daily cycle, never a trading day.

    The `threshold` parameter/JSON key (the retired min-Sharpe slider's
    closest single-number analog, LOW_VOL bench -- kept through Task 1 for
    old readers) is REMOVED as of Task 2 (spec 2026-09-25-activation-
    bench-relative §3): bench_sharpe already carries LOW_VOL (and every
    other regime), so the redundant scalar added nothing once nothing
    reads it as "the slider" anymore.

    bench_sharpe/bench_run_id (spec §2): the full per-regime comparator
    vector and the S_beta_spy run it came from, so a later run (execution.
    activation_apply's pending check) can tell whether the sleeve's
    primary run is newer than what was last applied. The hysteresis band
    itself is stored alongside the vector (spec §5-B: "stored with the
    vector in the last-applied stamp") as `bench_hysteresis` --
    ACTIVATION_HYSTERESIS is a code constant today, not
    dashboard-adjustable, but the stamp is the audit trail an operator
    reads to know what band was actually in force for a given apply.

    bench_regime_source (F1-c, fix round 1): load_bench_sharpe's per-regime
    provenance ({regime: 'sleeve'|'pipeline_config'|'default'}) for THIS
    apply's bench_sharpe vector -- lets a later reader (the dashboard bench
    card) tell WHICH regimes were a live sleeve observation vs a degraded
    fallback at apply time, distinct from whether the marker AS A WHOLE
    predates the bench rule (benchCardPayload's `source` field, unrelated).

    excess (spec Amendment 1 §8): the global scalar slider actually in
    force for THIS apply (get_activation_excess, or the --excess override
    on a dry-run -- though a dry-run never reaches this function). None
    (an older direct caller that doesn't pass it, or a pre-Amendment-1
    stamp) is written explicitly rather than omitted, mirroring
    bench_regime_source's own back-compat convention above -- a reader
    (the dashboard excess card) treats a missing/null key the same as 0.0
    (the rule was bench-only before this amendment, i.e. excess=0).

    bench_by_class (Task 4, 2026-11-18): per-class comparators other than
    the equity one above, e.g. {'crypto': {'sleeve_id', 'bench_sharpe',
    'bench_run_id', 'bench_regime_source'}}. The key is written ONLY when
    given -- an equity-only apply's payload is byte-identical to before."""
    data = {
        'min_trades': min_trades,
        'activated_cells': int(activated),
        'deactivated_cells': int(deactivated),
        'trigger': trigger,
        'actor': ACTOR,
        'bench_sharpe': bench_sharpe,
        'bench_run_id': bench_run_id,
        'bench_regime_source': bench_regime_source,
        'bench_hysteresis': ACTIVATION_HYSTERESIS,
        'excess': excess,
    }
    if bench_by_class is not None:
        data['bench_by_class'] = bench_by_class
    # 2026-12-01: per-class sliders. Written ONLY when given (a crypto-aware
    # apply) — an equity-only apply's payload is unchanged.
    if excess_by_class is not None:
        data['excess_by_class'] = excess_by_class
    if min_trades_by_class is not None:
        data['min_trades_by_class'] = min_trades_by_class
    payload = json.dumps(data, sort_keys=True)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO pipeline_config (key, value, description, updated_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (key) DO UPDATE
               SET value = EXCLUDED.value, updated_at = NOW()
            """,
            (LAST_APPLIED_KEY, payload,
             'Stamped by activation_assigner after each non-dry-run --all apply '
             '(weekly Mon 00:00 ET, Sunday finale, or the daily-cycle activation '
             'step). updated_at = when eligibility was last derived; the daily '
             'activation step re-applies when the min-trades row or the '
             'benchmark sleeve\'s primary backtest run is newer than this.'))
        conn.commit()
        cur.close()
        return True
    except Exception as e:  # pragma: no cover - defensive
        _log(f'WARNING: could not stamp {LAST_APPLIED_KEY}: {e}')
        try:
            conn.rollback()
        except Exception:
            pass
        return False


def stamp_bench_sharpe_config(conn, bench: dict, regime_source: Optional[dict] = None, *,
                              key: str = CONFIG_KEY_BENCH_SHARPE) -> bool:
    """Persist the resolved bench vector to pipeline_config (spec §2 tier 2
    fail-safe): a later run whose sleeve primary_window run is missing or
    stale falls back to THIS vector instead of jumping straight to
    DEFAULT_MIN_SHARPE for every regime. Same non-fatal contract as
    stamp_last_applied -- called at the identical gate (--all, non-dry-run,
    zero per-strategy errors).

    regime_source: load_bench_sharpe's per-regime provenance
    ({regime: 'sleeve'|'pipeline_config'|'default'}). A regime resolved via
    DEFAULT_MIN_SHARPE THIS run must NOT be written back as if it were a
    real observation -- otherwise the next run reads 0.5 back as a
    legitimate pipeline_config-sourced value instead of hitting tier 3 and
    WARNing again, silencing the fail-safe after exactly one degraded
    apply.

    Review carry-over (2026-09-25 Task 1 review): a regime resolved via
    the tier-2 pipeline_config fallback THIS run must also not be
    re-persisted -- this row's own `updated_at` would refresh to NOW(),
    making a value that is really just being copied forward look like a
    fresh observation forever, which would mask a sleeve backtest that has
    been missing for weeks. The naive fix (persist only sleeve-sourced
    regimes) would instead silently DROP the tier-2 regime from the stored
    JSON row on THIS write (the INSERT/UPDATE replaces the whole value
    column, it doesn't merge) -- demoting it straight to tier-3/DEFAULT on
    the very next run, a bigger behavior change than "don't touch the
    timestamp". So: if ANY regime this run is pipeline_config-sourced, the
    write is skipped ENTIRELY (returns False, logged) and the existing row
    -- vector and updated_at both -- is left exactly as it was. Only when
    every present regime is sleeve-sourced (or default-sourced, which is
    excluded from the payload) does a write happen at all; if that leaves
    nothing to write (every regime defaulted this run), the write is also
    skipped (returns False, logged). regime_source=None (back-compat
    direct callers) persists `bench` as-is, no filtering.

    key (Task 4, 2026-11-18): CONFIG_KEY_BENCH_SHARPE (equity, default) or
    CONFIG_KEY_BENCH_SHARPE_CRYPTO (the crypto sleeve's vector) -- same
    skip rules either way."""
    to_write = bench
    if regime_source is not None:
        if any(src == 'pipeline_config' for src in regime_source.values()):
            _log(f'{key}: skipping write -- at least one regime this run '
                 f'is tier-2 (pipeline_config)-sourced; re-persisting it would refresh its '
                 f'updated_at and make a stale fallback look like a fresh observation. '
                 f'Leaving the existing row in place.')
            return False
        to_write = {r: v for r, v in bench.items() if regime_source.get(r) == 'sleeve'}
        if not to_write:
            _log(f'{key}: nothing to persist (every regime this run '
                 f'came from DEFAULT_MIN_SHARPE)')
            return False
    if key == CONFIG_KEY_BENCH_SHARPE_CRYPTO:
        desc = ("Last-applied S_beta_btc (crypto benchmark sleeve) per-regime Sharpe "
                'vector: tier-2 fail-safe for CRYPTO-class strategies only (never '
                'read for equity, and crypto never reads the equity row). Written '
                'by activation_assigner on every successful --all non-dry-run apply '
                'that built a crypto vector. Regimes resolved via DEFAULT_MIN_SHARPE '
                'are excluded -- see stamp_bench_sharpe_config docstring.')
    else:
        desc = ("Last-applied S_beta_spy per-regime Sharpe vector (spec "
                '2026-09-25-activation-bench-relative-spec.md §2 tier 2 fail-safe): '
                "used by a later run when it cannot read the benchmark sleeve's "
                'primary_window strategy_backtest_regimes rows. Written by '
                'activation_assigner on every successful --all non-dry-run apply. '
                'Regimes resolved via DEFAULT_MIN_SHARPE are excluded -- see '
                'stamp_bench_sharpe_config docstring.')
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO pipeline_config (key, value, description, updated_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (key) DO UPDATE
               SET value = EXCLUDED.value, updated_at = NOW()
            """,
            (key, json.dumps(to_write, sort_keys=True), desc))
        conn.commit()
        cur.close()
        return True
    except Exception as e:  # pragma: no cover - defensive
        _log(f'WARNING: could not stamp {key}: {e}')
        try:
            conn.rollback()
        except Exception:
            pass
        return False


def _load_instrument_classes() -> dict:
    """sid → instrument_class from the manifest (default equity). Read once
    per process; a missing/unreadable manifest degrades to all-equity, which
    only loosens nothing (equity has the tightest DD ceiling)."""
    try:
        m = json.loads((ROOT / 'src' / 'strategies' / 'manifest.json').read_text())
        return {sid: (rec.get('instrument_class') or 'equity')
                for sid, rec in (m.get('strategies') or {}).items()}
    except Exception:
        return {}


# Module-level buffer of this run's WARN-prefixed lines (fix round 1,
# F1-b): lets main() hand every WARN emitted during the run -- degraded
# tier-2/tier-3 bench fallback, a multi-sleeve registry, a non-finite
# sleeve sharpe -- to the #botjohn-log notify post below, not just the
# summary line. Not read by anything else: activation_preview.js's own
# WARN_RE scans the assigner's raw stdout independently. Cleared at the
# top of main() so repeated in-process calls (tests) never leak warnings
# from one run into the next.
_WARN_LINES: list = []


def _log(msg: str) -> None:
    line = f'[activation_assigner] {msg}'
    print(line, flush=True)
    if msg.startswith('WARN: '):
        _WARN_LINES.append(line)


# ── Config accessor ─────────────────────────────────────────────────────────
# get_activation_threshold (read strategy_activation_min_sharpe -- the
# retired min-Sharpe slider) was REMOVED here (Task 2, spec 2026-09-25-
# activation-bench-relative §3): the eligibility rule no longer reads a
# scalar slider at all, it reads the bench vector (load_bench_sharpe). The
# pipeline_config row itself is left in place, unread (append-only).
def get_activation_min_trades(cur, instrument_class: str = 'equity') -> Optional[int]:
    """Read strategy_activation_min_trades from pipeline_config.

    instrument_class='crypto' (2026-12-01) reads CONFIG_KEY_MIN_TRADES_CRYPTO
    first and falls back to the equity key when that row is unset/invalid.

    Returns None when unset/unreadable, which makes compute_eligible fall back to
    the per-class gate (regime_qualification.class_thresholds → 100). Fail-SAFE
    direction matters: a malformed value must defer to the class floor, never
    loosen to 0 — a 0 floor would activate regimes on a 1-trade sample.

    0 IS honoured when explicitly configured (a deliberate "no sample floor"),
    which is why this returns Optional[int] rather than using 0 as the sentinel.
    Negative values are rejected (they would activate everything).

    Same transaction caveat as get_activation_threshold: callers must rollback
    after a failure before further statements.
    """
    keys = ([CONFIG_KEY_MIN_TRADES_CRYPTO, CONFIG_KEY_MIN_TRADES]
            if str(instrument_class or 'equity').lower() == 'crypto' else [CONFIG_KEY_MIN_TRADES])
    for key in keys:
        try:
            cur.execute("SELECT value FROM pipeline_config WHERE key=%s", (key,))
            row = cur.fetchone()
            if row and row[0] is not None:
                n = int(row[0])
                if n >= 0:
                    return n
        except Exception:
            pass
    return None


def get_activation_excess(cur, instrument_class: str = 'equity') -> float:
    """Read strategy_activation_excess_sharpe from pipeline_config (spec
    Amendment 1 §8): a single global scalar added to every regime's bench
    value before the activate/deactivate comparison. Missing, malformed
    (non-numeric), or non-finite (NaN/±inf) -> 0.0 -- the excess slider's
    own fail-safe default, which is also the value that reproduces the
    pre-Amendment-1 bench-only rule exactly (byte-identical decisions).

    Unlike get_activation_min_trades (silent on failure -- that key's
    fail-safe is "defer to the class gate", not a printed default), every
    fail-safe branch here logs a WARN naming the reason: excess directly
    shifts every regime's comparator, so a degraded read must never be
    invisible to the operator the way a stale display number could be.

    Same transaction caveat as get_activation_min_trades: callers must
    rollback after a failure before further statements.

    instrument_class='crypto' (2026-12-01): reads EXCESS_KEY_CRYPTO; when that
    row is absent or unusable the crypto class INHERITS the equity slider
    (one INFO line, not a WARN — inheriting is the designed default).
    """
    if str(instrument_class or 'equity').lower() == 'crypto':
        v = _read_excess_row(cur, EXCESS_KEY_CRYPTO)
        if v is not None:
            return v
        eq = get_activation_excess(cur, 'equity')
        _log(f'{EXCESS_KEY_CRYPTO} not set; crypto inherits the equity excess={eq}')
        return eq
    try:
        cur.execute("SELECT value FROM pipeline_config WHERE key=%s", (EXCESS_KEY,))
        row = cur.fetchone()
    except Exception as e:
        _log(f'WARN: {EXCESS_KEY} read failed ({e}); using excess=0.0')
        return 0.0
    if not row or row[0] is None:
        _log(f'WARN: {EXCESS_KEY} not set; using excess=0.0')
        return 0.0
    try:
        v = float(row[0])
    except (TypeError, ValueError):
        _log(f'WARN: {EXCESS_KEY} value {row[0]!r} is not numeric; using excess=0.0')
        return 0.0
    if not math.isfinite(v):
        _log(f'WARN: {EXCESS_KEY} value {v} is non-finite; using excess=0.0')
        return 0.0
    return v


def _read_excess_row(cur, key: str) -> Optional[float]:
    """One pipeline_config excess row as a finite float, or None when the row
    is absent / non-numeric / non-finite / unreadable (silent — the caller
    decides what the fallback is and logs it)."""
    try:
        cur.execute("SELECT value FROM pipeline_config WHERE key=%s", (key,))
        row = cur.fetchone()
        if not row or row[0] is None:
            return None
        v = float(row[0])
        return v if math.isfinite(v) else None
    except Exception:
        return None


# ── Bench-relative comparator (spec 2026-09-25-activation-bench-relative) ──
class _NoSleeve(Exception):
    """Internal: load_bench_sharpe's crypto path with no crypto sleeve --
    skip the sleeve-run query entirely (never read the equity literal)."""

def _load_pipeline_config_bench_vector(conn, key: str = CONFIG_KEY_BENCH_SHARPE) -> dict:
    """Read strategy_activation_bench_sharpe (JSON {regime: sharpe}) from
    pipeline_config -- fail-safe tier 2 (spec §2). Fail-safe: missing row /
    malformed top-level value / query error -> {} (caller falls through to
    DEFAULT_MIN_SHARPE per regime). `value` may come back as a jsonb dict
    or as text depending on driver/column config -- handle both.

    Per-entry, not per-dict: a single bad regime value (non-numeric, or
    non-finite -- NaN/±inf, which `json.loads` happily round-trips) must
    not discard the OTHER three, otherwise-valid regimes. Each entry is
    resolved independently; only a malformed top-level payload (not a
    dict, or fails to parse at all) falls back to {} for the whole vector
    (review carry-over, spec 2026-09-25 Task 1 review).

    key (Task 4, 2026-11-18): CONFIG_KEY_BENCH_SHARPE_CRYPTO for the crypto
    class; default = the equity row."""
    try:
        cur = conn.cursor()
        cur.execute("SELECT value FROM pipeline_config WHERE key=%s", (key,))
        row = cur.fetchone()
        cur.close()
        if not row or row[0] is None:
            return {}
        val = row[0]
        data = val if isinstance(val, dict) else json.loads(val)
        if not isinstance(data, dict):
            return {}
        out: dict = {}
        for r, v in data.items():
            if v is None:
                continue
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(fv):
                continue
            out[r] = fv
        return out
    except Exception:
        pass
    return {}


def resolve_bench_sleeve_id(conn, sleeve_id: Optional[str] = None,
                            instrument_class: str = 'equity') -> tuple[str, str]:
    """Resolve the registry's benchmark-sleeve strategy id (`parameters ->>
    'benchmark_sleeve' = 'true'`; S_beta_spy today) -- factored out of
    load_bench_sharpe (Task 2, spec 2026-09-25-activation-bench-relative)
    so OTHER callers can resolve the SAME sleeve id, with the SAME
    tie-break, without re-deriving this logic. Today's only other caller:
    execution.activation_apply's re-apply trigger ("sleeve primary run
    newer than the last-applied marker" -- it needs the sleeve id to look
    up that run, independently of eligibility computation itself).

    Tie-break when the registry has more than one benchmark_sleeve=true
    row: prefer the literal BENCH_SLEEVE_FALLBACK_ID if it's among them,
    else the alphabetically first, with a WARN naming all of them. Falls
    back to the literal outright if the registry lookup fails or returns
    nothing (spec §1: "not hard-coded ... literal only if the registry
    lookup fails").

    Returns (sleeve_id, sleeve_source): sleeve_source is 'registry' (a
    lookup succeeded, OR `sleeve_id` was already supplied by the caller --
    trusted as-if-registry, no query issued -- matches load_bench_sharpe's
    pre-existing contract for that case) or 'literal_fallback' (the lookup
    returned nothing / raised, and BENCH_SLEEVE_FALLBACK_ID was used).

    instrument_class (crypto engine Phase 3, Task 3): the registry can hold
    one sleeve per class (S_beta_spy + S_beta_btc). 'equity' (default) means
    "NOT crypto" -- S_beta_spy is registered with instrument_class='etp'
    (08-29 runbook) and older rows carry none, so an `= 'equity'` predicate
    would drop the very sleeve the activation bench vector is built from
    (ruling: the bench vector stays the EQUITY sleeve's). Any other value
    matches that class exactly. Filtered in SQL so the tie-break below only
    ever sees same-class ids. Ignored when `sleeve_id` is supplied."""
    if sleeve_id is not None:
        return sleeve_id, 'registry'
    cur = conn.cursor()
    ids: set = set()
    try:
        cls = str(instrument_class or 'equity').strip().lower()
        op = '<>' if cls == 'equity' else '='
        cur.execute("SELECT id FROM strategy_registry WHERE (parameters ->> %s) = 'true' "
                    "AND COALESCE(LOWER(parameters ->> %s), %s) " + op + " %s",
                    (BENCH_SLEEVE_PARAM_KEY, BENCH_SLEEVE_CLASS_KEY, 'equity',
                     'crypto' if cls == 'equity' else cls))
        ids = {row[0] for row in cur.fetchall()}
    except Exception as e:
        _log(f'bench sleeve id lookup failed ({e}); using literal {BENCH_SLEEVE_FALLBACK_ID}')
        try:
            conn.rollback()
        except Exception:
            pass
    finally:
        cur.close()
    if ids:
        resolved = BENCH_SLEEVE_FALLBACK_ID if BENCH_SLEEVE_FALLBACK_ID in ids else sorted(ids)[0]
        if len(ids) > 1:
            _log(f'WARN: multiple benchmark sleeves in the registry {sorted(ids)}; '
                 f'using {resolved} for the activation bench vector')
        return resolved, 'registry'
    return BENCH_SLEEVE_FALLBACK_ID, 'literal_fallback'


def load_bench_sharpe(conn, sleeve_id: Optional[str] = None, *,
                      instrument_class: str = 'equity') -> tuple[dict, dict]:
    """Resolve the per-regime benchmark-sleeve Sharpe vector used as the
    activation comparator (spec §1, §2, §5-A).

    Resolved independently PER CANONICAL REGIME (spec §2), so one thin/
    missing regime never widens the whole vector:
      1. `sleeve_id`'s latest primary_window run's strategy_backtest_regimes
         .sharpe (sleeve id: the registry `benchmark_sleeve` parameter --
         S_beta_spy today -- NOT hard-coded; falls back to the literal
         BENCH_SLEEVE_FALLBACK_ID only if that registry lookup fails or
         returns nothing).
      2. else pipeline_config.strategy_activation_bench_sharpe (the vector
         persisted by the last successful --all apply, stamp_bench_sharpe_
         config).
      3. else DEFAULT_MIN_SHARPE (0.5), with a WARN naming the regime.
    Every canonical regime is always present in the returned dict -- never
    a partial vector, never "everything eligible" by omission.

    Returns (bench: {regime: float}, meta): meta = {'sleeve_id',
    'sleeve_source' ('registry'|'literal_fallback'), 'run_id' (the sleeve's
    primary_window run id, or None if no run was found),
    'regime_source': {regime: 'sleeve'|'pipeline_config'|'default'}}.

    sleeve_id: pass the already-resolved id (main() has it from
    execution.benchmark_sleeve.load_benchmark_sleeve_ids, reused here for
    the always-on logic) to skip a second registry round-trip. None
    resolves it with a plain query here -- deliberately NOT
    load_benchmark_sleeve_ids, whose `with conn.cursor() as cur:` usage not
    every caller's cursor stub supports.

    instrument_class (Task 4, 2026-11-18): 'crypto' builds the CRYPTO
    comparator (S_beta_btc) -- the sleeve is resolved among crypto sleeves
    only, and when the registry has none (`literal_fallback`) NO sleeve run
    is read at all (the literal is the EQUITY sleeve; crypto must never be
    judged against SPY): sleeve_id/run_id are None and every regime comes
    from tier 2 (CONFIG_KEY_BENCH_SHARPE_CRYPTO, never the equity key) or
    tier 3. meta gains 'instrument_class'.
    """
    cls = str(instrument_class or 'equity').strip().lower()
    is_crypto = cls == 'crypto'
    sleeve_id, sleeve_source = resolve_bench_sleeve_id(conn, sleeve_id, cls)
    skip_sleeve = is_crypto and sleeve_source == 'literal_fallback'
    if skip_sleeve:
        sleeve_id = None
        _log('WARN: no crypto benchmark sleeve in the registry; '
             'crypto bench from pipeline_config/default')

    run_id = None
    sleeve_sharpe: dict = {}
    cur = conn.cursor()
    try:
        if skip_sleeve:
            raise _NoSleeve()
        cur.execute("""
            SELECT run_id FROM strategy_backtest_runs
            WHERE strategy_id = %s AND primary_window = TRUE
            ORDER BY run_at DESC, run_id DESC LIMIT 1
        """, (sleeve_id,))
        row = cur.fetchone()
        if row:
            run_id = row[0]
            cur.execute("""
                SELECT regime_state, sharpe FROM strategy_backtest_regimes
                WHERE run_id = %s
            """, (run_id,))
            for regime_state, sharpe in cur.fetchall():
                # NUMERIC columns come back as Decimal via psycopg2 -- cast
                # now so every downstream consumer (hysteresis subtraction,
                # json.dumps in the stamps) sees a plain float. A None
                # sharpe (production shape for a zero-trade regime in the
                # sleeve's window) is treated as missing for that regime
                # only -- falls through to tier 2/3 below, never widens.
                # Same for a non-finite value (NaN/±inf): never compared,
                # never persisted (review carry-over).
                if sharpe is None:
                    continue
                sharpe = float(sharpe)
                if not math.isfinite(sharpe):
                    _log(f'WARN: sleeve run {run_id} regime {regime_state} sharpe is '
                         f'non-finite ({sharpe}); treating as missing for this regime')
                    continue
                sleeve_sharpe[regime_state] = sharpe
    except _NoSleeve:
        pass
    except Exception as e:
        _log(f'bench sleeve run lookup failed ({e})')
        try:
            conn.rollback()
        except Exception:
            pass
    finally:
        cur.close()

    # Tier-2 trigger: whether to bother querying pipeline_config at all.
    # Per-CANONICAL-REGIME membership, not len(sleeve_sharpe) < 4 -- a stray
    # non-canonical regime_state row (or duplicate) can make the COUNT hit 4
    # while a real canonical regime is still absent, which would silently
    # skip the tier-2 fallback for it (review carry-over).
    missing = [r for r in CANONICAL_REGIMES if r not in sleeve_sharpe]
    tier2_key = CONFIG_KEY_BENCH_SHARPE_CRYPTO if is_crypto else CONFIG_KEY_BENCH_SHARPE
    fallback_vector = _load_pipeline_config_bench_vector(conn, key=tier2_key) if missing else {}
    cls_tag = '[crypto] ' if is_crypto else ''

    bench: dict = {}
    regime_source: dict = {}
    for r in CANONICAL_REGIMES:
        if r in sleeve_sharpe:
            bench[r] = sleeve_sharpe[r]
            regime_source[r] = 'sleeve'
        elif r in fallback_vector:
            bench[r] = fallback_vector[r]
            regime_source[r] = 'pipeline_config'
            _log(f'WARN: {cls_tag}{r} bench sharpe missing from sleeve run {run_id or "<none>"}; '
                 f'using last-applied pipeline_config vector')
        else:
            bench[r] = DEFAULT_MIN_SHARPE
            regime_source[r] = 'default'
            _log(f'WARN: {cls_tag}{r} bench sharpe unavailable (no sleeve run, no pipeline_config '
                 f'vector); using DEFAULT_MIN_SHARPE={DEFAULT_MIN_SHARPE}')

    # str(): defensive against a psycopg2 typed adapter (e.g. a registered
    # UUID codec) handing back a non-JSON-serializable object for run_id --
    # this value only ever flows into stamp_last_applied's json.dumps
    # payload downstream, never back into a parameterized query, so the
    # cast is safe. The query above still uses the raw `run_id` variable.
    return bench, {'sleeve_id': sleeve_id, 'sleeve_source': sleeve_source,
                   'run_id': (str(run_id) if run_id is not None else None),
                   'regime_source': regime_source, 'instrument_class': cls}


def _resolve_bench(bench: Optional[dict]) -> dict:
    """Innermost fail-safe layer for direct callers of compute_eligible/
    apply_one that pass a partial or absent bench vector: any regime
    missing from `bench` -- or present but non-finite (NaN/±inf; review
    carry-over) -- gets DEFAULT_MIN_SHARPE + a WARN naming it (spec §2's
    final tier). The sleeve/pipeline_config tiering itself happens once
    per run in load_bench_sharpe (main()), not here -- this function
    never touches the DB."""
    bench = bench or {}
    out = {}
    for r in CANONICAL_REGIMES:
        v = bench.get(r)
        if v is not None:
            try:
                v = float(v)
            except (TypeError, ValueError):
                v = None
            else:
                if not math.isfinite(v):
                    v = None
        if v is None:
            _log(f'WARN: bench sharpe for {r} not supplied; using DEFAULT_MIN_SHARPE={DEFAULT_MIN_SHARPE}')
            out[r] = DEFAULT_MIN_SHARPE
        else:
            out[r] = v
    return out


def _fmt_bench_vector(bench: dict, meta: dict) -> str:
    """Byte-shape for the 'bench:' stdout line (spec §5-E). Deliberately
    does NOT match activation_preview.js's HEADER_RE/DETAIL_RE/SUMMARY_RE
    (no '<token>: LOW_VOL: ' shape, no leading 'threshold=') -- new, unparsed
    output the dashboard's existing assigner-output parser just ignores.

    Task 4 (2026-11-18): meta['instrument_class'] == 'crypto' -> prefix
    'bench[crypto]: ' (does not match BENCH_VECTOR_RE, so the dashboard's
    equity bench card is unaffected); anything else -> 'bench: ' unchanged."""
    prefix = 'bench[crypto]: ' if meta.get('instrument_class') == 'crypto' else 'bench: '
    return (prefix + 'sleeve={} source={} run={} '.format(
                meta.get('sleeve_id'), meta.get('sleeve_source'), meta.get('run_id'))
            + ' '.join(f'{r}={bench[r]}' for r in CANONICAL_REGIMES))


def _fmt_bench_diff(gained: dict, lost: dict) -> str:
    """Byte-shape for the 'bench diff:' stdout line (spec §5-E): per-regime
    cells gained/lost this run, the diff the operator acks before the first
    apply."""
    return 'bench diff: ' + ' '.join(
        f'{r} +{gained.get(r, 0)}/-{lost.get(r, 0)}' for r in CANONICAL_REGIMES)


def _fmt_thresholds(bench: dict, excess: float, *, instrument_class: str = 'equity') -> str:
    """Byte-shape for the 'thresholds:' stdout line (spec Amendment 1 §8):
    the EFFECTIVE per-regime comparator (bench[r] + excess -- the exact
    value _judge compares sharpe against) printed once per run so the
    operator sees bench, excess, and the derived threshold together
    without doing the arithmetic themselves. Deliberately does not match
    HEADER_RE/DETAIL_RE/SUMMARY_RE/BENCH_VECTOR_RE/BENCH_DIFF_RE/WARN_RE
    (no leading 'threshold=', no 'bench:'/'bench diff:'/'WARN:' prefix)."""
    parts = ' '.join(f'{r}={round(bench[r] + excess, 10)}' for r in CANONICAL_REGIMES)
    label = 'thresholds[crypto]' if instrument_class == 'crypto' else 'thresholds'
    return f'{label}: {parts} (excess={excess})'


# ── Eligibility computation ─────────────────────────────────────────────────
def _fetch_backtest_rows(conn, strategy_id: str):
    """DB-fetch prefix shared by compute_eligible/apply_one: the strategy's
    latest primary_window run's per-regime rows (chosen universe_shrink_
    metrics sleeves when present, else strategy_backtest_regimes -- W3
    ladder campaign, unchanged). Returns None when there is no
    primary_window run at all, OR the run has zero regime rows (malformed/
    partial write) -- both mean 'skip this strategy', not 'wipe it'."""
    cur = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
    cur.execute("""
        SELECT run_id FROM strategy_backtest_runs
        WHERE strategy_id = %s AND primary_window = TRUE
        ORDER BY run_at DESC LIMIT 1
    """, (strategy_id,))
    row = cur.fetchone()
    if not row:
        return None
    run_id = row['run_id']
    # Universe ladder campaign W3 (2026-07-21): when the strategy's live
    # universe is a ladder tier chosen by the shrink pass, judge eligibility
    # on THAT tier's sleeves (universe_shrink_metrics chosen rows) — the
    # full-universe strategy_backtest_regimes sleeves describe a universe the
    # strategy no longer trades. Falls back to the full-run sleeves when no
    # chosen rows exist (no shrink yet / non-ladder predicate).
    cur.execute("""
        SELECT regime_state, sharpe, trade_count, max_dd_pct, calmar, from_run_row
        FROM universe_shrink_metrics_effective
        WHERE run_id = %s AND chosen AND regime_state <> 'TOTAL'
    """, (run_id,))
    rows = cur.fetchall()
    if rows:
        # 2026-11-24 (shrink Sharpe marks fix, Part A): the view substitutes
        # the run-of-record row wherever the chosen tier has the run's own
        # trade_count (identical trade set, smear vs marks methodology).
        n_run = sum(1 for r in rows if r.get('from_run_row'))
        _log(f'{strategy_id}: eligibility from chosen shrink sleeves '
             f'({len(rows)} regimes, {n_run} from run rows)')
    else:
        cur.execute("""
            SELECT regime_state, sharpe, trade_count, max_dd_pct, calmar
            FROM strategy_backtest_regimes
            WHERE run_id = %s
        """, (run_id,))
        rows = cur.fetchall()
    if not rows:
        # primary_window run exists but has zero strategy_backtest_regimes
        # rows (malformed/partial write) -- treat identically to "no run":
        # skip, don't wipe.
        return None
    return rows


def _judge(rows, gate: dict, eff_min_trades: int, bench: dict,
          prior_eligible: dict, always_on: bool, excess: float = 0.0) -> tuple[Optional[dict], dict]:
    """Pure per-regime eligibility judgment (no DB access) -- the shared
    class gate AND the bench-relative leg with hysteresis (spec §5-A/B,
    Amendment 1 §8):
        thr[r] = bench[r] + excess
        passes = class_gate AND (sharpe >= thr[r]                if not prior_eligible[r]
                                  else sharpe >= thr[r] - ACTIVATION_HYSTERESIS)
    Class-gate failure (sharpe not strictly >0, DD leg, trade floor)
    deactivates immediately regardless of the hysteresis band.

    `bench` MUST already be a fully-resolved {regime: float} vector (see
    _resolve_bench / load_bench_sharpe). `excess` is the single global
    scalar slider (Amendment 1 §8, get_activation_excess) -- 0.0 (the
    default) makes thr[r] == bench[r] exactly, reproducing the §1/§5
    bench-only rule byte-for-byte. `prior_eligible` is {regime:
    True|False|None} -- the strategy's CURRENT strategy_regime_params.
    eligible per cell; None and False both count as "not prior-eligible"
    (only an explicit prior True unlocks the loosened band -- a cell with
    no prior row must clear the full, un-loosened threshold).

    Returns (eligible_by_regime, diag) with the same contract as the old
    compute_eligible: diag gains `bench` (the raw bench[r] used), `excess`
    (this judgment's scalar), `threshold` (= round(bench[r] + excess, 10),
    the actual activate-edge comparator), `band_floor` (the rounded,
    ready-to-compare deactivate-edge: threshold[r] - ACTIVATION_HYSTERESIS),
    `band_applied` (bool -- True only when the cell is kept eligible SOLELY
    by the hysteresis band: prior True, class gate passing, and
    band_floor <= sharpe < threshold), and `rule` (the literal audit-row
    rule string, spec §3 / Amendment 1 §8)."""
    diag: dict[str, dict] = {}
    for r in rows:
        s = r['sharpe']
        # NUMERIC (Decimal) vs a float bench compares WRONG at exact
        # equality: Decimal('0.53') >= 0.53 is False (binary 0.53 is not
        # exactly decimal 0.53), even though the strategy's sharpe and the
        # bench are semantically equal. Cast once here so every comparison
        # below (class gate AND the bench leg) is float-float (review
        # carry-over).
        if s is not None:
            s = float(s)
        n = r['trade_count'] if r['trade_count'] is not None else 0
        dd = r['max_dd_pct']
        # .get: tolerate legacy fixture rows without a calmar key — missing
        # calmar only forfeits the DD escape hatch (dd_leg_passes contract).
        cal = r.get('calmar') if hasattr(r, 'get') else r['calmar']
        regime = r['regime_state']
        b = bench.get(regime, DEFAULT_MIN_SHARPE)
        # Amendment 1 §8: thr is the EFFECTIVE comparator this cell is
        # judged against -- bench shifted by the operator's excess slider.
        # round(): same binary-float-artifact concern as band_floor below
        # (e.g. 0.53 + 0.30 can land a few ULPs off 0.83). excess=0.0 (the
        # default) makes thr == b exactly, so every downstream comparison
        # is byte-identical to the pre-Amendment-1 bench-only rule.
        # Review M1: with excess == 0 use b itself — round(b, 10) != b for a
        # bench carrying more than 10 decimals, which would break byte-identity.
        thr = b if excess == 0 else round(b + excess, 10)
        pe = prior_eligible.get(regime)
        # QUALIFIES (shared per-regime gate: >0 sharpe, class DD leg — flat
        # ceiling OR Calmar escape hatch under the hard cap (2026-07-27) —
        # trade floor), independent of the comparator/hysteresis below.
        class_gate = (s is not None and dd is not None
                     and s > gate['min_sharpe']
                     and dd_leg_passes(dd, cal, gate)
                     and n >= eff_min_trades)
        # round(): a plain `thr - ACTIVATION_HYSTERESIS` can land on a binary
        # float artifact (0.53 - 0.10 == 0.43000000000000005) that would
        # spuriously deactivate a cell sitting exactly at the intended band
        # floor (review carry-over). Rounded once here and reused for both
        # the comparison and the audit-row threshold (apply_one).
        band_floor = round(thr - ACTIVATION_HYSTERESIS, 10)
        if s is None:
            bench_leg = False
            band_applied = False
        else:
            bench_leg = s >= (band_floor if pe else thr)
            band_applied = bool(pe) and class_gate and s < thr and s >= band_floor
        passes = class_gate and bench_leg
        diag[regime] = {'sharpe': s, 'trade_count': n, 'max_dd_pct': dd, 'calmar': cal,
                        'eligible': passes, 'bench': b, 'excess': excess, 'threshold': thr,
                        'band_floor': band_floor, 'band_applied': band_applied,
                        'rule': 'qualifies(>0·classDD·trades)+bench_relative+excess'}
    if not diag:
        return None, {}
    if always_on:
        eligible_by_regime = {r: True for r in CANONICAL_REGIMES}
    else:
        eligible_by_regime = {r: diag.get(r, {}).get('eligible', False) for r in CANONICAL_REGIMES}
    return eligible_by_regime, diag


def compute_eligible(conn, strategy_id: str, *,
                     min_trades: Optional[int] = None,
                     instrument_class: str = 'equity',
                     always_on: bool = False,
                     bench: Optional[dict] = None,
                     excess: float = 0.0,
                     prior_eligible: Optional[dict] = None) -> tuple[Optional[dict], dict]:
    """Return (eligible_by_regime, diag) for strategy_id's latest
    primary_window=TRUE run.

    eligible_by_regime: dict of ALL 4 CANONICAL_REGIMES -> bool, fully
    determined (a regime absent from strategy_backtest_regimes counts as
    not-eligible — no observed sharpe/trades). None if the strategy has no
    primary_window run, OR the run has zero regime rows — caller MUST skip
    (not touch strategy_regime_params) in either case.

    diag: per-regime {sharpe, trade_count, max_dd_pct, calmar, eligible,
    bench, band_floor, band_applied, rule} for every regime row actually
    present in strategy_backtest_regimes (used for the prior->new diff
    report and the audit-row bt_sharpe_after/bt_n_trades columns).

    Every parameter after `strategy_id` is keyword-only (Task 2, spec
    2026-09-25-activation-bench-relative §3): the retired global
    `threshold` slider parameter that used to sit here has been removed
    entirely (not just unused) so a stale positional call from before the
    slider removal raises a TypeError instead of silently rebinding its
    old `threshold` argument to `min_trades`.

    bench: fully-resolved {regime: float} comparator vector, normally
    produced once per run by load_bench_sharpe and threaded down from
    main()/apply_one. None (a direct/test call that doesn't supply one)
    falls back to DEFAULT_MIN_SHARPE for every regime via _resolve_bench,
    with a WARN naming each one -- never "all eligible".

    prior_eligible: {regime: True|False|None} -- the strategy's CURRENT
    strategy_regime_params.eligible per cell, for the hysteresis band (spec
    §5-B). None (the direct-call default) treats every regime as
    not-prior-eligible, i.e. the strict `sharpe >= bench` leg applies to
    every cell -- this function itself never queries strategy_regime_params
    (apply_one supplies the real prior state via _load_prior, sequenced
    AFTER the skip check below so a skipped strategy's params are still
    never touched).

    always_on (Amendment 1 D-D1): benchmark sleeves are eligible in every
    canonical regime regardless of the bench rule; `diag[..]['eligible']`
    still records the bench-relative verdict per regime.

    excess (spec Amendment 1 §8, get_activation_excess): the global scalar
    added to bench[r] before the comparison (threshold[r] = bench[r] +
    excess). Defaults to 0.0 -- omitting it reproduces the pre-Amendment-1
    bench-only rule byte-for-byte (thr == bench exactly).
    """
    rows = _fetch_backtest_rows(conn, strategy_id)
    if rows is None:
        return None, {}
    gate = class_thresholds(instrument_class)
    eff_min_trades = gate['min_trades'] if min_trades is None else min_trades
    resolved_bench = _resolve_bench(bench)
    resolved_prior = prior_eligible if prior_eligible is not None else {r: None for r in CANONICAL_REGIMES}
    return _judge(rows, gate, eff_min_trades, resolved_bench, resolved_prior, always_on, excess=excess)


def _load_prior(conn, strategy_id: str) -> dict:
    """Return {regime_state: {eligible, size_scalar, stop_pct, target_pct,
    max_hold_days}} for every strategy_regime_params row that currently
    exists for this strategy. A regime with NO row is simply absent from
    the dict (distinguishes 'never set' from 'set False')."""
    cur = conn.cursor()
    cur.execute("""
        SELECT regime_state, eligible, size_scalar, stop_pct, target_pct, max_hold_days
        FROM strategy_regime_params
        WHERE strategy_id = %s
    """, (strategy_id,))
    out: dict[str, dict] = {}
    for regime, eligible, size_scalar, stop_pct, target_pct, max_hold_days in cur.fetchall():
        out[regime] = {
            'eligible': eligible,
            'size_scalar': float(size_scalar) if size_scalar is not None else None,
            'stop_pct': float(stop_pct) if stop_pct is not None else None,
            'target_pct': float(target_pct) if target_pct is not None else None,
            'max_hold_days': max_hold_days,
        }
    return out


def _classify_action(before_eligible: Optional[bool], new_eligible: bool) -> str:
    """Classify one (before, after) eligible transition.

    'unchanged' ONLY when a prior row exists and its value already matches
    (mirrors the DB-write no-op skip below exactly). A regime with no
    prior row is 'initialized' when the computed value is False (still
    gets an explicit write so eligibility is fully determined) or
    'activated' when the computed value is True."""
    if before_eligible is not None and before_eligible == new_eligible:
        return 'unchanged'
    if before_eligible is True and new_eligible is False:
        return 'deactivated'
    if before_eligible in (False, None) and new_eligible is True:
        return 'activated'
    return 'initialized'


def _apply_regime(cur, strategy_id: str, regime_state: str, new_eligible: bool,
                  prior: dict, sharpe: Optional[float], trade_count: Optional[int],
                  threshold: float, min_trades: int,
                  max_dd_pct: Optional[float] = None,
                  instrument_class: str = 'equity',
                  bench: Optional[float] = None,
                  excess: Optional[float] = None,
                  rule: str = 'qualifies(>0·classDD·trades)+bench_relative+excess') -> str:
    """Write one (strategy, regime) row IFF it actually changes (or has no
    prior row yet). Returns the action taken/would-be-taken. Exact upsert
    pattern matched from eligibility_manager.py / server.js: 4-column
    INSERT + ON CONFLICT (strategy_id, regime_state) DO UPDATE SET
    eligible/set_at/set_by, preserving size_scalar/stop_pct/target_pct/
    max_hold_days verbatim (this deriver owns ONLY the eligible flag).

    bench/excess (spec Amendment 1 §8): recorded separately in the audit
    reason alongside `threshold` (= bench + excess, the value actually
    compared against) so a reader of strategy_regime_param_changes can see
    the decomposition, not just the derived number. Both default None for
    a direct/test caller that only cares about `threshold`/`rule`."""
    before = prior.get(regime_state)
    before_eligible = before['eligible'] if before is not None else None
    action = _classify_action(before_eligible, new_eligible)
    if action == 'unchanged':
        return action

    def _row_json(eligible_val):
        return json.dumps({
            'strategy_id': strategy_id, 'regime_state': regime_state,
            'eligible': eligible_val,
            'size_scalar': before['size_scalar'] if before else None,
            'stop_pct': before['stop_pct'] if before else None,
            'target_pct': before['target_pct'] if before else None,
            'max_hold_days': before['max_hold_days'] if before else None,
        })

    before_json = _row_json(before_eligible) if before is not None else None
    after_json = _row_json(new_eligible)
    reason = (f'activation_assigner: sharpe={sharpe} n={trade_count} '
             f'dd={max_dd_pct} class={instrument_class} '
             f'bench={bench} excess={excess} threshold={threshold} min_trades={min_trades} '
             f'rule={rule}')

    cur.execute("""
        INSERT INTO strategy_regime_param_changes
            (actor, strategy_id, regime_state, before_row, after_row,
             reason, source, bt_sharpe_after, bt_n_trades)
        VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s, %s)
    """, (ACTOR, strategy_id, regime_state, before_json, after_json,
          reason, ACTOR, sharpe, trade_count))
    cur.execute("""
        INSERT INTO strategy_regime_params
            (strategy_id, regime_state, eligible, set_by)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (strategy_id, regime_state) DO UPDATE
           SET eligible = EXCLUDED.eligible,
               set_at   = NOW(),
               set_by   = EXCLUDED.set_by
    """, (strategy_id, regime_state, new_eligible, ACTOR))
    return action


def _mc_failed_cells(conn, strategy_id: str) -> set:
    """montecarlo.gate.mc_failed_cells, fail-open (empty set) on any error --
    including an import error -- so activation never stalls on the MC gate."""
    try:
        from montecarlo.gate import mc_failed_cells
        return mc_failed_cells(conn, strategy_id)
    except Exception as e:
        _log(f'  mc verdict lookup failed for {strategy_id} ({e}); no MC hard-off')
        try:
            conn.rollback()
        except Exception:
            pass
        return set()


def _parse_hold_ts(raw) -> Optional[datetime]:
    """ISO-8601 -> aware UTC datetime (naive input is taken as UTC, 'Z' ok).
    Raises ValueError/TypeError on anything else."""
    if isinstance(raw, datetime):
        dt = raw
    else:
        dt = datetime.fromisoformat(str(raw).strip().replace('Z', '+00:00'))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def load_operator_holds(conn) -> dict:
    """pipeline_config.activation_operator_hold -> {strategy_id: {'reason': str,
    'until_run_after': aware datetime | None, 'require_config': dict | None}}.
    A require_config that is present but not a JSON object can never be
    satisfied: the hold is kept with no release (logged WARN).

    FAIL-OPEN at the key level: missing row, unparseable JSON, a non-list
    payload or a query error -> {} (logged; no hold) -- activation never stalls
    on this key. Per entry: one without a usable strategy_id is skipped
    (logged). An entry WITH a strategy_id but an unparseable until_run_after is
    kept as an open-ended hold (logged WARN): the operator named the strategy,
    and silently releasing a hold over a typo is the worse failure."""
    try:
        cur = conn.cursor()
        cur.execute("SELECT value FROM pipeline_config WHERE key=%s", (OPERATOR_HOLD_KEY,))
        row = cur.fetchone()
        cur.close()
    except Exception as e:
        _log(f'WARN: {OPERATOR_HOLD_KEY} lookup failed ({e}); no operator hold this run')
        try:
            conn.rollback()
        except Exception:
            pass
        return {}
    if not row or row[0] is None:
        return {}
    try:
        data = row[0] if isinstance(row[0], (list, dict)) else json.loads(row[0])
    except Exception as e:
        _log(f'WARN: {OPERATOR_HOLD_KEY} is not valid JSON ({e}); no operator hold this run')
        return {}
    if not isinstance(data, list):
        _log(f'WARN: {OPERATOR_HOLD_KEY} must be a JSON list, got {type(data).__name__}; '
             f'no operator hold this run')
        return {}
    out: dict = {}
    for entry in data:
        sid = entry.get('strategy_id') if isinstance(entry, dict) else None
        if not isinstance(sid, str) or not sid.strip():
            _log(f'WARN: {OPERATOR_HOLD_KEY} entry without a strategy_id skipped: {entry!r}')
            continue
        until = None
        raw = entry.get('until_run_after')
        if raw not in (None, ''):
            try:
                until = _parse_hold_ts(raw)
            except Exception:
                _log(f'WARN: {OPERATOR_HOLD_KEY} {sid}: unparseable until_run_after={raw!r}; '
                     f'holding with NO expiry')
        req = entry.get('require_config')
        if req is not None and not isinstance(req, dict):
            _log(f'WARN: {OPERATOR_HOLD_KEY} {sid}: require_config must be an object, got '
                 f'{req!r}; holding with NO expiry')
            until, req = None, None
        out[sid.strip()] = {'reason': str(entry.get('reason') or ''), 'until_run_after': until,
                            'require_config': req or None}
    return out


def operator_hold_reason(conn, strategy_id: str, holds: Optional[dict]) -> Optional[str]:
    """The hold reason when `strategy_id` is CURRENTLY held, else None.

    Held iff it is listed and (no until_run_after, or its latest
    primary_window run's run_at <= until_run_after, or that newer run's
    config_json fails the entry's require_config). A newer, conforming run
    releases the hold (logged). A lookup error keeps the hold
    (the entry itself was valid; only "is there a newer run?" is unknown)."""
    hold = (holds or {}).get(strategy_id)
    if hold is None:
        return None
    reason = hold.get('reason') or 'no reason given'
    until = hold.get('until_run_after')
    if until is None:
        return reason
    require = hold.get('require_config') or {}
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT run_at, config_json FROM strategy_backtest_runs
            WHERE strategy_id = %s AND primary_window = TRUE
            ORDER BY run_at DESC LIMIT 1
        """, (strategy_id,))
        row = cur.fetchone()
        cur.close()
        if not row:
            return reason
        run_at = row['run_at'] if isinstance(row, dict) else row[0]
        if run_at is None:
            return reason
        if run_at.tzinfo is None:
            run_at = run_at.replace(tzinfo=timezone.utc)
        if run_at <= until:
            return reason
        if require:
            cfg = (row['config_json'] if isinstance(row, dict)
                   else (row[1] if len(row) > 1 else None))
            if isinstance(cfg, str):
                try:
                    cfg = json.loads(cfg)
                except Exception:
                    cfg = None
            cfg = cfg if isinstance(cfg, dict) else {}
            bad = {k: cfg.get(k, '<absent>') for k, v in require.items()
                   if k not in cfg or cfg[k] != v or type(cfg[k]) is not type(v)}
            if bad:
                _log(f'  operator_hold on {strategy_id} KEPT: primary run of {run_at.isoformat()} '
                     f'is newer than until_run_after but its config_json does not satisfy '
                     f'require_config={require} (got {bad})')
                return reason
        _log(f'  operator_hold on {strategy_id} RELEASED: primary run of '
             f'{run_at.isoformat()} is newer than until_run_after={until.isoformat()}'
             + (f' and satisfies require_config={require}' if require else ''))
        return None
    except Exception as e:
        _log(f'  WARN: operator_hold run lookup failed for {strategy_id} ({e}); hold KEPT')
        try:
            conn.rollback()
        except Exception:
            pass
        return reason


def _hold_without_run(conn, strategy_id: str, reason: str, *, dry_run: bool,
                      instrument_class: str = 'equity') -> dict:
    """Operator hold on a strategy with NO primary_window run (or a run with no
    regime rows): there is nothing to judge, but the hold still applies --
    every EXISTING cell that is eligible is switched off (audited, rule
    operator_hold). No rows are created for regimes that have none (absent =
    not eligible already)."""
    prior_rows = _load_prior(conn, strategy_id)
    prior = {r: (prior_rows[r]['eligible'] if r in prior_rows else None)
             for r in CANONICAL_REGIMES}
    new = {r: False for r in CANONICAL_REGIMES}
    diag = {r: {'eligible': False, 'band_applied': False, 'rule': OPERATOR_HOLD_RULE,
                'hold_reason': reason} for r in CANONICAL_REGIMES}
    actions = {r: ('deactivated' if prior[r] else 'unchanged') for r in CANONICAL_REGIMES}
    if not dry_run and any(a == 'deactivated' for a in actions.values()):
        cur = conn.cursor()
        try:
            for r in CANONICAL_REGIMES:
                if actions[r] != 'deactivated':
                    continue
                _apply_regime(cur, strategy_id, r, False, prior_rows, sharpe=None,
                              trade_count=None, threshold=None, min_trades=None,
                              instrument_class=instrument_class,
                              rule=f'{OPERATOR_HOLD_RULE} hold_reason={reason!r} (no primary run)')
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()
    return {'status': 'ok', 'strategy_id': strategy_id, 'prior': prior, 'new': new,
            'diag': diag, 'actions': actions}


def apply_one(conn, strategy_id: str, *,
             dry_run: bool = False, min_trades: Optional[int] = None,
             instrument_class: str = 'equity',
             always_on: bool = False, bench: Optional[dict] = None,
             excess: float = 0.0, mc_failed: Optional[set] = None,
             operator_hold: Optional[str] = None) -> dict:
    """Compute + (unless dry_run) write eligibility for one strategy.

    operator_hold: the reason string when the strategy is under an operator
    hold (operator_hold_reason, resolved by main()). EVERY regime cell is
    forced ineligible with audit rule 'operator_hold' whatever the bench or
    the MC verdict says. Benchmark sleeves (always_on) are exempt. None = no
    hold, byte-identical to before. A held strategy with NO primary run is not
    skipped: its eligible cells are switched off (_hold_without_run).

    mc_failed (Monte Carlo Stage 1 gate): regime cells whose CURRENT MC
    verdict is `fail` (montecarlo.gate.mc_failed_cells, loaded by main()).
    Those cells are forced ineligible whatever the bench comparison says --
    so they are never switched back ON -- with audit rule 'mc_verdict_fail'.
    Benchmark sleeves (always_on) are exempt. None/empty = no change.

    Returns: {status: 'ok'|'skipped_no_run', strategy_id, prior, new, diag,
    actions}. 'prior'/'new' are {regime_state: bool_or_None} (None = never
    set). 'actions' is {regime_state: action_str}. On 'skipped_no_run',
    prior/new/diag/actions are all {} and NOTHING is touched in the DB —
    not even a read of strategy_regime_params.

    Every parameter after `strategy_id` is keyword-only (Task 2, spec
    2026-09-25-activation-bench-relative §3): the retired global
    `threshold` slider parameter that used to sit here has been removed
    entirely, so a stale positional call raises TypeError instead of
    silently rebinding into `dry_run`. bench: fully-resolved {regime:
    float} comparator vector -- normally load_bench_sharpe's output,
    loaded ONCE per run by main() and threaded through every apply_one
    call (not re-loaded per strategy). None falls back to
    DEFAULT_MIN_SHARPE for every regime (see _resolve_bench).

    excess (spec Amendment 1 §8): the global scalar slider, loaded ONCE per
    run by main() (get_activation_excess) and threaded through every
    apply_one call exactly like bench. Defaults to 0.0 -- byte-identical to
    the pre-Amendment-1 bench-only rule.

    Sequencing (hysteresis needs the strategy's CURRENT eligibility before
    it can judge a new one, unlike the old flat-threshold rule): fetch the
    backtest rows, skip check, THEN _load_prior, THEN judge -- so a
    strategy with no primary_window run still never touches
    strategy_regime_params, and _load_prior runs exactly once (its result
    is reused for both the hysteresis judgment below and the prior->new
    diff at the end of this function -- no second query).
    """
    rows = _fetch_backtest_rows(conn, strategy_id)
    if rows is None:
        if operator_hold is not None and not always_on:
            return _hold_without_run(conn, strategy_id, operator_hold, dry_run=dry_run,
                                     instrument_class=instrument_class)
        return {'status': 'skipped_no_run', 'strategy_id': strategy_id,
                'prior': {}, 'new': {}, 'diag': {}, 'actions': {}}

    gate = class_thresholds(instrument_class)
    eff_min_trades = gate['min_trades'] if min_trades is None else min_trades
    resolved_bench = _resolve_bench(bench)

    prior_rows = _load_prior(conn, strategy_id)
    prior_eligible = {r: (prior_rows[r]['eligible'] if r in prior_rows else None)
                      for r in CANONICAL_REGIMES}

    eligible_by_regime, diag = _judge(rows, gate, eff_min_trades, resolved_bench,
                                      prior_eligible, always_on, excess=excess)
    # rows was non-empty (checked above), so diag/eligible_by_regime are
    # never None here.
    if mc_failed and not always_on:
        for r in CANONICAL_REGIMES:
            if r in mc_failed:
                eligible_by_regime[r] = False
                d = diag.setdefault(r, {})
                d['eligible'] = False
                d['band_applied'] = False
                d['rule'] = MC_FAIL_RULE

    if operator_hold is not None and not always_on:
        for r in CANONICAL_REGIMES:
            eligible_by_regime[r] = False
            d = diag.setdefault(r, {})
            d['eligible'] = False
            d['band_applied'] = False
            d['rule'] = OPERATOR_HOLD_RULE
            d['hold_reason'] = operator_hold

    actions: dict[str, str] = {}
    if dry_run:
        for r in CANONICAL_REGIMES:
            actions[r] = _classify_action(prior_eligible[r], eligible_by_regime[r])
    else:
        cur = conn.cursor()
        try:
            for r in CANONICAL_REGIMES:
                d = diag.get(r, {})
                # Audit rows record the per-regime comparator ACTUALLY used
                # (spec §3, Amendment 1 §8): bench[r] + excess (`threshold`),
                # or the hysteresis-loosened, rounded band_floor when this
                # cell was kept eligible by the band. Read from diag (the
                # same rounded values _judge already compared against)
                # rather than recomputing here -- a second, unrounded
                # `- ACTIVATION_HYSTERESIS` would drift from the band_floor
                # that actually decided eligibility (review carry-over).
                eff_bench = d.get('bench', resolved_bench.get(r, DEFAULT_MIN_SHARPE))
                eff_threshold = d.get('threshold', round(eff_bench + excess, 10))
                if not always_on and prior_eligible.get(r):
                    eff_threshold = d.get('band_floor', round(eff_threshold - ACTIVATION_HYSTERESIS, 10))
                actions[r] = _apply_regime(
                    cur, strategy_id, r, eligible_by_regime[r], prior_rows,
                    sharpe=d.get('sharpe'), trade_count=d.get('trade_count'),
                    threshold=eff_threshold, min_trades=eff_min_trades,
                    max_dd_pct=d.get('max_dd_pct'), instrument_class=instrument_class,
                    bench=eff_bench, excess=excess,
                    rule=('benchmark_sleeve_always_on' if always_on
                          else f'{OPERATOR_HOLD_RULE} hold_reason={d.get("hold_reason")!r}'
                          if d.get('rule') == OPERATOR_HOLD_RULE
                          else MC_FAIL_RULE if d.get('rule') == MC_FAIL_RULE
                          else 'qualifies(>0·classDD·trades)+bench_relative+excess'))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()

    return {'status': 'ok', 'strategy_id': strategy_id,
            'prior': prior_eligible, 'new': eligible_by_regime,
            'diag': diag, 'actions': actions}


# ── Discord notify (best-effort, never raises) ──────────────────────────────
def _notify_content(summary: str, newly_dormant: list, dry_run: bool,
                    bench_line: str = '', bench_diff_line: str = '',
                    thresholds_line: str = '',
                    warn_lines: Optional[list] = None,
                    extra_lines: Optional[list] = None) -> str:
    """Pure assembly of the #botjohn-log post body (F1-b, fix round 1): the
    summary line, the `bench:` vector line, the `bench diff:` line, and
    every WARN line _log collected this run. Before this fix the post
    carried ONLY the summary -- a degraded (tier-2 pipeline_config / tier-3
    DEFAULT_MIN_SHARPE) bench comparator was invisible to the operator
    unless they also happened to read stdout. WARN lines are placed AHEAD
    of the newly-dormant list so the 1900-char Discord clip below drops the
    newly-dormant names (already counted in the summary) before it drops a
    warning. No DB, no network -- pure string-in/string-out, unit-testable
    standalone.

    thresholds_line (spec Amendment 1 §8, Task 4): the full 4-regime
    EFFECTIVE comparator (bench[r] + excess) -- the relabeled summary copy
    below only ever names the LOW_VOL number, so this is the only place in
    the Discord post an operator can see what excess actually did to every
    OTHER regime's threshold too."""
    prefix = '[DRY-RUN] ' if dry_run else ''
    lines = [prefix + summary]
    if bench_line:
        lines.append(bench_line)
    if bench_diff_line:
        lines.append(bench_diff_line)
    if thresholds_line:
        lines.append(thresholds_line)
    if extra_lines:
        # Task 4: per-class (crypto) bench[crypto]:/thresholds[crypto]: lines,
        # right after the equity thresholds line.
        lines.extend(extra_lines)
    if warn_lines:
        lines.extend(warn_lines)
    if newly_dormant:
        lines.append('Newly dormant: ' + ', '.join(newly_dormant))
    return '\n'.join(lines)[:1900]


def _notify_botjohn_log(summary: str, newly_dormant: list, dry_run: bool,
                        bench_line: str = '', bench_diff_line: str = '',
                        thresholds_line: str = '',
                        warn_lines: Optional[list] = None,
                        extra_lines: Optional[list] = None) -> None:
    """Best-effort post to #botjohn-log. Mirrors regime_blended_sizer.py's
    _post_corr_cumsharpe_log / fold_report.py's webhook pattern: look up
    agent_registry.webhook_urls->>'botjohn-log', POST via urllib with an
    explicit User-Agent (Discord's Cloudflare edge 403s the default
    python-urllib/* UA). NEVER raises — a Discord hiccup must not fail the
    weekly eligibility refresh or a manual CLI run.

    bench_line/bench_diff_line/thresholds_line/warn_lines (F1-b, fix round
    1 + Amendment 1 §8, all optional/default-empty for back-compat with any
    other caller): see _notify_content, which does the actual assembly."""
    try:
        url = None
        with psycopg2.connect(os.environ['POSTGRES_URI']) as c, c.cursor() as cur:
            cur.execute("SELECT webhook_urls->>'botjohn-log' FROM agent_registry "
                        "WHERE webhook_urls->>'botjohn-log' IS NOT NULL LIMIT 1")
            row = cur.fetchone()
            url = row[0] if row else None
        if not url:
            _log('notify: no botjohn-log webhook URL found; skipping')
            return
        import urllib.request as _ur
        content = _notify_content(summary, newly_dormant, dry_run,
                                  bench_line=bench_line, bench_diff_line=bench_diff_line,
                                  thresholds_line=thresholds_line, warn_lines=warn_lines,
                                  extra_lines=extra_lines)
        req = _ur.Request(
            url, data=json.dumps({'content': content}).encode(), method='POST',
            headers={'Content-Type': 'application/json',
                     'User-Agent': 'OpenClaw-ActivationAssigner/1.0 (+botjohn)'})
        _ur.urlopen(req, timeout=10).read()
    except Exception as e:
        _log(f'notify: webhook post skipped ({e})')


# ── CLI ──────────────────────────────────────────────────────────────────────
def _fmt_diff(result: dict) -> str:
    parts = []
    for r in CANONICAL_REGIMES:
        action = result['actions'].get(r, 'unchanged')
        suffix = f' ({action})' if action != 'unchanged' else ''
        parts.append(f"{r}: {result['prior'].get(r)}->{result['new'].get(r)}{suffix}")
    return ', '.join(parts)


def main() -> int:
    # F1-b (fix round 1): reset the WARN buffer at the top of every run so
    # repeated in-process calls (tests, or any future long-lived caller)
    # never leak a prior run's warnings into this one's notify post.
    _WARN_LINES.clear()
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--strategy-id')
    g.add_argument('--all', action='store_true',
                   help='Run for every strategy with a primary_window backtest')
    ap.add_argument('--dry-run', action='store_true',
                    help='Compute + print prior->new diff only; NO writes')
    # --min-sharpe (override pipeline_config.strategy_activation_min_sharpe)
    # REMOVED (Task 2, spec 2026-09-25-activation-bench-relative §3): the
    # eligibility rule doesn't read a scalar slider anymore, it reads the
    # per-regime bench vector (load_bench_sharpe) -- there is nothing left
    # for this flag to override.
    ap.add_argument('--min-trades', type=int, default=None,
                    help='Override the per-class gate trade floor (default: '
                         'regime_qualification class_thresholds, 100)')
    ap.add_argument('--notify', action='store_true',
                    help="Post the newly-dormant + net-change summary to "
                         "#botjohn-log (default off so tests/dry-runs stay silent)")
    ap.add_argument('--trigger', default='manual',
                    help='Label recorded in the last-applied marker '
                         '(weekly_cron | sunday_auto_approval | daily_cycle | manual)')
    # --excess (spec Amendment 1 §8): DRY-RUN ONLY preview override for
    # pipeline_config.strategy_activation_excess_sharpe -- lets the operator
    # preview a candidate excess before saving it via the dashboard PUT.
    # Refused outright on any non-dry-run invocation (below, before the DB
    # connect): the persisted pipeline_config row is the single source of
    # truth for a live apply -- a --strategy-id or --all apply must never
    # write eligibility/audit rows under an excess value that isn't the one
    # actually saved.
    ap.add_argument('--excess', type=float, default=None,
                    help='DRY-RUN-ONLY override for the excess slider '
                         '(pipeline_config.strategy_activation_excess_sharpe); '
                         'refused on any non-dry-run invocation')
    ap.add_argument('--excess-crypto', type=float, default=None,
                    help='DRY-RUN-ONLY override for the CRYPTO excess slider '
                         '(pipeline_config.strategy_activation_excess_sharpe_crypto)')
    ap.add_argument('--min-trades-crypto', type=int, default=None,
                    help='Override the crypto-class trade floor (default: the crypto '
                         'min-trades slider, else the equity slider, else the class gate)')
    args = ap.parse_args()

    for _flag, _val in (('--excess', args.excess), ('--excess-crypto', args.excess_crypto)):
        if _val is not None and not math.isfinite(_val):
            _log(f'ERROR: {_flag} {_val} is not finite'); return 1
        if _val is not None and not args.dry_run:
            _log(f'ERROR: {_flag} is dry-run only -- refused on a non-dry-run invocation '
                 '(the persisted pipeline_config row is the single source of truth for a live apply)')
            return 1

    uri = os.environ.get('POSTGRES_URI') or os.environ.get('DATABASE_URL')
    if not uri:
        _log('POSTGRES_URI not set'); return 1
    conn = psycopg2.connect(uri)

    # min_trades: explicit --min-trades > pipeline_config > per-class gate (None
    # here → compute_eligible applies class_thresholds). Resolved once per run so
    # the dashboard slider takes effect without a deploy, mirroring min-Sharpe.
    resolved_min_trades = args.min_trades
    if resolved_min_trades is None:
        cur1 = conn.cursor()
        resolved_min_trades = get_activation_min_trades(cur1)
        cur1.close()
        conn.rollback()   # same clean-transaction guarantee as above

    # excess: explicit --excess (dry-run only, validated above) > pipeline_config
    # > 0.0 (get_activation_excess's own fail-safe default). Resolved once per
    # run and threaded through every apply_one call below, exactly like bench.
    resolved_excess = args.excess
    if resolved_excess is None:
        cur_e = conn.cursor()
        resolved_excess = get_activation_excess(cur_e)
        cur_e.close()
        conn.rollback()   # same clean-transaction guarantee as above

    # 2026-12-01: per-class crypto sliders (crypto key > equity key > gate).
    # A dry-run --excess (equity) override does NOT leak into crypto: crypto
    # keeps its own saved row, or inherits the SAVED equity row.
    resolved_min_trades_crypto = args.min_trades_crypto
    if resolved_min_trades_crypto is None:
        cur_c = conn.cursor()
        resolved_min_trades_crypto = get_activation_min_trades(cur_c, 'crypto')
        cur_c.close()
        conn.rollback()
        if resolved_min_trades_crypto is None:
            resolved_min_trades_crypto = resolved_min_trades   # an explicit --min-trades covers both
    resolved_excess_crypto = args.excess_crypto
    if resolved_excess_crypto is None:
        cur_c = conn.cursor()
        resolved_excess_crypto = get_activation_excess(cur_c, 'crypto')
        cur_c.close()
        conn.rollback()

    if args.strategy_id:
        sids = [args.strategy_id]
    else:
        cur = conn.cursor()
        cur.execute("SELECT DISTINCT strategy_id FROM strategy_backtest_runs WHERE primary_window = TRUE")
        sids = sorted(r[0] for r in cur.fetchall())
        cur.close()

    classes = _load_instrument_classes()
    # Amendment 1 D-D1: benchmark sleeves (registry parameters.benchmark_sleeve=true)
    # are eligible in every regime regardless of the bench rule. Fail-open to "no
    # sleeves" (the loader logs); rollback keeps the transaction clean either way.
    try:
        from execution.benchmark_sleeve import load_benchmark_sleeve_ids
        bench_ids = load_benchmark_sleeve_ids(conn)
    except Exception as e:
        _log(f'benchmark sleeve lookup failed ({e}); no always-on strategies this run')
        bench_ids = set()
    try:
        conn.rollback()
    except Exception:
        pass
    if bench_ids:
        _log(f'always_on (benchmark sleeves): {sorted(bench_ids)}')

    # Activation bench-relative (spec 2026-09-25 §1, §2, §5-A/E): resolve the
    # per-regime S_beta_spy comparator vector ONCE per run and thread it
    # through every apply_one call below (not re-loaded per strategy). Reuse
    # bench_ids (already loaded above) to pick the sleeve id -- prefer the
    # literal BENCH_SLEEVE_FALLBACK_ID if it's among the registry's
    # benchmark sleeves (today there's only one), else the alphabetically-
    # first one, with a WARN if there's more than one; an empty bench_ids
    # (lookup failed OR genuinely zero registry sleeves) leaves sleeve_id_for_
    # bench=None so load_bench_sharpe resolves it itself and, failing that,
    # falls back to the literal (spec §1: "not hard-coded ... literal only
    # if the registry lookup fails").
    #
    # Crypto engine Phase 3 (Task 3): only EQUITY (= non-crypto) sleeves are
    # candidates for the bench vector -- S_beta_btc sorts before S_beta_spy,
    # so without this filter a missing SPY row would silently make the BTC
    # sleeve the equity activation comparator, and two registered sleeves
    # would WARN every run. Classes come from registry parameters (same
    # reader/default as the sizer: execution.benchmark_sleeve.sleeve_benchmark);
    # a params read failure returns {} => every id defaults to equity (the
    # pre-Phase-3 behaviour, literal still preferred).
    _equity_bench_ids: set = set()
    if bench_ids:
        try:
            from execution.benchmark_sleeve import load_benchmark_sleeve_params, sleeve_benchmark
            _bparams = load_benchmark_sleeve_params(conn) or {}
            _equity_bench_ids = {s for s in bench_ids
                                 if sleeve_benchmark(_bparams.get(s))[1] != 'crypto'}
        except Exception as e:
            _log(f'benchmark sleeve params lookup failed ({e}); treating every sleeve as equity')
            _equity_bench_ids = set(bench_ids)
        try:
            conn.rollback()
        except Exception:
            pass
    if _equity_bench_ids:
        sleeve_id_for_bench = (BENCH_SLEEVE_FALLBACK_ID if BENCH_SLEEVE_FALLBACK_ID in _equity_bench_ids
                               else sorted(_equity_bench_ids)[0])
        if len(_equity_bench_ids) > 1:
            _log(f'WARN: multiple benchmark sleeves in the registry {sorted(_equity_bench_ids)}; '
                 f'using {sleeve_id_for_bench} for the activation bench vector')
    else:
        sleeve_id_for_bench = None
    bench_vector, bench_meta = load_bench_sharpe(conn, sleeve_id=sleeve_id_for_bench)
    try:
        conn.rollback()
    except Exception:
        pass
    # Stored, not just logged (F1-b, fix round 1): the notify post below
    # carries this exact text, not a re-derivation of it.
    bench_vector_line = _fmt_bench_vector(bench_vector, bench_meta)
    _log(bench_vector_line)

    # Per-class bench (Task 4, 2026-11-18): crypto-class strategies (manifest
    # instrument_class == 'crypto') are judged against the CRYPTO sleeve's
    # vector (S_beta_btc), never the SPY vector above. No crypto sleeve in
    # the registry but crypto strategies present -> load_bench_sharpe's
    # crypto tier 2/3 (crypto pipeline_config key, then DEFAULT) -- still
    # never the equity vector. Equity-only fleet -> no crypto vector at all.
    # The crypto sleeve id comes from the SHARED resolver (same class filter
    # and tie-break as activation_apply._bench_sleeve_run_id), never a literal
    # preference; 'literal_fallback' means "no crypto sleeve registered" (the
    # literal is the EQUITY sleeve) -> tier 2/3 inside load_bench_sharpe.
    _crypto_bench_ids = set(bench_ids) - _equity_bench_ids
    crypto_vector = crypto_meta = None
    crypto_vector_line = ''
    if _crypto_bench_ids or any(c == 'crypto' for c in classes.values()):
        crypto_sleeve_id, _cr_src = resolve_bench_sleeve_id(conn, None, instrument_class='crypto')
        crypto_vector, crypto_meta = load_bench_sharpe(
            conn, sleeve_id=crypto_sleeve_id if _cr_src == 'registry' else None,
            instrument_class='crypto')
    if crypto_vector is not None:
        try:
            conn.rollback()
        except Exception:
            pass
        crypto_meta = dict(crypto_meta or {}, instrument_class='crypto')
        crypto_vector_line = _fmt_bench_vector(crypto_vector, crypto_meta)
        _log(crypto_vector_line)

    # NOTE: header + summary line formats are PINNED by activation_preview.js
    # (HEADER_RE / SUMMARY_RE, consumed by the dashboard dry-run endpoint) —
    # keep `threshold=… min_trades=… dry_run=… strategies=…` byte-stable
    # (Task 2 removed the control it displayed, not the parser -- reshaping
    # this line is a separate dashboard change activation_preview.js's own
    # docstring now calls out, not a Task 2 requirement). `display_threshold`
    # is NOT read by the eligibility rule anywhere -- it is the LOW_VOL bench
    # value, printed purely so this pinned token keeps meaning something to
    # anything still reading it (mirrors the same substitution
    # stamp_last_applied used through Task 1, before its own `threshold` key
    # was dropped in Task 2 -- the JSON stamp had bench_sharpe['LOW_VOL']
    # already; this printed line does not, so it keeps a display copy). The
    # real comparator is bench_vector, printed in full above and used inside
    # apply_one.
    # min_trades is uniform across classes (gate floor 100), so one number
    # remains printable even though the rule is class-aware.
    eff_min_trades = (resolved_min_trades if resolved_min_trades is not None
                      else class_thresholds('equity')['min_trades'])
    eff_min_trades_crypto = (resolved_min_trades_crypto if resolved_min_trades_crypto is not None
                             else class_thresholds('crypto')['min_trades'])
    # display_threshold (Amendment 1 §8): now the LOW_VOL EFFECTIVE threshold
    # (bench + excess), not the raw bench value -- still NOT read back by the
    # eligibility rule anywhere (that's apply_one's own per-regime `bench`/
    # `excess`/_judge's `thr`); this is a display-only convenience for the
    # pinned header/summary `threshold=` token. round(): same artifact
    # concern as _judge's own `thr` computation.
    display_threshold = round(bench_vector['LOW_VOL'] + resolved_excess, 10)
    # header line: PINNED shape (HEADER_RE) up through `strategies=…` --
    # `excess=…` is a NEW token appended AFTER the existing fields
    # (append-only; HEADER_RE's trailing group is optional so an old-shape
    # line with no excess= still matches). The summary line below is NOT
    # extended -- its `threshold=…` value still changes (same
    # display_threshold variable) but its byte-shape (SUMMARY_RE) is
    # completely unchanged, per the brief.
    _log(f'threshold={display_threshold} min_trades={eff_min_trades} dry_run={args.dry_run} '
        f'strategies={len(sids)} excess={resolved_excess} '
        f'excess_crypto={resolved_excess_crypto} min_trades_crypto={eff_min_trades_crypto}')

    # Operator holds (pipeline_config.activation_operator_hold), loaded ONCE,
    # fail-open. Printed on dry-run and apply alike.
    operator_holds = load_operator_holds(conn)
    if not args.strategy_id:
        # --all iterates strategies WITH a primary run; a held strategy without
        # one must still be visited so its cells are forced off.
        _extra = sorted(set(operator_holds) - set(sids) - set(bench_ids))
        if _extra:
            _log(f'operator_hold: {len(_extra)} held without a primary run, visited too: '
                 + ', '.join(_extra))
            sids = sorted(set(sids) | set(_extra))
    if operator_holds:
        _log(f'operator_hold: {len(operator_holds)} listed: ' + ', '.join(
            f"{k}(until_run_after={v['until_run_after'].isoformat() if v['until_run_after'] else 'open'})"
            for k, v in sorted(operator_holds.items())))

    results = []
    n_errors = 0
    for sid in sids:
        try:
            _is_crypto = classes.get(sid, 'equity') == 'crypto'
            _hold = (None if sid in bench_ids
                     else operator_hold_reason(conn, sid, operator_holds))
            if _hold is not None:
                _log(f'  HOLD  {sid}: {OPERATOR_HOLD_RULE} ({_hold}) -- all regimes forced ineligible')
            r = apply_one(conn, sid, dry_run=args.dry_run,
                          min_trades=(resolved_min_trades_crypto if _is_crypto else resolved_min_trades),
                          instrument_class=classes.get(sid, 'equity'),
                          always_on=(sid in bench_ids),
                          bench=(crypto_vector if (crypto_vector is not None and _is_crypto)
                                 else bench_vector),
                          excess=(resolved_excess_crypto if _is_crypto else resolved_excess),
                          mc_failed=(set() if sid in bench_ids
                                     else _mc_failed_cells(conn, sid)),
                          operator_hold=_hold)
        except Exception as e:
            _log(f'  ERROR {sid}: {e}')
            try:
                conn.rollback()
            except Exception:
                pass
            n_errors += 1
            continue
        results.append(r)
        if r['status'] == 'skipped_no_run':
            _log(f'  SKIP  {sid}: no primary_window backtest with regime rows')
            continue
        _log(f'  {sid}: {_fmt_diff(r)}')

    n_ok = sum(1 for r in results if r['status'] == 'ok')
    n_skipped = sum(1 for r in results if r['status'] == 'skipped_no_run')
    activated_cells = deactivated_cells = 0
    gained_by_regime = {r: 0 for r in CANONICAL_REGIMES}
    lost_by_regime = {r: 0 for r in CANONICAL_REGIMES}
    newly_dormant: list = []
    for r in results:
        if r['status'] != 'ok':
            continue
        for x in CANONICAL_REGIMES:
            if r['actions'].get(x) == 'activated':
                activated_cells += 1
                gained_by_regime[x] += 1
            elif r['actions'].get(x) == 'deactivated':
                deactivated_cells += 1
                lost_by_regime[x] += 1
        was_active = any(r['prior'].get(x) for x in CANONICAL_REGIMES)
        is_active = any(r['new'].get(x) for x in CANONICAL_REGIMES)
        if was_active and not is_active:
            newly_dormant.append(r['strategy_id'])

    # Bench-relative dry-run/apply diff (spec §5-E): the per-regime
    # prior->new gained/lost breakdown the operator acks before the first
    # apply. Printed on both dry-run and real applies (informative either
    # way); NOT part of the pinned header/summary lines above. Stored, not
    # just logged (F1-b, fix round 1): the notify post below carries this
    # exact text.
    bench_diff_line = _fmt_bench_diff(gained_by_regime, lost_by_regime)
    _log(bench_diff_line)

    # Effective per-regime thresholds (spec Amendment 1 §8): bench[r] +
    # excess for every canonical regime, so the operator sees the full
    # 4-regime comparator (not just the LOW_VOL display_threshold above) in
    # one line. Not part of any pinned shape -- a new, independently-parsed
    # line (activation_preview.js THRESHOLDS_RE).
    thresholds_line = _fmt_thresholds(bench_vector, resolved_excess)
    _log(thresholds_line)
    crypto_extra_lines: list = []
    if crypto_vector is not None:
        crypto_thresholds_line = _fmt_thresholds(crypto_vector, resolved_excess_crypto,
                                                 instrument_class='crypto')
        _log(crypto_thresholds_line)
        crypto_extra_lines = [crypto_vector_line, crypto_thresholds_line]

    summary = (
        f'activation_assigner summary: {n_ok} strategies evaluated, '
        f'{n_skipped} skipped (no corrected backtest), '
        f'{activated_cells} cell(s) activated, {deactivated_cells} cell(s) deactivated, '
        f'{len(newly_dormant)} newly-dormant strateg{"y" if len(newly_dormant) == 1 else "ies"}'
        + (f' ({", ".join(newly_dormant)})' if newly_dormant else '')
        + f', threshold={display_threshold}, min_trades={eff_min_trades}, dry_run={args.dry_run}, errors={n_errors}'
    )
    _log(summary)

    if args.notify:
        # F2 (fix round 1): `summary`'s `threshold=` token above is
        # machine-parsed and byte-pinned (activation_preview.js
        # SUMMARY_RE) -- it stays exactly as printed to stdout. The
        # Discord post is read by a human directly, so relabel just THIS
        # copy to decompose the single `threshold=` number into what it's
        # actually made of. Amendment 1 §8 (Task 4): `display_threshold` is
        # now bench+excess, not the raw bench -- the old relabel
        # (`bench_low_vol={display_threshold}`) would have mislabeled the
        # EFFECTIVE threshold as if it were the raw bench value the moment
        # excess != 0, with no excess number anywhere in the post. Emits
        # all three separately; the substring `threshold=` must still be
        # ABSENT from the result (test_notify_gets_relabeled_summary_
        # bench_lines_and_warns asserts this -- the stdout copy is the only
        # place that token is pinned).
        notify_summary = summary.replace(
            f'threshold={display_threshold}',
            f'bench_low_vol={bench_vector["LOW_VOL"]}, excess={resolved_excess}, '
            f'effective_low_vol={display_threshold}', 1)
        # F1-b: the post used to carry only `summary` -- a degraded (tier-2
        # pipeline_config / tier-3 DEFAULT_MIN_SHARPE) bench comparator was
        # invisible to the operator unless they also read stdout. Now
        # carries the bench: vector line, the bench diff: line, the
        # thresholds: line (Amendment 1 §8 -- the full 4-regime effective
        # comparator, since the relabel above only ever names LOW_VOL), and
        # every WARN: line _log collected this run.
        _notify_botjohn_log(notify_summary, newly_dormant, args.dry_run,
                            bench_line=bench_vector_line, bench_diff_line=bench_diff_line,
                            thresholds_line=thresholds_line, warn_lines=list(_WARN_LINES),
                            extra_lines=crypto_extra_lines or None)

    # Markers: only a clean, complete, non-dry-run apply counts as "applied".
    # A run with per-strategy errors leaves the old markers so the next
    # daily cycle retries; a --strategy-id run never represents the whole
    # fleet. The last-applied marker's own `threshold` JSON key is GONE as
    # of Task 2 (bench_sharpe already carries LOW_VOL) -- display_threshold
    # above is display-only, for the printed header/summary lines, which
    # stay byte-stable for activation_preview.js.
    if args.all and not args.dry_run and n_errors == 0:
        bench_by_class = None
        if crypto_vector is not None:
            bench_by_class = {'crypto': {
                'sleeve_id': crypto_meta.get('sleeve_id'),
                'bench_sharpe': crypto_vector,
                'bench_run_id': crypto_meta.get('run_id'),
                'bench_regime_source': crypto_meta.get('regime_source'),
            }}
        _by_class_kw = {}
        if crypto_vector is not None:
            _by_class_kw = {'excess_by_class': {'equity': resolved_excess, 'crypto': resolved_excess_crypto},
                            'min_trades_by_class': {'equity': eff_min_trades, 'crypto': eff_min_trades_crypto}}
        if stamp_last_applied(conn, eff_min_trades, activated_cells,
                              deactivated_cells, trigger=args.trigger,
                              bench_sharpe=bench_vector, bench_run_id=bench_meta.get('run_id'),
                              bench_regime_source=bench_meta.get('regime_source'),
                              excess=resolved_excess, bench_by_class=bench_by_class,
                              **_by_class_kw):
            _log(f'stamped {LAST_APPLIED_KEY} (trigger={args.trigger})')
        if stamp_bench_sharpe_config(conn, bench_vector, regime_source=bench_meta.get('regime_source')):
            _log(f'stamped {CONFIG_KEY_BENCH_SHARPE} (fail-safe tier 2 vector)')
        if crypto_vector is not None and stamp_bench_sharpe_config(
                conn, crypto_vector, regime_source=crypto_meta.get('regime_source'),
                key=CONFIG_KEY_BENCH_SHARPE_CRYPTO):
            _log(f'stamped {CONFIG_KEY_BENCH_SHARPE_CRYPTO} (fail-safe tier 2 vector, crypto)')

    conn.close()
    return 1 if n_errors else 0


if __name__ == '__main__':
    sys.exit(main())
