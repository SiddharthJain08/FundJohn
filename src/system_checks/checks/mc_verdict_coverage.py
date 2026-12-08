"""Strategies-tagged check: every approved non-sleeve strategy has a current
Monte Carlo verdict row for its CURRENT primary backtest run.

Verdicts are written by `scripts/run_mc_validation.py` (--all fleet run, and
--strategy from the primary-run hook in unified_backtest). A primary run
without a verdict means the hook was off/failed or the run landed before the
first fleet run — the strategy trades without a luck/positivity check.

Precedence: DB/view unreadable -> SKIP; no pipeline_config.mc_bh_critical_p
row (no fleet run yet) -> WARN; an approved strategy with a primary run but
no current verdict row for that run_id -> FAIL (names up to 8); else PASS.
An approved strategy with NO primary run is not counted as uncovered (MC has
nothing to judge; the fleet run skips it) — reported in the detail.
Read-only: two SELECTs.
"""
from __future__ import annotations

import contextlib
import os

from ..registry import check
from ..types import Status

_SQL_COVERAGE = """
WITH appr AS (
    SELECT id FROM strategy_registry
     WHERE status = 'approved'
       AND lower(coalesce(parameters ->> 'benchmark_sleeve', 'false')) <> 'true'),
pr AS (
    SELECT DISTINCT ON (strategy_id) strategy_id, run_id::text AS run_id
      FROM strategy_backtest_runs
     WHERE primary_window AND strategy_id IN (SELECT id FROM appr)
     ORDER BY strategy_id, run_at DESC)
SELECT a.id, pr.run_id,
       EXISTS (SELECT 1 FROM strategy_mc_verdicts_current v
                WHERE v.strategy_id = a.id AND v.run_id::text = pr.run_id) AS covered
  FROM appr a LEFT JOIN pr ON pr.strategy_id = a.id
 ORDER BY a.id
"""
_SQL_CRITICAL = "SELECT value FROM pipeline_config WHERE key = 'mc_bh_critical_p'"
_MAX_NAMES = 8


def _query():
    """-> ([(strategy_id, primary_run_id|None, covered)], critical_present)."""
    import psycopg2
    with contextlib.closing(psycopg2.connect(os.environ['POSTGRES_URI'], connect_timeout=5)) as conn:
        with conn, conn.cursor() as cur:
            cur.execute(_SQL_COVERAGE)
            rows = [tuple(r) for r in cur.fetchall()]
            cur.execute(_SQL_CRITICAL)
            crit = cur.fetchone()
    return rows, bool(crit and crit[0] not in (None, ''))


def evaluate(rows: list, *, critical_present: bool):
    with_run = [(s, r, c) for s, r, c in rows if r]
    no_run = len(rows) - len(with_run)
    uncovered = [s for s, _, c in with_run if not c]
    n = len(with_run)
    tail = f' ({no_run} without a primary run)' if no_run else ''
    if not critical_present:
        return Status.WARN, (f'no fleet MC run yet (mc_bh_critical_p missing); '
                             f'{n - len(uncovered)}/{n} approved strategies covered{tail}')
    if uncovered:
        names = ', '.join(uncovered[:_MAX_NAMES]) + (' …' if len(uncovered) > _MAX_NAMES else '')
        return Status.FAIL, (f'{len(uncovered)}/{n} approved strategies uncovered: {names} — '
                             f'run scripts/run_mc_validation.py --strategy <sid>')
    return Status.PASS, f'{n}/{n} approved strategies have a verdict for their primary run{tail}'


@check(name='mc_verdict_coverage', tags=['strategies'], requires=['db'])
def _mc_verdict_coverage():
    """FAIL when an approved non-sleeve strategy's primary run has no current MC verdict."""
    try:
        rows, crit = _query()
    except Exception as e:  # noqa: BLE001
        return Status.SKIP, f'MC verdicts unreadable: {type(e).__name__}: {str(e)[:80]}'
    return evaluate(rows, critical_present=crit)
