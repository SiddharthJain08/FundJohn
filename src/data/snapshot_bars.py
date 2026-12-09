#!/usr/bin/env python3
"""Bounded lookup of intraday-snapshot rows left in the prices master.

`runIntradaySnapshotPrices` (src/pipeline/collector.js) writes TODAY's partial
daily bar with source 'alpaca-snapshot' so a regime redeploy can size on the
live price. Such a row is only legitimate until the session's final bar replaces
it. This module finds the (ticker, date) keys that are still snapshot-sourced,
for three consumers:

  * the collector's snapshot self-heal (re-request those tickers at the EOD
    collect regardless of data_coverage);
  * the `snapshot_bars_stale` system check;
  * the repair mode of scripts/refill_price_gap.js (`--source alpaca-snapshot`).

Memory: never a whole-file read. The scan streams record batches of three
columns (ticker, date, source) with a pushed-down filter, from the hive year
parts that overlap the window when the hive tree is at least as new as the
single file, else from the single file (row-group pruned on `date`).

CLI (JSON on stdout):
  python3 src/data/snapshot_bars.py [--from YYYY-MM-DD] [--to YYYY-MM-DD]
                                    [--master-dir DIR] [--source NAME]
                                    [--layout auto|file|hive] [--with-ohlc] [--with-splits]
"""
from __future__ import annotations

import argparse
import json
import resource
import sys
from pathlib import Path

import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.parquet as pq

SNAPSHOT_SOURCE = 'alpaca-snapshot'
_DEFAULT_MASTER = Path(__file__).resolve().parents[2] / 'data' / 'master'


def _max_date_from_footers(files) -> str | None:
    """Max `date` (string column) from row-group footer stats; None = unknown."""
    best = None
    for f in files:
        md = pq.ParquetFile(f).metadata
        if md.num_row_groups == 0:
            continue
        idx = md.schema.to_arrow_schema().get_field_index('date')
        for g in range(md.num_row_groups):
            st = md.row_group(g).column(idx).statistics
            if st is None or not st.has_min_max:
                return None
            m = str(st.max)
            if best is None or m > best:
                best = m
    return best


def _year_of(part: Path) -> int | None:
    try:
        return int(part.parent.name.split('=', 1)[1])
    except (IndexError, ValueError):
        return None


def pick_files(master_dir: Path, date_from: str | None, date_to: str | None,
               layout: str = 'auto'):
    """-> (files, layout). 'auto': hive year parts overlapping the window when
    the tree is proven at least as new as prices.parquet, otherwise the single
    file. 'file' / 'hive' force one store (the repair tool verifies BOTH, since
    the hive dual-write is best-effort and never raises)."""
    single = master_dir / 'prices.parquet'
    parts = sorted((master_dir / 'prices').glob('year=*/part-0.parquet'))
    if layout == 'file':
        return ([single], 'file') if single.exists() else ([], 'none')
    if parts:
        fresh = layout == 'hive' or not single.exists()
        if not fresh:
            try:
                hive_max = _max_date_from_footers(parts)
                file_max = _max_date_from_footers([single])
                fresh = hive_max is not None and file_max is not None and hive_max >= file_max
            except Exception:  # noqa: BLE001 - unreadable footer = unproven tree
                fresh = False
        if fresh:
            y_lo = int(date_from[:4]) if date_from else None
            y_hi = int(date_to[:4]) if date_to else None
            keep = [p for p in parts
                    if (y := _year_of(p)) is not None
                    and (y_lo is None or y >= y_lo) and (y_hi is None or y <= y_hi)]
            return keep, 'hive'
    if layout != 'hive' and single.exists():
        return [single], 'file'
    return [], 'none'


def snapshot_keys(date_from: str | None = None, date_to: str | None = None, *,
                  master_dir: Path | str | None = None,
                  source: str = SNAPSHOT_SOURCE, layout: str = 'auto',
                  with_ohlc: bool = False) -> dict:
    """-> {'by_date': {date: [tickers…]}, 'rows': n, 'layout': 'hive'|'file'|'none'}.
    Dates are inclusive ISO strings; None leaves that side open. `with_ohlc`
    adds 'ohlc': {date: {ticker: [high, low, close]}} — the STORED snapshot
    values the repair tool compares a fetched bar against before replacing."""
    root = Path(master_dir) if master_dir is not None else _DEFAULT_MASTER
    files, layout = pick_files(root, date_from, date_to, layout)
    by_date: dict[str, list[str]] = {}
    ohlc: dict[str, dict] = {}
    rows = 0
    if files:
        flt = pc.field('source') == source
        if date_from:
            flt = flt & (pc.field('date') >= date_from)
        if date_to:
            flt = flt & (pc.field('date') <= date_to)
        # Explicit file list, no partitioning: the hive parts carry `date` as a
        # real column, the `year=` directory key is not needed.
        dataset = ds.dataset([str(f) for f in files], format='parquet')
        cols = ['ticker', 'date'] + (['high', 'low', 'close'] if with_ohlc else [])
        scanner = dataset.scanner(columns=cols, filter=flt,
                                  batch_size=65_536, use_threads=False)
        for batch in scanner.to_batches():
            if batch.num_rows == 0:
                continue
            tickers = batch.column(0).to_pylist()
            dates = batch.column(1).to_pylist()
            for t, d in zip(tickers, dates):
                by_date.setdefault(str(d)[:10], []).append(t)
            if with_ohlc:
                hs, ls, cs = (batch.column(i).to_pylist() for i in (2, 3, 4))
                for t, d, h, l, c in zip(tickers, dates, hs, ls, cs):
                    ohlc.setdefault(str(d)[:10], {})[t] = [_num(h), _num(l), _num(c)]
            rows += batch.num_rows
    out = {
        'by_date': {d: sorted(set(v)) for d, v in sorted(by_date.items())},
        'rows': rows,
        'layout': layout,
    }
    if with_ohlc:
        out['ohlc'] = ohlc
    return out


