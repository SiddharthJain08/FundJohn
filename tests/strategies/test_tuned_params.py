"""Tuned-parameter store (mig 175) + the live loader seam — fully stubbed.

No real DB: every cursor here is a fake; registry tests use a stub class.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))

from strategies import tuned_params as tp  # noqa: E402
from strategies import registry  # noqa: E402
from strategies.base import BaseStrategy  # noqa: E402


class _FakeConn:
    def __init__(self, autocommit=False):
        self.autocommit = autocommit
        self.commits = 0

    def commit(self):
        self.commits += 1


class _FakeCursor:
    """Records SQL; answers SELECTs from `rows` (list of tuples)."""

    def __init__(self, rows=None, raise_on=None, conn=None):
        self.rows = rows or []
        self.raise_on = raise_on
        self.executed = []
        self.connection = conn if conn is not None else _FakeConn()

    def execute(self, sql, params=None):
        self.executed.append((sql.strip(), params))
        if self.raise_on and self.raise_on in sql:
            raise RuntimeError('boom')

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


def _sqls(cur):
    return [s for s, _ in cur.executed]


# ── (a) load ────────────────────────────────────────────────────────────────

def test_load_no_row_returns_empty():
    assert tp.load(_FakeCursor(rows=[]), 'S_x') == {}


def test_load_row_returns_params_inside_savepoint():
    cur = _FakeCursor(rows=[({'a': 1},)])
    assert tp.load(cur, 'S_x') == {'a': 1}
    sqls = _sqls(cur)
    assert sqls[0].startswith('SAVEPOINT')
    assert sqls[-1].startswith('RELEASE SAVEPOINT')


def test_load_db_error_returns_empty_and_rolls_back_to_savepoint():
    cur = _FakeCursor(raise_on='strategy_tuned_params')
    assert tp.load(cur, 'S_x') == {}
    assert any(s.startswith('ROLLBACK TO SAVEPOINT') for s in _sqls(cur))


def test_load_cursor_raising_on_everything_returns_empty():
    class _Dead:
        connection = _FakeConn()

        def execute(self, *a, **k):
            raise RuntimeError('dead')
    assert tp.load(_Dead(), 'S_x') == {}


@pytest.mark.parametrize('val', [[1, 2], 'str', 3, None])
def test_load_non_object_returns_empty(val):
    assert tp.load(_FakeCursor(rows=[(val,)]), 'S_x') == {}


def test_load_autocommit_connection_uses_no_savepoint():
    cur = _FakeCursor(rows=[({'a': 1},)], conn=_FakeConn(autocommit=True))
    assert tp.load(cur, 'S_x') == {'a': 1}
    assert not any('SAVEPOINT' in s for s in _sqls(cur))


def test_load_many_maps_ids_and_skips_empty():
    cur = _FakeCursor(rows=[('S_a', {'x': 1}), ('S_b', {}), ('S_c', [1])])
    assert tp.load_many(cur, ['S_a', 'S_b', 'S_c', 'S_d']) == {'S_a': {'x': 1}}
    assert len([s for s in _sqls(cur) if 'strategy_tuned_params' in s]) == 1


def test_load_many_empty_ids_no_query():
    cur = _FakeCursor()
    assert tp.load_many(cur, []) == {}
    assert cur.executed == []


def test_load_many_mapping_rows():
    cur = _FakeCursor(rows=[{'strategy_id': 'S_a', 'params': {'x': 2}}])
    assert tp.load_many(cur, ['S_a']) == {'S_a': {'x': 2}}


# ── (b) set_params ──────────────────────────────────────────────────────────

def test_set_params_upserts_and_audits_without_commit():
    conn = _FakeConn()
    cur = _FakeCursor(rows=[({'a': 1},)], conn=conn)
    out = tp.set_params(cur, 'S_x', {'a': 2}, actor='operator:t', reason='r',
                        base_run_id='11111111-1111-1111-1111-111111111111')
    assert out == {'before': {'a': 1}, 'after': {'a': 2}, 'n_trials': None}
    sqls = _sqls(cur)
    assert sum('INSERT INTO strategy_tuned_params' in s and 'ON CONFLICT' in s for s in sqls) == 1
    audits = [(s, p) for s, p in cur.executed if 'INSERT INTO strategy_tuned_param_changes' in s]
    assert len(audits) == 1
    assert conn.commits == 0
    assert not any(s.upper().startswith('DELETE') for s in sqls)


def test_set_params_none_empties_row_and_audits():
    cur = _FakeCursor(rows=[({'a': 1},)])
    out = tp.set_params(cur, 'S_x', None, actor='operator:t')
    assert out == {'before': {'a': 1}, 'after': {}, 'n_trials': None}
    upserts = [(s, p) for s, p in cur.executed if 'INSERT INTO strategy_tuned_params' in s]
    assert len(upserts) == 1
    assert upserts[0][1][1] == '{}'
    assert sum('strategy_tuned_param_changes' in s for s in _sqls(cur)) == 1
    assert not any(s.upper().startswith('DELETE') for s in _sqls(cur))


def test_set_params_rejects_non_dict():
    with pytest.raises(ValueError):
        tp.set_params(_FakeCursor(), 'S_x', [1], actor='a')


# ── (c) resolve_strategy_params ────────────────────────────────────────────

def test_resolve_no_row_is_defaults():
    assert tp.resolve_strategy_params(_FakeCursor(rows=[]), 'S_x', None) == ({}, 'defaults')


def test_resolve_row_is_tuned():
    cur = _FakeCursor(rows=[({'a': 3},)])
    assert tp.resolve_strategy_params(cur, 'S_x', None) == ({'a': 3}, 'tuned')


def test_resolve_explicit_empty_is_defaults_without_db_read():
    cur = _FakeCursor(rows=[({'a': 3},)])
    assert tp.resolve_strategy_params(cur, 'S_x', {}) == ({}, 'defaults')
    assert cur.executed == []


def test_resolve_explicit_dict_is_explicit_without_db_read():
    cur = _FakeCursor(rows=[({'a': 3},)])
    assert tp.resolve_strategy_params(cur, 'S_x', {'b': 1}) == ({'b': 1}, 'explicit')
    assert cur.executed == []


def test_resolve_no_cursor_is_defaults():
    assert tp.resolve_strategy_params(None, 'S_x', None) == ({}, 'defaults')


# ── (e) get_approved_strategies merges tuned over registry ────────────────

class _StubStrat(BaseStrategy):
    id = 'S_zzt_stub'

    def default_parameters(self):
        return {'a': 0, 'b': 2}

    def generate_signals(self, prices, regime, universe, aux_data=None):
        return []


@pytest.fixture
def _stub_loader(monkeypatch):
    monkeypatch.setattr(registry, 'load_strategy_class', lambda sid: _StubStrat)


def _rows():
    return [{'id': 'S_zzt_stub', 'status': 'approved', 'parameters': {'a': 1}}]


def test_registry_merges_tuned_over_registry(_stub_loader):
    cur = _FakeCursor(rows=[('S_zzt_stub', {'b': 5})])
    inst = registry.get_approved_strategies(_rows(), cur=cur)
    assert inst[0].parameters == {'a': 1, 'b': 5}
    assert len([s for s in _sqls(cur) if 'strategy_tuned_params' in s]) == 1


def test_registry_no_cursor_is_todays_behaviour(_stub_loader):
    inst = registry.get_approved_strategies(_rows())
    assert inst[0].parameters == {'a': 1, 'b': 2}


def test_registry_no_tuned_row_passes_registry_params_unchanged(monkeypatch):
    seen = []

    class _Spy(_StubStrat):
        def __init__(self, parameters=None):
            seen.append(parameters)
            super().__init__(parameters)
    monkeypatch.setattr(registry, 'load_strategy_class', lambda sid: _Spy)
    rows = _rows()
    registry.get_approved_strategies(rows, cur=_FakeCursor(rows=[]))
    assert seen == [{'a': 1}]
    assert rows[0]['parameters'] == {'a': 1}


def test_registry_tuned_lookup_raising_falls_back_with_one_log(_stub_loader, monkeypatch, caplog):
    def _boom(cur, ids):
        raise RuntimeError('tuned down')
    monkeypatch.setattr(tp, 'load_many', _boom)
    with caplog.at_level(logging.WARNING):
        inst = registry.get_approved_strategies(_rows(), cur=_FakeCursor())
    assert inst[0].parameters == {'a': 1, 'b': 2}
    msgs = [r for r in caplog.records if 'tuned' in r.getMessage()]
    assert len(msgs) == 1


def test_registry_tuned_cursor_error_falls_back(_stub_loader, caplog):
    cur = _FakeCursor(raise_on='strategy_tuned_params')
    with caplog.at_level(logging.WARNING):
        inst = registry.get_approved_strategies(_rows(), cur=cur)
    assert inst[0].parameters == {'a': 1, 'b': 2}
    assert len([r for r in caplog.records if 'tuned' in r.getMessage()]) == 1


def test_load_failure_logs_one_warning(caplog):
    with caplog.at_level(logging.WARNING):
        assert tp.load(_FakeCursor(raise_on='strategy_tuned_params'), 'S_x') == {}
    assert len([r for r in caplog.records if 'tuned' in r.getMessage()]) == 1


# ── mig 176: provenance + load_row ─────────────────────────────────────────

def _upsert(cur):
    return [p for s, p in cur.executed if 'INSERT INTO strategy_tuned_params' in s][0]


def test_set_params_n_trials_cumulative_and_provenance():
    cur = _FakeCursor(rows=[({'a': 1}, 16)])
    out = tp.set_params(cur, 'S_x', {'a': 2}, actor='mc_param_search', n_trials=12,
                        code_sha='abc', space_fingerprint='fp1')
    assert out['n_trials'] == 28
    p = _upsert(cur)
    assert p[5:] == (28, 'abc', 'fp1')
    assert 'FOR UPDATE' in _sqls(cur)[0] and 'n_trials' in _sqls(cur)[0]


def test_set_params_first_row_n_trials_is_this_search():
    cur = _FakeCursor(rows=[])
    assert tp.set_params(cur, 'S_x', {'a': 2}, actor='a', n_trials=16)['n_trials'] == 16


def test_set_params_revert_keeps_n_trials_and_provenance():
    cur = _FakeCursor(rows=[({'a': 1}, 16)])
    out = tp.set_params(cur, 'S_x', None, actor='operator:t', reason='revert')
    assert out['after'] == {} and out['n_trials'] == 16
    p = _upsert(cur)
    assert p[1] == '{}' and p[5:] == (16, None, None)
    sql = [s for s in _sqls(cur) if 'INSERT INTO strategy_tuned_params' in s][0]
    assert 'COALESCE(EXCLUDED.code_sha' in sql and 'COALESCE(EXCLUDED.space_fingerprint' in sql


def test_load_row_whole_row_and_none():
    row = ('S_x', '{"a": 2}', 'b1', 'r1', 'operator:t', '2026-12-01', 16, 'abc', 'fp1')
    got = tp.load_row(_FakeCursor(rows=[row]), 'S_x')
    assert got['params'] == {'a': 2} and got['n_trials'] == 16 and got['code_sha'] == 'abc'
    assert got['space_fingerprint'] == 'fp1' and got['set_by'] == 'operator:t'
    assert tp.load_row(_FakeCursor(rows=[]), 'S_x') is None


def test_load_row_raises_after_savepoint_restore():
    cur = _FakeCursor(raise_on='FROM strategy_tuned_params')
    with pytest.raises(RuntimeError):
        tp.load_row(cur, 'S_x')
    assert any('ROLLBACK TO SAVEPOINT' in s for s in _sqls(cur))


# ── F4: strict lookups ─────────────────────────────────────────────────────
class _PgErr(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.pgcode = code


class _ErrCursor(_FakeCursor):
    def __init__(self, exc):
        super().__init__()
        self.exc = exc

    def execute(self, sql, params=None):
        self.executed.append((sql.strip(), params))
        if 'strategy_tuned_params' in sql:
            raise self.exc


def test_load_strict_raises_on_query_error():
    with pytest.raises(_PgErr):
        tp.load_strict(_ErrCursor(_PgErr('57014')), 'S_x')


def test_load_strict_missing_table_is_empty():
    assert tp.load_strict(_ErrCursor(_PgErr('42P01')), 'S_x') == {}


def test_load_strict_row_and_no_row():
    assert tp.load_strict(_FakeCursor(rows=[({'a': 2},)]), 'S_x') == {'a': 2}
    assert tp.load_strict(_FakeCursor(rows=[]), 'S_x') == {}


def test_resolve_strict_raises_non_strict_defaults():
    with pytest.raises(_PgErr):
        tp.resolve_strategy_params(_ErrCursor(_PgErr('57014')), 'S_x', None, strict=True)
    assert tp.resolve_strategy_params(_ErrCursor(_PgErr('57014')), 'S_x', None) == ({}, 'defaults')


def test_load_many_failure_logs_error_with_token(caplog):
    with caplog.at_level(logging.WARNING):
        assert tp.load_many(_FakeCursor(raise_on='strategy_tuned_params'), ['S_x']) == {}
    recs = [r for r in caplog.records if 'TUNED_PARAMS_LOOKUP_FAILED' in r.getMessage()]
    assert len(recs) == 1 and recs[0].levelno == logging.ERROR


def test_registry_lookup_raising_logs_error_token(_stub_loader, monkeypatch, caplog):
    monkeypatch.setattr(tp, 'load_many', lambda cur, ids: (_ for _ in ()).throw(RuntimeError('x')))
    with caplog.at_level(logging.WARNING):
        registry.get_approved_strategies(_rows(), cur=_FakeCursor())
    recs = [r for r in caplog.records if 'TUNED_PARAMS_LOOKUP_FAILED' in r.getMessage()]
    assert len(recs) == 1 and recs[0].levelno == logging.ERROR


# ── F4: on-demand exit-hook instance reads the tuned row too ───────────────
def test_engine_on_demand_instance_uses_tuned(monkeypatch):
    from execution import engine
    monkeypatch.setattr(tp, 'load', lambda cur, sid: {'b': 9})
    inst = engine._instantiate_with_tuned(_StubStrat, 'S_x', _FakeCursor())
    assert inst.parameters['b'] == 9


def test_engine_on_demand_no_row_or_failure_is_plain_cls(monkeypatch):
    from execution import engine
    calls = []

    class _Spy(_StubStrat):
        def __init__(self, parameters=None):
            calls.append(parameters)
            super().__init__(parameters)
    monkeypatch.setattr(tp, 'load', lambda cur, sid: {})
    engine._instantiate_with_tuned(_Spy, 'S_x', _FakeCursor())
    monkeypatch.setattr(tp, 'load', lambda cur, sid: (_ for _ in ()).throw(RuntimeError('x')))
    engine._instantiate_with_tuned(_Spy, 'S_x', _FakeCursor())
    engine._instantiate_with_tuned(_Spy, 'S_x', None)
    assert calls == [None, None, None]
