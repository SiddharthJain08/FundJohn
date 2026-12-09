"""Tuned signal parameters (mig 175, Monte Carlo Stage 3).

`strategy_tuned_params` holds one searched parameter dict per strategy; both
the backtest (`unified_backtest.run_backtest`) and the live loader
(`registry.get_approved_strategies`) merge it over the coded defaults. An
absent row or `params = '{}'` means "no tuned parameters" ⇒ today's behaviour.

Readers never raise and never poison the caller's transaction: on a
non-autocommit connection the SELECT runs inside a SAVEPOINT that is rolled
back on error. `set_params` raises on failure and never commits.
"""
from __future__ import annotations

import json
import logging

logger = logging.getLogger(__name__)

_SP = 'tuned_params_read'


def _is_autocommit(cur) -> bool:
    conn = getattr(cur, 'connection', None)
    return bool(getattr(conn, 'autocommit', False)) if conn is not None else False


def _guarded_read(cur, sql: str, args) -> list:
    """Run one SELECT; return rows. Raises after restoring the transaction."""
    use_sp = not _is_autocommit(cur)
    if use_sp:
        cur.execute(f'SAVEPOINT {_SP}')
    try:
        cur.execute(sql, args)
        rows = cur.fetchall()
    except Exception:
        if use_sp:
            try:
                cur.execute(f'ROLLBACK TO SAVEPOINT {_SP}')
                cur.execute(f'RELEASE SAVEPOINT {_SP}')
            except Exception:
                pass
        raise
    if use_sp:
        cur.execute(f'RELEASE SAVEPOINT {_SP}')
    return list(rows or [])


def _cell(row, idx: int, key: str):
    if isinstance(row, dict):
        return row.get(key)
    return row[idx]


def _as_params(val) -> dict:
    if isinstance(val, str):
        try:
            val = json.loads(val)
        except ValueError:
            return {}
    return dict(val) if isinstance(val, dict) else {}


def load(cur, strategy_id: str) -> dict:
    """Tuned params for one strategy; {} on no row / error / non-object."""
    try:
        rows = _guarded_read(
            cur, 'SELECT params FROM strategy_tuned_params WHERE strategy_id = %s',
            (strategy_id,))
        return _as_params(_cell(rows[0], 0, 'params')) if rows else {}
    except Exception as e:
        logger.warning(f'{strategy_id}: tuned params lookup failed '
                       f'({type(e).__name__}: {e}); using default parameters')
        return {}


LOOKUP_FAILED_TOKEN = 'TUNED_PARAMS_LOOKUP_FAILED'


def _table_missing(e: BaseException) -> bool:
    """UndefinedTable (42P01): a fresh clone before mig 175 ⇒ no tuned rows."""
    return getattr(e, 'pgcode', None) == '42P01' or type(e).__name__ == 'UndefinedTable'


def load_strict(cur, strategy_id: str) -> dict:
    """Tuned params for one strategy; {} on no row / non-object / missing
    table. RAISES on any other DB error (an error is not "no row")."""
    try:
        rows = _guarded_read(
            cur, 'SELECT params FROM strategy_tuned_params WHERE strategy_id = %s',
            (strategy_id,))
    except Exception as e:
        if _table_missing(e):
            return {}
        raise
    return _as_params(_cell(rows[0], 0, 'params')) if rows else {}


def load_many(cur, strategy_ids: list) -> dict:
    """{sid: params} for ids carrying a non-empty tuned dict (one query).
    Never raises: a lookup failure logs one ERROR line (token
    TUNED_PARAMS_LOOKUP_FAILED) and returns {} (live keeps the registry
    parameters)."""
    ids = [s for s in (strategy_ids or []) if s]
    if not ids:
        return {}
    try:
        rows = _guarded_read(
            cur, 'SELECT strategy_id, params FROM strategy_tuned_params '
                 'WHERE strategy_id = ANY(%s)', (ids,))
    except Exception as e:
        logger.error(f'{LOOKUP_FAILED_TOKEN}: tuned params lookup failed '
                     f'({type(e).__name__}: {e}); using registry/default parameters')
        return {}
    out = {}
    for r in rows:
        p = _as_params(_cell(r, 1, 'params'))
        if p:
            out[_cell(r, 0, 'strategy_id')] = p
    return out


