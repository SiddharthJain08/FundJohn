"""run_backtest strategy_params seam (mc Stage 3, task 1) — all IO mocked.

Same harness technique as test_tail_stats_backtest_wiring.py: prices,
regimes, strategy loading, simulation, DB and subprocesses are patched.
"""
from __future__ import annotations

import json
import os
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'src'))

from backtest import unified_backtest as ub  # noqa: E402
from strategies import tuned_params as tp  # noqa: E402
from strategies.base import BaseStrategy, CANONICAL_REGIMES  # noqa: E402


class _SpyStrategy(BaseStrategy):
    id = 'zzt_stub_params'
    min_lookback = 1
    active_in_regimes = list(CANONICAL_REGIMES)
    calls: list = []

    def __init__(self, *args, **kwargs):
        type(self).calls.append((args, kwargs))
        super().__init__(*args, **kwargs)

    def default_parameters(self):
        return {'a': 0, 'b': 2}

    def generate_signals(self, prices, regime, universe, aux_data=None):
        return []


def _run(*, strategy_params=None, tuned=None, conn='mock'):
    _SpyStrategy.calls = []
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value = mock_cur
    idx = pd.date_range('2024-01-01', periods=10, freq='D')
    close_wide = pd.DataFrame({'ZZT1': [100.0] * 10}, index=idx)
    close_wide.index.name = 'date'
    regimes = pd.Series(['LOW_VOL'] * 10, index=idx)
    sim = {'trades': [], 'universe_sizes': [], 'days_processed': 0,
           'days_with_signals': 0, 'static_universe': ['ZZT1'], 'min_lookback': 1}
    load_calls = []

    def _fake_load(cur, sid):
        load_calls.append(sid)
        return dict(tuned or {})

    with ExitStack() as st:
        st.enter_context(patch.dict(os.environ, {'OPENCLAW_BT_ASSET_GATE': 'off',
                                                 'OPENCLAW_BT_SPREAD_COSTS': '0'}))
        os.environ.pop('OPENCLAW_BT_TEARSHEET', None)
        st.enter_context(patch('backtest.unified_backtest.load_prices_panels',
                               return_value=(close_wide, {'ZZT1': close_wide})))
        st.enter_context(patch('backtest.unified_backtest.load_regimes', return_value=regimes))
        st.enter_context(patch('backtest.unified_backtest.load_strategy_class',
                               return_value=_SpyStrategy))
        st.enter_context(patch('backtest.unified_backtest.find_strategy_file',
                               return_value=str(ROOT / 'src/strategies/implementations/momentum_12_1.py')))
        st.enter_context(patch('backtest.unified_backtest._code_sha', return_value='abc'))
        st.enter_context(patch('backtest.unified_backtest._configured_max_hold_days', return_value=21))
        st.enter_context(patch('backtest.unified_backtest._per_bar_simulate', return_value=sim))
        st.enter_context(patch('backtest.unified_backtest.psycopg2.extras.execute_values'))
        st.enter_context(patch('backtest.unified_backtest.subprocess.run'))
        st.enter_context(patch('backtest.backtest_panel.rebuild', create=True))
        st.enter_context(patch('montecarlo.hook.spawn_on_primary_run', MagicMock()))
        st.enter_context(patch.object(tp, 'load_strict', side_effect=_fake_load))
        kwargs = {}
        if strategy_params is not None:
            kwargs['strategy_params'] = strategy_params
        ub.run_backtest('zzt_stub_params', conn=mock_conn, commit=False,
                        generate_tearsheet=False, **kwargs)
    cfg = None
    for c in mock_cur.execute.call_args_list:
        sql = c.args[0]
        if 'INSERT INTO strategy_backtest_runs' in sql:
            cfg = json.loads(c.args[1][14])
    assert cfg is not None
    return _SpyStrategy.calls, cfg, load_calls


def test_no_tuned_row_instantiates_with_no_arguments_and_config_unchanged():
    calls, cfg, load_calls = _run()
    assert calls == [((), {})]
    assert 'strategy_params' not in cfg and 'strategy_params_source' not in cfg
    assert load_calls == ['zzt_stub_params']


