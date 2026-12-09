"""Strategies-tagged check: every NON-EMPTY Stage 3 tuned parameter row
(`strategy_tuned_params`, mig 175/176) agrees with the strategy's code and
with its primary run.

FAIL when (a) a row key is not in the strategy's current PARAM_SPACE, or its
value is outside the declared bounds / choices (or the class / space cannot
be loaded); (b) the strategy's primary run `config_json.strategy_params`
(restricted to the row keys) differs from the row — live then trades
parameters the judged run never used. WARN when (c) the strategy file's
content sha1 differs from the `code_sha` stored at apply time (code changed
under tuned parameters; re-search or `--param-revert`).
Precedence: DB unreadable -> SKIP; any FAIL; any WARN; else PASS ("no tuned
rows" when there are none). Read-only: one SELECT, then a class load per row.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os

from ..registry import check
from ..types import Status

_SQL = """
SELECT t.strategy_id, t.params, t.code_sha, pr.run_id::text, pr.config_json
  FROM strategy_tuned_params t
  LEFT JOIN LATERAL (
        SELECT run_id, config_json FROM strategy_backtest_runs b
         WHERE b.strategy_id = t.strategy_id AND b.primary_window
         ORDER BY b.run_at DESC LIMIT 1) pr ON TRUE
 WHERE t.params <> '{}'::jsonb
 ORDER BY t.strategy_id
"""
_MAX_NAMES = 8


def _query() -> list:
    """-> [(strategy_id, params, code_sha, primary_run_id, config_json)]."""
    import psycopg2
    with contextlib.closing(psycopg2.connect(os.environ['POSTGRES_URI'], connect_timeout=5)) as conn:
        with conn, conn.cursor() as cur:
            cur.execute(_SQL)
            return [tuple(r) for r in cur.fetchall()]


def _inspect(strategy_id: str) -> tuple:
    """(space | None, file content sha1 | None, error | None)."""
    try:
        from backtest import unified_backtest as ub
        from montecarlo import param_search
        fp = ub.find_strategy_file(strategy_id)
        if not fp:
            return None, None, 'no implementation file'
        with open(fp, 'rb') as fh:
            sha = hashlib.sha1(fh.read()).hexdigest()
        space, problems = param_search.parse_space(ub.load_strategy_class(fp))
        if problems:
            return None, sha, f'PARAM_SPACE problem {problems[0]}'
        return space, sha, None
    except Exception as e:  # noqa: BLE001
        return None, None, f'{type(e).__name__}: {e}'[:120]


def _obj(x) -> dict:
    if isinstance(x, str):
        try:
            x = json.loads(x)
        except ValueError:
            return {}
    return dict(x) if isinstance(x, dict) else {}


def _in_spec(v, spec) -> bool:
    kind = spec[0]
    if kind == 'choice':
        return v in spec[1] and not isinstance(v, bool)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
        return False
    if kind == 'int' and not (isinstance(v, int) or float(v).is_integer()):
        return False
    return spec[1] <= v <= spec[2]


def _same(a, b) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) \
            and not isinstance(a, bool) and not isinstance(b, bool):
        return math.isclose(float(a), float(b), rel_tol=0, abs_tol=1e-12)
    return a == b


def evaluate(rows: list, inspect=_inspect):
    if not rows:
        return Status.PASS, 'no tuned rows'
    fails, warns = [], []
    for sid, params, code_sha, run_id, cfg in rows:
        params = _obj(params)
        space, sha, err = inspect(sid)
        if err:
            fails.append(f'{sid} ({err})')
            continue
        bad = [k for k, v in params.items() if k not in space or not _in_spec(v, space[k])]
        if bad:
            fails.append(f'{sid} (outside PARAM_SPACE: {", ".join(sorted(bad))})')
            continue
        run_params = _obj(_obj(cfg).get('strategy_params'))
        if run_id is None or any(k not in run_params or not _same(run_params[k], v)
                                 for k, v in params.items()):
            fails.append(f'{sid} (primary run {str(run_id)[:8] if run_id else "-"} '
                         f'not run on the tuned parameters)')
            continue
        if code_sha and sha and code_sha != sha:
            warns.append(f'{sid} (strategy file changed since apply)')

    def _names(xs):
        return '; '.join(xs[:_MAX_NAMES]) + (' …' if len(xs) > _MAX_NAMES else '')
    n = len(rows)
    if fails:
        return Status.FAIL, (f'{len(fails)}/{n} tuned rows inconsistent: {_names(fails)}'
                             + (f' | WARN {_names(warns)}' if warns else '')
                             + ' — re-search, or scripts/run_mc_validation.py --param-revert SID '
                               '--actor operator:<name>')
    if warns:
        return Status.WARN, f'{len(warns)}/{n} tuned rows on changed code: {_names(warns)}'
    return Status.PASS, f'{n}/{n} tuned rows consistent with PARAM_SPACE, primary run and code'


@check(name='tuned_params_consistency', tags=['strategies'], requires=['db'])
def _tuned_params_consistency():
    """FAIL when a tuned parameter row disagrees with its PARAM_SPACE or primary run."""
    try:
        rows = _query()
    except Exception as e:  # noqa: BLE001
        return Status.SKIP, f'tuned params unreadable: {type(e).__name__}: {str(e)[:80]}'
    return evaluate(rows)
