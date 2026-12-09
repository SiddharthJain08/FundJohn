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
                                    [--layout auto|file|hive]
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
                  source: str = SNAPSHOT_SOURCE, layout: str = 'auto') -> dict:
    """-> {'by_date': {date: [tickers…]}, 'rows': n, 'layout': 'hive'|'file'|'none'}.
    Dates are inclusive ISO strings; None leaves that side open."""
    root = Path(master_dir) if master_dir is not None else _DEFAULT_MASTER
    files, layout = pick_files(root, date_from, date_to, layout)
    by_date: dict[str, list[str]] = {}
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
        scanner = dataset.scanner(columns=['ticker', 'date'], filter=flt,
                                  batch_size=65_536, use_threads=False)
        for batch in scanner.to_batches():
            if batch.num_rows == 0:
                continue
            tickers = batch.column(0).to_pylist()
            dates = batch.column(1).to_pylist()
            for t, d in zip(tickers, dates):
                by_date.setdefault(str(d)[:10], []).append(t)
            rows += batch.num_rows
    return {
        'by_date': {d: sorted(set(v)) for d, v in sorted(by_date.items())},
        'rows': rows,
        'layout': layout,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--from', dest='date_from', default=None)
    ap.add_argument('--to', dest='date_to', default=None)
    ap.add_argument('--master-dir', default=None)
    ap.add_argument('--source', default=SNAPSHOT_SOURCE)
    ap.add_argument('--layout', choices=['auto', 'file', 'hive'], default='auto')
    a = ap.parse_args(argv)
    out = snapshot_keys(a.date_from, a.date_to, master_dir=a.master_dir, source=a.source,
                        layout=a.layout)
    root = Path(a.master_dir) if a.master_dir else _DEFAULT_MASTER
    single = root / 'prices.parquet'
    out['total_rows'] = pq.read_metadata(single).num_rows if single.exists() else None
    out['peak_rss_kb'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    json.dump(out, sys.stdout)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