def test_tuned_row_instantiates_with_parameters_and_records_source():
    calls, cfg, _ = _run(tuned={'b': 5})
    assert calls == [((), {'parameters': {'b': 5}})]
    assert cfg['strategy_params'] == {'b': 5}
    assert cfg['strategy_params_source'] == 'tuned'


def test_explicit_dict_wins_over_tuned_row_without_db_read():
    calls, cfg, load_calls = _run(strategy_params={'a': 9}, tuned={'b': 5})
    assert calls == [((), {'parameters': {'a': 9}})]
    assert cfg['strategy_params'] == {'a': 9}
    assert cfg['strategy_params_source'] == 'explicit'
    assert load_calls == []


def test_explicit_empty_means_defaults_even_with_tuned_row():
    calls, cfg, load_calls = _run(strategy_params={}, tuned={'b': 5})
    assert calls == [((), {})]
    assert 'strategy_params' not in cfg
    assert load_calls == []


def test_explicit_non_json_params_fail_fast():
    with pytest.raises(ValueError):
        _run(strategy_params={'a': object()})


def test_conn_none_resolves_on_short_lived_connection(monkeypatch):
    fake_conn = MagicMock()
    connects = []
    monkeypatch.setattr(ub.psycopg2, 'connect', lambda uri: connects.append(uri) or fake_conn)
    monkeypatch.setenv('POSTGRES_URI', 'postgresql://zzt-fake/db')
    seen = []
    monkeypatch.setattr(tp, 'load_strict', lambda cur, sid: seen.append(sid) or {'b': 7})
    assert ub._resolve_run_strategy_params('S_x', None, None) == ({'b': 7}, 'tuned')
    assert connects == ['postgresql://zzt-fake/db'] and seen == ['S_x']
    fake_conn.close.assert_called_once()


def test_conn_none_connect_failure_is_defaults(monkeypatch):
    def _boom(uri):
        raise RuntimeError('no db')
    monkeypatch.setattr(ub.psycopg2, 'connect', _boom)
    monkeypatch.setenv('POSTGRES_URI', 'postgresql://zzt-fake/db')
    assert ub._resolve_run_strategy_params('S_x', None, None) == ({}, 'defaults')


def test_cli_strategy_params_passes_through(monkeypatch):
    captured = {}
    monkeypatch.setattr(ub, 'run_backtest', lambda sid, **kw: captured.update({'sid': sid, **kw}) or 'r')
    monkeypatch.setattr(ub, '_resolve_instrument_class', lambda sid, filepath=None: 'equity')
    monkeypatch.setattr(sys, 'argv', ['prog', '--strategy-id', 'S_solo', '--strategy-params', '{"a": 3}'])
    assert ub.main() == 0
    assert captured['strategy_params'] == {'a': 3}


def test_cli_without_strategy_params_does_not_pass_kwarg(monkeypatch):
    captured = {}
    monkeypatch.setattr(ub, 'run_backtest', lambda sid, **kw: captured.update(kw) or 'r')
    monkeypatch.setattr(ub, '_resolve_instrument_class', lambda sid, filepath=None: 'equity')
    monkeypatch.setattr(sys, 'argv', ['prog', '--strategy-id', 'S_solo'])
    assert ub.main() == 0
    assert 'strategy_params' not in captured


@pytest.mark.parametrize('bad', ['[1]', 'not json'])
def test_cli_rejects_non_object(monkeypatch, bad):
    monkeypatch.setattr(ub, 'run_backtest', lambda sid, **kw: 'r')
    monkeypatch.setattr(sys, 'argv', ['prog', '--strategy-id', 'S_solo', '--strategy-params', bad])
    with pytest.raises(SystemExit):
        ub.main()


def test_cli_rejects_with_all_live(monkeypatch):
    monkeypatch.setattr(ub, 'run_backtest', lambda sid, **kw: 'r')
    monkeypatch.setattr(ub, '_all_live_strategies', lambda: ['S_a'])
    monkeypatch.setattr(sys, 'argv', ['prog', '--all-live', '--strategy-params', '{"a": 1}'])
    with pytest.raises(SystemExit):
        ub.main()


