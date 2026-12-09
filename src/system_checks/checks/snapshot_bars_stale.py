"""Storage-tagged check: no partial-day bar outlives its session.

`runIntradaySnapshotPrices` writes TODAY's partial daily bar into the prices
master with source 'alpaca-snapshot' so a regime redeploy sizes on the live
price. The session's final bar must replace it at the EOD collect. Until
2026-12-09 it did not: the snapshot flush advanced `data_coverage.date_to` to
today, the EOD collect saw no gap and skipped the ticker, and the partial bar
stayed in the master for good (231,921 rows on 50 dates, 06-09 -> 12-08).

FAIL when any 'alpaca-snapshot' row is dated before the latest completed
session (count, number of dates, oldest date). Rows dated on the latest
completed session or today are tolerated: today's are legitimate until the
close, and the latest session's are re-requested by the collector's snapshot
self-heal (OPENCLAW_SNAPSHOT_BARS_HEAL_DAYS) at the next collect. Repair for
older rows: scripts/refill_price_gap.js --source alpaca-snapshot --apply.

Bounded read: three columns of the trailing `_LOOKBACK_DAYS` window with a
source filter, streamed (src/data/snapshot_bars.py) — never the whole file.
"""
from __future__ import annotations

import os
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from ..registry import check
from ..types import Status

_MASTER_DIR = Path(os.environ.get('OPENCLAW_MASTER_DIR',
                                  '/root/openclaw/data/master'))
_LOOKBACK_DAYS = 400
_ET = ZoneInfo('America/New_York')


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _snapshot_keys(date_from: str, master_dir: Path) -> dict:
    try:
        from data.snapshot_bars import snapshot_keys
    except ImportError:  # imported as src.system_checks (pytest rootdir)
        from src.data.snapshot_bars import snapshot_keys
    return snapshot_keys(date_from, None, master_dir=master_dir)


def latest_completed_session(now: datetime, calendar_path: Path) -> str:
    """ISO date of the newest session whose close has passed at `now`.
    trading_calendar.parquet (active rows, per-day `close` HH:MM ET, half days
    included); weekday + 16:00 ET arithmetic when the calendar is unreadable."""
    et = now.astimezone(_ET)
    today = et.date()
    sessions: dict = {}
    try:
        import pyarrow.compute as pc
        import pyarrow.dataset as ds
        lo = today - timedelta(days=14)
        tab = ds.dataset(str(calendar_path), format='parquet').to_table(
            columns=['date', 'close', 'active'],
            filter=(pc.field('date') >= lo) & (pc.field('date') <= today)
            & (pc.field('active') == True))  # noqa: E712
        sessions = {d: c for d, c in zip(tab.column('date').to_pylist(),
                                         tab.column('close').to_pylist())}
    except Exception:  # noqa: BLE001 - fall through to weekday arithmetic
        sessions = {}
    if not sessions:
        sessions = {today - timedelta(days=i): '16:00' for i in range(15)
                    if (today - timedelta(days=i)).weekday() < 5}
    for d in sorted(sessions, reverse=True):
        if d < today:
            return d.isoformat()
        try:
            hh, mm = str(sessions[d] or '16:00').split(':')[:2]
            close = time(int(hh), int(mm))
        except ValueError:
            close = time(16, 0)
        if et.time() >= close:
            return d.isoformat()
    return (today - timedelta(days=15)).isoformat()


def evaluate(by_date: dict, latest_completed: str):
    total = sum(len(v) for v in by_date.values())
    if total == 0:
        return Status.PASS, 'no alpaca-snapshot rows in the trailing window'
    stale = {d: v for d, v in by_date.items() if d < latest_completed}
    if stale:
        n = sum(len(v) for v in stale.values())
        return Status.FAIL, (
            f'{n} alpaca-snapshot row(s) on {len(stale)} date(s) before the latest '
            f'completed session {latest_completed}, oldest {min(stale)} — partial-day '
            f'bars never replaced by the final bar; repair: '
            f'scripts/refill_price_gap.js --source alpaca-snapshot --apply')
    return Status.PASS, (f'{total} alpaca-snapshot row(s), none older than the latest '
                         f'completed session {latest_completed}')


@check(name='snapshot_bars_stale', tags=['storage', 'pipeline'], requires=[])
def _snapshot_bars_stale():
    """FAIL when a partial-day 'alpaca-snapshot' bar is older than the latest completed session."""
    if not (_MASTER_DIR / 'prices.parquet').exists() \
            and not (_MASTER_DIR / 'prices').is_dir():
        return Status.SKIP, f'no prices master under {_MASTER_DIR}'
    now = _now()
    date_from = (now.astimezone(_ET).date() - timedelta(days=_LOOKBACK_DAYS)).isoformat()
    try:
        out = _snapshot_keys(date_from, _MASTER_DIR)
    except Exception as e:  # noqa: BLE001
        return Status.SKIP, f'prices master unreadable: {type(e).__name__}: {str(e)[:80]}'
    latest = latest_completed_session(now, _MASTER_DIR / 'trading_calendar.parquet')
    return evaluate(out['by_date'], latest)
