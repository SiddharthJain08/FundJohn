"""Strategies-tagged check: every exit-search-eligible strategy (registry
approved, not a benchmark sleeve, an enforced current MC verdict row of
`pass` — gate.strategy_verdict(enforced_only=True) == 'pass') has a live
(non-superseded) Stage 2 exit-search row for its CURRENT primary run, as the
searched run (base_run_id) or the run an applied search created (new_run_id).

Uncovered strategies are picked up by
`scripts/run_mc_validation.py --exit-search-backlog`; until then they trade
on their unsearched exit geometry — WARN, not FAIL.
Precedence: DB unreadable -> SKIP; any uncovered -> WARN (names up to 8);
else PASS. Read-only: one SELECT.
"""
from __future__ import annotations

import contextlib
import os

from ..registry import check
from ..types import Status

_SQL_COVERAGE = """
WITH elig AS (
    SELECT r.id FROM strategy_registry r
     WHERE r.status = 'approved'
       AND lower(coalesce(r.parameters ->> 'benchmark_sleeve', 'false')) <> 'true'
       AND EXISTS (SELECT 1 FROM strategy_mc_verdicts_current v
                    WHERE v.strategy_id = r.id AND v.verdict = 'pass'
                      AND (v.config ->> 'enforced') = 'true')),
pr AS (
    SELECT DISTINCT ON (strategy_id) strategy_id, run_id
      FROM strategy_backtest_runs
     WHERE primary_window AND strategy_id IN (SELECT id FROM elig)
     ORDER BY strategy_id, run_at DESC)
SELECT pr.strategy_id, pr.run_id::text,
       EXISTS (SELECT 1 FROM strategy_mc_searches s
                WHERE s.strategy_id = pr.strategy_id AND s.stage = 'exit'
                  AND NOT s.superseded
                  AND (s.base_run_id = pr.run_id OR s.new_run_id = pr.run_id)) AS covered
  FROM pr
 ORDER BY pr.strategy_id
"""
_MAX_NAMES = 8


def _query() -> list:
    """-> [(strategy_id, primary_run_id, covered)]."""
    import psycopg2
    with contextlib.closing(psycopg2.connect(os.environ['POSTGRES_URI'], connect_timeout=5)) as conn:
        with conn, conn.cursor() as cur:
            cur.execute(_SQL_COVERAGE)
            return [tuple(r) for r in cur.fetchall()]


def evaluate(rows: list):
    n = len(rows)
    uncovered = [s for s, _, c in rows if not c]
    if uncovered:
        names = ', '.join(uncovered[:_MAX_NAMES]) + (' …' if len(uncovered) > _MAX_NAMES else '')
        return Status.WARN, (f'{len(uncovered)}/{n} exit-search-eligible strategies have no exit '
                             f'search for their primary run: {names} — run '
                             f'scripts/run_mc_validation.py --exit-search-backlog')
    return Status.PASS, f'{n}/{n} exit-search-eligible strategies searched on their primary run'


@check(name='mc_exit_search_coverage', tags=['strategies'], requires=['db'])
def _mc_exit_search_coverage():
    """WARN when an MC-passing approved strategy's primary run has no exit search."""
    try:
        rows = _query()
    except Exception as e:  # noqa: BLE001
        return Status.SKIP, f'exit searches unreadable: {type(e).__name__}: {str(e)[:80]}'
    return evaluate(rows)
