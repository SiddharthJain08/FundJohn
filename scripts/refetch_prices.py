#!/usr/bin/env python3
"""scripts/refetch_prices.py — all-asset intraday-snapshot price refetch for
the regime prefetch (OPENCLAW_INTRADAY_15MIN_PREFETCH). Sets the prefetch
sentinel, delegates the actual fetch to the JS collector's intraday-snapshot
stage (today's partial daily bar across equity/ETF/crypto/index/forex), then
verifies freshness from the sentinel that stage writes (NOT data_coverage — a
partial bar is not coverage). Never deletes master rows (collector is append-dedup).

Exit 0 = fresh prices written + sentinel 'done'. Exit 1 = sentinel 'failed'.
"""
import argparse
import datetime as dt
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.execution import intraday_prefetch as p   # noqa: E402

# Freshness signal = the snapshot run's own success sentinel.
#
# Until 2026-12-09 this read data_coverage (`date_to >= today`), relying on the
# snapshot flush to advance coverage. That advance was the defect: a partial
# intraday bar counted as coverage, the EOD collect saw no gap, and the final
# daily bar never replaced it (231,921 partial rows, 06-09 -> 12-08). Snapshot
# rows no longer touch data_coverage (store._commitPriceCoverage), so the
# collector's `--intraday-snapshot` stage writes a sentinel after its flush made
# rows durable (collector.js `_writeSnapshotSentinel`):
#   {"date": "<ET date>", "rows": <durable rows>, "finished_at": "<ISO UTC>"}
# rc == 0 from the collector remains the primary gate; the sentinel is the
# secondary guard that rows for TODAY actually landed in THIS run.
SENTINEL_DEFAULT = ROOT / 'output' / 'intraday_snapshot_last.json'


def _sentinel_path() -> Path:
    return Path(os.environ.get('OPENCLAW_SNAPSHOT_SENTINEL') or SENTINEL_DEFAULT)


def _redis():
    try:
        import redis
        url = os.environ.get('REDIS_URL')
        if not url:
            return None
        return redis.from_url(url, socket_connect_timeout=3, decode_responses=True)
    except Exception:
        return None


def _run_price_fill(date: str) -> int:
    """Invoke the JS collector's all-asset intraday-snapshot stage. Returns
    its exit code.

    124 = timeout (20 min), 125 = spawn error (node not on PATH / OSError),
    any other non-zero = collector reported failure.
    """
    cmd = ['node', str(ROOT / 'src' / 'pipeline' / 'run_collector_once.js'), '--intraday-snapshot']
    try:
        proc = subprocess.run(cmd, cwd=str(ROOT), timeout=20 * 60,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if proc.returncode != 0:
            print(proc.stdout.decode('utf-8', errors='replace')[-2000:])
        return proc.returncode
    except subprocess.TimeoutExpired:
        return 124
    except Exception as exc:
        print(f'[refetch] spawn error: {exc}')
        return 125


def _min_equity_frac() -> float:
    try:
        f = float(os.environ.get('OPENCLAW_SNAPSHOT_MIN_EQUITY_FRAC', '0.5'))
    except ValueError:
        return 0.5
    return f if 0.0 <= f <= 1.0 else 0.5


def _freshness_ok(date: str, not_before: dt.datetime | None = None) -> tuple[bool, int]:
    """True + durable-row-count when the snapshot sentinel says a snapshot for
    `date` landed. With `not_before` (the start of the calling run) a sentinel
    finished earlier is rejected, so a run whose snapshot failed or wrote
    nothing cannot pass on an earlier run's sentinel. Without it (the redeploy
    gate, already bound to its episode's `done` status) any snapshot of `date`
    counts — the same meaning the old coverage test had.

    Rows alone are not enough: the snapshot fetches equities, crypto and
    index/forex separately and each class fails soft, so a run whose equity
    call failed still writes a few crypto/index rows. The sentinel carries
    per-class `requested` / `built` counts and the run is fresh only when at
    least `OPENCLAW_SNAPSHOT_MIN_EQUITY_FRAC` (default 0.5) of the requested
    equity tickers got a row (no equity requested -> rows > 0 suffices).

    Missing / unreadable / other-day / zero-row / count-less / equity-starved
    sentinel -> (False, 0).
    """
    try:
        import json
        s = json.loads(_sentinel_path().read_text())
        rows = int(s.get('rows') or 0)
        if s.get('date') != date or rows <= 0:
            return (False, 0)
        req = int((s.get('requested') or {})['equity'])
        got = int((s.get('built') or {})['equity'])
        need = _min_equity_frac() * req
        if req > 0 and got < need:
            print(f'[refetch] snapshot not fresh: equity rows {got}/{req} requested '
                  f'(< {_min_equity_frac():.0%})')
            return (False, 0)
        if not_before is not None:
            fin = dt.datetime.fromisoformat(str(s.get('finished_at')).replace('Z', '+00:00'))
            if fin.tzinfo is None:
                fin = fin.replace(tzinfo=dt.timezone.utc)
            if fin < not_before:
                return (False, 0)
        return (True, rows)
    except FileNotFoundError:
        return (False, 0)
    except (KeyError, TypeError):
        print('[refetch] snapshot sentinel has no per-class counts — not fresh')
        return (False, 0)
    except Exception as e:
        print(f'[refetch] freshness check error: {e}')
        return (False, 0)


def run(date: str, episode: str | None = None) -> int:
    try:
        r = _redis()
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        if episode is not None:
            # Episode-bound (tick-3 gate) refetch: FORCE-overwrite any stale
            # sentinel so the gate's done/freshness check binds to THIS
            # transition's episode. set_prefetch_done/failed below preserve it.
            p.set_prefetch_running(r, date, target_state='(refetch)',
                                   episode=episode, started_at=now)
        elif p.should_prefetch(r, date, episode=f'{date}:refetch'):
            # Legacy/standalone refetch: only set running if no sentinel exists.
            p.set_prefetch_running(r, date, target_state='(refetch)',
                                   episode=f'{date}:refetch', started_at=now)
        t0 = dt.datetime.now(dt.timezone.utc)
        rc = _run_price_fill(date)
        fresh, n = _freshness_ok(date, not_before=t0)
        fin = dt.datetime.now(dt.timezone.utc).isoformat()
        if rc == 0 and fresh:
            p.set_prefetch_done(r, date, n_tickers=n, finished_at=fin)
            print(f'[refetch] done n_tickers={n}')
            return 0
        p.set_prefetch_failed(r, date, error=f'rc={rc} fresh={fresh}', finished_at=fin)
        print(f'[refetch] FAILED rc={rc} fresh={fresh}')
        return 1
    except Exception as exc:
        print(f'[refetch] unhandled exception: {exc}')
        try:
            r_err = _redis()
            p.set_prefetch_failed(r_err, date, error=f'exception: {exc}')
        except Exception:
            pass
        return 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--date', default=dt.date.today().isoformat())
    ap.add_argument('--episode', default=None)
    args = ap.parse_args(argv)
    return run(args.date, episode=args.episode)


if __name__ == '__main__':
    raise SystemExit(main())
