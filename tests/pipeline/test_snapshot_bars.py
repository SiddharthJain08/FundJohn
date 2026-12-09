"""snapshot_bars.snapshot_keys: bounded lookup of 'alpaca-snapshot' rows.
Temp masters only — never data/master."""
import json
import subprocess
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from src.data import snapshot_bars as sb  # noqa: E402

ROWS = [
    {'ticker': 'AAA', 'date': '2025-12-30', 'close': 1.0, 'source': 'alpaca-snapshot'},
    {'ticker': 'AAA', 'date': '2026-12-07', 'close': 1.0, 'source': 'alpaca'},
    {'ticker': 'BBB', 'date': '2026-12-07', 'close': 2.0, 'source': 'alpaca-snapshot'},
    {'ticker': 'AAA', 'date': '2026-12-08', 'close': 1.1, 'source': 'alpaca-snapshot'},
    {'ticker': 'BTC-USD', 'date': '2026-12-08', 'close': 9.0, 'source': 'alpaca-snapshot'},
    {'ticker': '^VIX', 'date': '2026-12-08', 'close': 15.0, 'source': 'fmp'},
]


def _single(master: Path, rows=ROWS):
    master.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_parquet(master / 'prices.parquet', index=False)


def _hive(master: Path, rows=ROWS):
    df = pd.DataFrame(rows)
    for y, part in df.groupby(df['date'].str[:4]):
        d = master / 'prices' / f'year={y}'
        d.mkdir(parents=True, exist_ok=True)
        part.to_parquet(d / 'part-0.parquet', index=False)


def test_single_file_all_dates(tmp_path):
    _single(tmp_path)
    out = sb.snapshot_keys(master_dir=tmp_path)
    assert out['layout'] == 'file' and out['rows'] == 4
    assert out['by_date'] == {'2025-12-30': ['AAA'], '2026-12-07': ['BBB'],
                              '2026-12-08': ['AAA', 'BTC-USD']}


def test_window_is_inclusive(tmp_path):
    _single(tmp_path)
    out = sb.snapshot_keys('2026-12-07', '2026-12-07', master_dir=tmp_path)
    assert out['by_date'] == {'2026-12-07': ['BBB']} and out['rows'] == 1


def test_hive_preferred_when_as_new_and_year_pruned(tmp_path):
    _single(tmp_path)
    _hive(tmp_path)
    out = sb.snapshot_keys('2026-01-01', None, master_dir=tmp_path)
    assert out['layout'] == 'hive'
    assert out['by_date'] == {'2026-12-07': ['BBB'], '2026-12-08': ['AAA', 'BTC-USD']}
    files, _ = sb.pick_files(tmp_path, '2026-01-01', None)
    assert [f.parent.name for f in files] == ['year=2026']


def test_stale_hive_falls_back_to_single_file(tmp_path):
    _single(tmp_path)
    _hive(tmp_path, [r for r in ROWS if r['date'] < '2026-12-08'])
    out = sb.snapshot_keys('2026-12-01', None, master_dir=tmp_path)
    assert out['layout'] == 'file'
    assert out['by_date']['2026-12-08'] == ['AAA', 'BTC-USD']


def test_forced_layouts_read_each_store_separately(tmp_path):
    _single(tmp_path)                                             # file: 4 snapshot rows
    _hive(tmp_path, [dict(r, source='alpaca') if r['ticker'] == 'BBB' else r for r in ROWS])
    assert sb.snapshot_keys(master_dir=tmp_path, layout='file')['rows'] == 4
    h = sb.snapshot_keys(master_dir=tmp_path, layout='hive')
    assert h['layout'] == 'hive' and h['rows'] == 3 and '2026-12-07' not in h['by_date']
    assert sb.snapshot_keys(master_dir=tmp_path / 'nope', layout='hive')['layout'] == 'none'


def test_no_master_is_empty(tmp_path):
    assert sb.snapshot_keys(master_dir=tmp_path) == {'by_date': {}, 'rows': 0, 'layout': 'none'}


def test_cli_json(tmp_path):
    _single(tmp_path)
    r = subprocess.run([sys.executable, str(ROOT / 'src/data/snapshot_bars.py'),
                        '--from', '2026-12-08', '--master-dir', str(tmp_path)],
                       capture_output=True, text=True, check=True)
    out = json.loads(r.stdout)
    assert out['by_date'] == {'2026-12-08': ['AAA', 'BTC-USD']}
    assert out['total_rows'] == 6 and out['peak_rss_kb'] > 0