def _num(x):
    """JSON-safe float: None for null / NaN / inf."""
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float('inf'), float('-inf')) else None


_SPLIT_TYPES = ('forward_split', 'reverse_split', 'stock_dividend')
_PENDING_RE = None


def split_events(*, master_dir: Path | str | None = None, date_from: str | None = None,
                 pending_path: Path | str | None = None) -> dict:
    """-> {ticker: [{'ex_date', 'ratio', 'source'}…]} for every forward / reverse
    split and stock dividend with ex_date >= date_from, as the UNION of
    corporate_actions.parquet and data/.pending_split_rebackfills.txt (the split
    watcher's queue). Tickers are in universe form (BRK.B -> BRK-B).

    Why the repair and the self-heal need it (docs/reference/
    sp7-adjustment-convention.md §4): bars are stored split-adjusted AS OF THE
    DAY THEY WERE FETCHED. A bar fetched today for a date before a later split's
    ex-date comes back on the post-split basis while its stored neighbours are
    still on the old one, until the audited supersede re-backfill restates the
    whole history. So a key with key_date < ex_date <= today must not be
    re-fetched piecemeal."""
    import re
    root = Path(master_dir) if master_dir is not None else _DEFAULT_MASTER
    out: dict[str, list[dict]] = {}
    seen: set = set()

    def _add(ticker, ex_date, ratio, source):
        t = str(ticker).strip().upper().replace('.', '-')
        ex = str(ex_date)[:10]
        if not t or len(ex) != 10 or (date_from and ex < date_from) or (t, ex) in seen:
            return
        seen.add((t, ex))
        out.setdefault(t, []).append({'ex_date': ex, 'ratio': ratio, 'source': source})

    ca = root / 'corporate_actions.parquet'
    if ca.exists():
        tab = pq.read_table(ca, columns=['symbol', 'action_type', 'ex_date', 'new_rate', 'old_rate'])
        for r in tab.to_pylist():
            if r['action_type'] not in _SPLIT_TYPES:
                continue
            n, o = _num(r.get('new_rate')), _num(r.get('old_rate'))
            ratio = f'{n:g}-for-{o:g}' if n and o else r['action_type']
            _add(r['symbol'], r['ex_date'], ratio, 'corporate_actions')
    pend = Path(pending_path) if pending_path is not None else root.parent / '.pending_split_rebackfills.txt'
    if pend.exists():
        rx = re.compile(r'^\S+\s+(\S+)\s+ex=(\d{4}-\d{2}-\d{2})\s+ratio=(.+?)\s*$')
        for line in pend.read_text(errors='replace').splitlines():
            m = rx.match(line.strip())
            if m:
                _add(m.group(1), m.group(2), m.group(3), 'pending_rebackfill')
    for v in out.values():
        v.sort(key=lambda e: e['ex_date'])
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--from', dest='date_from', default=None)
    ap.add_argument('--to', dest='date_to', default=None)
    ap.add_argument('--master-dir', default=None)
    ap.add_argument('--source', default=SNAPSHOT_SOURCE)
    ap.add_argument('--layout', choices=['auto', 'file', 'hive'], default='auto')
    ap.add_argument('--with-ohlc', action='store_true')
    ap.add_argument('--with-splits', action='store_true')
    a = ap.parse_args(argv)
    out = snapshot_keys(a.date_from, a.date_to, master_dir=a.master_dir, source=a.source,
                        layout=a.layout, with_ohlc=a.with_ohlc)
    if a.with_splits:
        dates = list(out['by_date'])
        out['splits'] = split_events(master_dir=a.master_dir,
                                     date_from=min(dates) if dates else a.date_from)
    root = Path(a.master_dir) if a.master_dir else _DEFAULT_MASTER
    single = root / 'prices.parquet'
    out['total_rows'] = pq.read_metadata(single).num_rows if single.exists() else None
    out['peak_rss_kb'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    json.dump(out, sys.stdout)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
