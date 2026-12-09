# tests/scripts/test_measure_tracker_parity.py
"""Pure-function + seam tests for the two-checkout tracker parity tool. No DB, no masters."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _mod():
    spec = importlib.util.spec_from_file_location(
        'mtp', ROOT / 'scripts' / 'measure_tracker_parity.py')
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _run(trades=None, cfg='{"a": 1}', row='["x"]', sid='S_a'):
    return {'strategy_id': sid, 'trade_rows': trades if trades is not None else [[1], [2]],
            'config_json': cfg, 'run_row': row}


def test_replay_kwargs_maps_provenance_keys():
    m = _mod()
    cfg = {'start_date': '2020-01-01', 'end_date': '2021-01-01', 'max_hold_days': 21,
           'fill_model': 'same_close', 'gap_fill': 'open', 'financials_pit': True,
           'macro_pit': True, 'target_mode': 'atr_r', 'double_touch': 'stop',
           'event_gate': 'on', 'intraday_exit': 'off', 'asset_gate': 'g1',
           'rf': {'source': 'dgs3mo'}}
    kw, env = m.replay_kwargs(cfg)
    assert kw == {'start_date': '2020-01-01', 'end_date': '2021-01-01',
                  'max_hold_days': 21, 'fill_model': 'same_close'}
    assert env == {'OPENCLAW_BT_GAP_FILL': 'open', 'OPENCLAW_FINANCIALS_PIT': '1',
                   'OPENCLAW_MACRO_PIT': '1', 'OPENCLAW_EVENT_SAMEDAY_VISIBLE': '1',
                   'OPENCLAW_TARGET_MODE': 'atr_r',
                   'OPENCLAW_BT_DOUBLE_TOUCH': 'stop', 'OPENCLAW_BT_EVENT_GATE': '1',
                   'OPENCLAW_BT_INTRADAY_EXIT': '0', 'OPENCLAW_BT_ASSET_GATE': 'g1',
                   'OPENCLAW_RF_SOURCE': 'dgs3mo'}
    _, env2 = m.replay_kwargs({'financials_pit': False, 'event_gate': 'off',
                               'intraday_exit': 'on'})
    assert env2 == {'OPENCLAW_FINANCIALS_PIT': '0', 'OPENCLAW_MACRO_PIT': '0',
                    'OPENCLAW_EVENT_SAMEDAY_VISIBLE': '1',     # no key = pre-fix run
                    'OPENCLAW_BT_EVENT_GATE': '0', 'OPENCLAW_BT_INTRADAY_EXIT': '1'}
    # event-timing provenance: key false -> strict replay; key true -> kill switch
    assert m.replay_kwargs({'event_sameday_visible': False})[1]['OPENCLAW_EVENT_SAMEDAY_VISIBLE'] == '0'
    assert m.replay_kwargs({'event_sameday_visible': True})[1]['OPENCLAW_EVENT_SAMEDAY_VISIBLE'] == '1'


def test_compare_identical_ok(capsys):
    m = _mod()
    ok, lines = m.compare({'runs': {'r1': _run()}}, {'runs': {'r1': _run()}})
    assert ok
    assert lines == ['[tracker_parity] run=r1 sid=S_a trades=IDENTICAL regimes=IDENTICAL '
                     'config_json=IDENTICAL run_row=IDENTICAL']
    assert lines[0] in capsys.readouterr().out


def test_compare_reports_first_diff_index_and_config_keys():
    m = _mod()
    a = _run(trades=[[1], [2], [3]], cfg='{"a": 1, "b": 2, "c": 3}')
    b = _run(trades=[[1], [9]], cfg='{"a": 1, "b": 5, "d": 3}', row='["y"]')
    ok, lines = m.compare({'runs': {'r1': a}}, {'runs': {'r1': b}})
    assert not ok
    assert lines[0] == ('[tracker_parity] run=r1 sid=S_a trades=DIFF(n=3/2 first=1 '
                        'a=[2] b=[9]) regimes=IDENTICAL config_json=DIFF(keys=b,c,d) run_row=DIFF')


def test_compare_missing_run_is_diff():
    m = _mod()
    ok, lines = m.compare({'runs': {'r1': _run(), 'r2': _run()}}, {'runs': {'r1': _run()}})
    assert not ok
    assert 'run=r2' in lines[1] and 'DIFF' in lines[1]


def test_capture_one_strips_run_id_and_code_sha():
    m = _mod()
    cfg = json.dumps({'max_hold_days': 5})

    def fake(sid, conn, commit, instrument_class, **kw):
        assert commit is False and instrument_class == 'equity' and kw == {'fill_model': 'f'}
        cur = conn.cursor()
        cur.execute('INSERT INTO strategy_backtest_runs …',
                    ['RUNID', sid, 'SHA', 0.5, cfg])
        ub.psycopg2.extras.execute_values(
            cur, 'INSERT INTO strategy_backtest_regimes …', [['RUNID', 'LOW_VOL', 2]])
        ub.psycopg2.extras.execute_values(
            cur, 'INSERT INTO strategy_backtest_trades …', [['RUNID', 'AAA', 1.0]])
    ub = SimpleNamespace(psycopg2=SimpleNamespace(extras=SimpleNamespace(execute_values=None)),
                         run_backtest=fake, _resolve_instrument_class=lambda s: 'equity')
    out = m.capture_one(ub, 'S_a', {'fill_model': 'f'}, {'OPENCLAW_X': '1'})
    assert out['trade_rows'] == [['AAA', 1.0]]
    assert out['config_json'] == cfg
    assert out['regime_rows'] == [['LOW_VOL', 2]]
    assert json.loads(out['run_row']) == ['S_a', 0.5, {'max_hold_days': 5}]
    assert ub.psycopg2.extras.execute_values is None  # patch restored


def test_rows_json_seam_never_touches_db(tmp_path, monkeypatch):
    m = _mod()
    import psycopg2

    def boom(*a, **k):
        raise AssertionError('DB touched')
    monkeypatch.setattr(psycopg2, 'connect', boom)
    p = tmp_path / 'rows.json'
    p.write_text(json.dumps([['r1', 'S_a', {'gap_fill': 'open'}],
                             ['r2', 'S_b', '{"x": 1}']]))
    assert m.load_rows(rows_json=str(p)) == [('r1', 'S_a', {'gap_fill': 'open'}),
                                             ('r2', 'S_b', {'x': 1})]


def test_config_key_order_is_not_a_diff_and_changed_value_lists_key():
    m = _mod()
    a = _run(cfg='{"a": 1, "b": 2}', row='["S_a", {"a": 1, "b": 2}]')
    b = _run(cfg='{"b": 2, "a": 1}', row='["S_a", {"b": 2, "a": 1}]')
    ok, lines = m.compare({'runs': {'r': a}}, {'runs': {'r': b}})
    assert ok and 'config_json=IDENTICAL' in lines[0]
    c = _run(cfg='{"a": 1, "b": 3}', row='["S_a", {"a": 1, "b": 3}]')
    ok, lines = m.compare({'runs': {'r': a}}, {'runs': {'r': c}})
    assert not ok and 'config_json=DIFF(keys=b)' in lines[0]


def test_nan_in_trade_rows_normalised_and_regimes_compared():
    m = _mod()
    nan = float('nan')
    assert m._clean([[nan, 1.0]]) == [[None, 1.0]]
    a = _run(trades=[[nan]])
    b = _run(trades=[[float('nan')]])
    assert m.compare({'runs': {'r': a}}, {'runs': {'r': b}})[0]
    ra = dict(_run(), regime_rows=[['LOW_VOL', 1]])
    rb = dict(_run(), regime_rows=[['LOW_VOL', 2]])
    ok, lines = m.compare({'runs': {'r': ra}}, {'runs': {'r': rb}})
    assert not ok and 'regimes=DIFF' in lines[0]


def test_capture_one_raises_without_config_json():
    m = _mod()

    def fake(sid, conn, commit, instrument_class, **kw):
        conn.cursor().execute('INSERT INTO strategy_backtest_runs …', ['R', sid, 'SHA', 1])
    ub = SimpleNamespace(psycopg2=SimpleNamespace(extras=SimpleNamespace(execute_values=None)),
                         run_backtest=fake, _resolve_instrument_class=lambda s: 'equity')
    with pytest.raises(RuntimeError):
        m.capture_one(ub, 'S_a', {}, {})


def test_main_exit_codes_for_bad_inputs(tmp_path, capsys):
    m = _mod()
    good = tmp_path / 'g.json'
    good.write_text(json.dumps({'runs': {'r': _run()}}))
    bad = tmp_path / 'bad.json'
    bad.write_text('{not json')
    assert m.main(['compare', str(good), str(tmp_path / 'missing.json')]) == 2
    assert m.main(['compare', str(good), str(bad)]) == 2
    assert 'ERROR' in capsys.readouterr().err
    assert m.main(['compare', str(good), str(good)]) == 0


def test_capture_one_ignores_hot_table_insert():
    """strategy_backtest_trades_primary (Stream E) replays the same rows; counting it doubled every trade."""
    m = _mod()
    cfg = json.dumps({'max_hold_days': 5})

    def fake(sid, conn, commit, instrument_class, **kw):
        cur = conn.cursor()
        cur.execute('INSERT INTO strategy_backtest_runs …', ['RUNID', sid, 'SHA', 0.5, cfg])
        ub.psycopg2.extras.execute_values(
            cur, 'INSERT INTO strategy_backtest_trades (run_id, …)', [['RUNID', 'AAA', 1.0]])
        ub.psycopg2.extras.execute_values(
            cur, 'INSERT INTO strategy_backtest_trades_primary (run_id, …)', [['RUNID', 'AAA', 1.0]])
    ub = SimpleNamespace(psycopg2=SimpleNamespace(extras=SimpleNamespace(execute_values=None)),
                         run_backtest=fake, _resolve_instrument_class=lambda s: 'equity')
    out = m.capture_one(ub, 'S_a', {}, {})
    assert out['trade_rows'] == [['AAA', 1.0]]


def test_compare_ignore_keys_drops_added_config_key_everywhere(capsys):
    m = _mod()
    a = _run(row=json.dumps(['x', json.dumps({'a': 1})]))  # run_row embeds the config JSON string
    b = dict(a)
    ca = json.loads(a['config_json']); ca['macro_pit'] = False
    b['config_json'] = json.dumps(ca, sort_keys=True)
    b['run_row'] = json.dumps(['x', json.dumps({'a': 1, 'macro_pit': False})])
    ok, lines = m.compare({'runs': {'r': a}}, {'runs': {'r': b}})
    assert not ok and 'keys=macro_pit' in lines[0] and 'run_row=DIFF' in lines[0]
    ok, lines = m.compare({'runs': {'r': a}}, {'runs': {'r': b}}, ignore=('macro_pit',))
    assert ok and 'config_json=IDENTICAL' in lines[0] and 'run_row=IDENTICAL' in lines[0]


def test_main_compare_ignore_keys_flag(tmp_path):
    m = _mod()
    a = _run()
    b = dict(a)
    ca = json.loads(a['config_json']); ca['macro_pit'] = True
    b['config_json'] = json.dumps(ca, sort_keys=True)
    pa, pb = tmp_path / 'a.json', tmp_path / 'b.json'
    pa.write_text(json.dumps({'runs': {'r': a}})); pb.write_text(json.dumps({'runs': {'r': b}}))
    assert m.main(['compare', str(pa), str(pb)]) == 1
    assert m.main(['compare', str(pa), str(pb), '--ignore-keys', 'macro_pit']) == 0