def resolve_strategy_params(cur, strategy_id: str, explicit, *, strict: bool = False) -> tuple:
    """(params, source) for a backtest run. explicit dict ⇒ exactly that (no
    DB read; {} ⇒ defaults); None ⇒ the tuned row (none ⇒ defaults).
    strict ⇒ a lookup error raises (load_strict) instead of running defaults."""
    if explicit is not None:
        if not isinstance(explicit, dict):
            raise ValueError('strategy_params must be a dict')
        return (dict(explicit), 'explicit') if explicit else ({}, 'defaults')
    if cur is None:
        return {}, 'defaults'
    p = load_strict(cur, strategy_id) if strict else load(cur, strategy_id)
    return (p, 'tuned') if p else ({}, 'defaults')


_ROW_COLS = ('strategy_id', 'params', 'base_run_id', 'run_id', 'set_by', 'set_at',
             'n_trials', 'code_sha', 'space_fingerprint')


def load_row(cur, strategy_id: str):
    """The whole tuned row (mig 175 + 176 columns) as a dict, params parsed;
    None when there is no row. Raises on a DB error (the caller's transaction
    is restored first)."""
    rows = _guarded_read(
        cur, f"SELECT {', '.join(_ROW_COLS)} FROM strategy_tuned_params WHERE strategy_id = %s",
        (strategy_id,))
    if not rows:
        return None
    r = rows[0]
    out = {k: _cell(r, i, k) for i, k in enumerate(_ROW_COLS)}
    out['params'] = _as_params(out['params'])
    return out


def set_params(cur, strategy_id: str, params, *, actor: str, reason: str = '',
               base_run_id=None, run_id=None, n_trials=None, code_sha=None,
               space_fingerprint=None) -> dict:
    """Upsert the tuned row (None ⇒ params '{}') and append one audit row.
    n_trials is CUMULATIVE: the stored value becomes the previous row's
    n_trials + this call's n_trials (None ⇒ previous kept, e.g. a revert).
    code_sha / space_fingerprint None ⇒ previous kept.
    Does NOT commit. Returns {'before', 'after', 'n_trials'}."""
    if params is not None and not isinstance(params, dict):
        raise ValueError('params must be a dict or None')
    if not actor:
        raise ValueError('actor is required')
    if n_trials is not None and int(n_trials) < 0:
        raise ValueError('n_trials must be >= 0')
    after = dict(params or {})
    after_json = json.dumps(after, sort_keys=True)
    cur.execute('SELECT params, n_trials FROM strategy_tuned_params WHERE strategy_id = %s '
                'FOR UPDATE', (strategy_id,))
    row = cur.fetchone()
    before = _as_params(_cell(row, 0, 'params')) if row else {}
    prev_n = None
    if row is not None:
        try:
            prev_n = _cell(row, 1, 'n_trials')
        except (IndexError, KeyError):
            prev_n = None
    if n_trials is None:
        total = prev_n
    else:
        total = int(prev_n or 0) + int(n_trials)
    cur.execute(
        """INSERT INTO strategy_tuned_params
             (strategy_id, params, base_run_id, run_id, set_by, set_at, n_trials, code_sha,
              space_fingerprint)
           VALUES (%s, %s::jsonb, %s, %s, %s, now(), %s, %s, %s)
           ON CONFLICT (strategy_id) DO UPDATE
             SET params = EXCLUDED.params, base_run_id = EXCLUDED.base_run_id,
                 run_id = EXCLUDED.run_id, set_by = EXCLUDED.set_by, set_at = now(),
                 n_trials = EXCLUDED.n_trials,
                 code_sha = COALESCE(EXCLUDED.code_sha, strategy_tuned_params.code_sha),
                 space_fingerprint = COALESCE(EXCLUDED.space_fingerprint,
                                              strategy_tuned_params.space_fingerprint)""",
        (strategy_id, after_json, base_run_id, run_id, actor, total, code_sha,
         space_fingerprint))
    cur.execute(
        """INSERT INTO strategy_tuned_param_changes
             (strategy_id, before_params, after_params, base_run_id, run_id, actor, reason)
           VALUES (%s, %s::jsonb, %s::jsonb, %s, %s, %s, %s)""",
        (strategy_id, json.dumps(before, sort_keys=True) if row else None, after_json,
         base_run_id, run_id, actor, reason or None))
    return {'before': before, 'after': after, 'n_trials': total}