class _StatusConn:
    """Caller connection fake with a psycopg2-style transaction status."""

    def __init__(self, status):
        self.status = status
        self.cursors = []

    def get_transaction_status(self):
        return self.status

    def cursor(self):
        c = MagicMock()
        c.connection = self
        self.cursors.append(c)
        return c


def test_idle_caller_connection_is_never_touched(monkeypatch):
    import psycopg2.extensions as ext
    caller = _StatusConn(ext.TRANSACTION_STATUS_IDLE)
    short = MagicMock()
    monkeypatch.setattr(ub.psycopg2, 'connect', lambda uri: short)
    monkeypatch.setenv('POSTGRES_URI', 'postgresql://zzt-fake/db')
    used = []
    monkeypatch.setattr(tp, 'load_strict', lambda cur, sid: used.append(cur) or {'b': 4})
    assert ub._resolve_run_strategy_params('S_x', None, caller) == ({'b': 4}, 'tuned')
    assert caller.cursors == []
    assert used == [short.cursor.return_value]
    short.close.assert_called_once()


def test_in_transaction_caller_connection_gets_savepoint_read():
    import psycopg2.extensions as ext
    caller = _StatusConn(ext.TRANSACTION_STATUS_INTRANS)
    caller.autocommit = False
    out = ub._resolve_run_strategy_params('S_x', None, caller)
    assert out == ({}, 'defaults')
    assert len(caller.cursors) == 1
    sqls = [c.args[0] for c in caller.cursors[0].execute.call_args_list]
    assert sqls[0].startswith('SAVEPOINT')
    assert any('strategy_tuned_params' in s for s in sqls)
    assert sqls[-1].startswith('RELEASE SAVEPOINT')


def test_mock_connection_without_status_keeps_caller_path(monkeypatch):
    monkeypatch.setattr(ub.psycopg2, 'connect',
                        lambda uri: (_ for _ in ()).throw(AssertionError('no connect')))
    conn = MagicMock()
    assert ub._resolve_run_strategy_params('S_x', None, conn) == ({}, 'defaults')
    conn.cursor.assert_called_once()


# ── F4: a failed tuned-row query aborts the run ─────────────────────────────
class _QErr(Exception):
    pgcode = '57014'


class _MissErr(Exception):
    pgcode = '42P01'


def test_resolve_query_error_on_short_connection_raises(monkeypatch):
    import pytest as _pt
    fake = MagicMock()
    fake.cursor.return_value.execute.side_effect = lambda sql, *a: (_ for _ in ()).throw(_QErr()) \
        if 'strategy_tuned_params' in sql else None
    monkeypatch.setenv('POSTGRES_URI', 'postgresql://zz')
    monkeypatch.setattr(ub.psycopg2, 'connect', lambda uri: fake)
    with _pt.raises(_QErr):
        ub._resolve_run_strategy_params('S_x', None, None)
    assert fake.close.called


def test_resolve_missing_table_on_short_connection_is_defaults(monkeypatch):
    fake = MagicMock()
    fake.cursor.return_value.execute.side_effect = lambda sql, *a: (_ for _ in ()).throw(_MissErr()) \
        if 'strategy_tuned_params' in sql else None
    monkeypatch.setenv('POSTGRES_URI', 'postgresql://zz')
    monkeypatch.setattr(ub.psycopg2, 'connect', lambda uri: fake)
    assert ub._resolve_run_strategy_params('S_x', None, None) == ({}, 'defaults')


def test_resolve_connect_failure_still_defaults(monkeypatch):
    monkeypatch.setenv('POSTGRES_URI', 'postgresql://zz')

    def boom(uri):
        raise OSError('refused')
    monkeypatch.setattr(ub.psycopg2, 'connect', boom)
    assert ub._resolve_run_strategy_params('S_x', None, None) == ({}, 'defaults')
