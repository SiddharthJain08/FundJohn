"""Tests for eligibility_manager after DB switch. The old test file
(test_eligibility_manager.py) tested the manifest-write path; it is
being replaced by these DB-write tests."""
from __future__ import annotations
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'src'))

from strategies import eligibility_manager as em  # noqa: E402


class FakeCursor:
    def __init__(self, rows=()):
        self._rows = list(rows)
        self.executed: list = []
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def execute(self, sql, params=()): self.executed.append((sql, params))
    def fetchone(self):
        return self._rows.pop(0) if self._rows else None


class FakeConn:
    def __init__(self, rows=()): self.cur = FakeCursor(rows)
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def cursor(self): return self.cur
    def commit(self): self.committed = True


def test_set_params_writes_audit_then_params(monkeypatch):
    """Single transaction: SELECT FOR UPDATE → INSERT audit → upsert."""
    conn = FakeConn(rows=[('s1', 'LOW_VOL', True, None, None, None, None)])
    monkeypatch.setattr(em, '_connect', lambda: conn)
    invalidations: list = []
    monkeypatch.setattr(em, '_invalidate_cache',
                        lambda sid, r: invalidations.append((sid, r)))
    em.set_params(strategy_id='s1', regime_state='LOW_VOL',
                  eligible=False, actor='operator:t', reason='', source='cli')
    sql_starts = [e[0].strip().split()[0].upper() for e in conn.cur.executed]
    assert sql_starts == ['SELECT', 'INSERT', 'INSERT']
    assert 'strategy_regime_param_changes' in conn.cur.executed[1][0]
    assert 'strategy_regime_params' in conn.cur.executed[2][0]
    assert 'ON CONFLICT' in conn.cur.executed[2][0]
    assert invalidations == [('s1', 'LOW_VOL')]


def test_set_params_rejects_unknown_regime():
    with pytest.raises(ValueError, match='invalid regime'):
        em.set_params(strategy_id='s1', regime_state='BOGUS',
                      eligible=True, actor='t', reason='', source='cli')


def test_set_params_requires_at_least_one_field(monkeypatch):
    """At least one of eligible/size_scalar/stop_pct/target_pct/max_hold_days
    must be specified, otherwise the call is a no-op (rejected)."""
    monkeypatch.setattr(em, '_connect', lambda: FakeConn())
    with pytest.raises(ValueError, match='at least one'):
        em.set_params(strategy_id='s1', regime_state='LOW_VOL',
                      actor='t', reason='', source='cli')


def test_set_params_merges_partial_update(monkeypatch):
    """NULL caller arg means 'keep existing'; non-None overrides."""
    existing = ('s1', 'LOW_VOL', True, 0.5, None, None, None)
    conn = FakeConn(rows=[existing])
    monkeypatch.setattr(em, '_connect', lambda: conn)
    monkeypatch.setattr(em, '_invalidate_cache', lambda sid, r: None)
    em.set_params(strategy_id='s1', regime_state='LOW_VOL',
                  size_scalar=0.7,   # caller wants to change just this
                  actor='t', reason='', source='cli')
    upsert_call = conn.cur.executed[2]
    # 8 params: strategy_id, regime, eligible, size, stop, target, max_hold, set_by
    assert upsert_call[1][2] is True       # eligible preserved
    assert float(upsert_call[1][3]) == 0.7  # size_scalar updated
    assert upsert_call[1][4] is None       # stop_pct preserved (was None)


# ── Task 3 (mc-stage2): stop_scale / target_scale ─────────────────────────

import json as _json  # noqa: E402


def _upsert(conn):
    sql, params = conn.cur.executed[2]
    assert 'INSERT INTO strategy_regime_params' in sql
    cols = sql.split('(', 1)[1].split(')', 1)[0]
    names = [c.strip() for c in cols.split(',')]
    return sql, dict(zip(names, params))


def test_set_params_writes_stop_scale_and_audit(monkeypatch):
    existing = ('s1', 'LOW_VOL', True, 0.5, 0.04, None, 10, None, 0.8)
    conn = FakeConn(rows=[existing])
    monkeypatch.setattr(em, '_connect', lambda: conn)
    monkeypatch.setattr(em, '_invalidate_cache', lambda sid, r: None)
    res = em.set_params(strategy_id='s1', regime_state='LOW_VOL',
                        stop_scale=1.5, actor='mc:exit_search', reason='t',
                        source='mc')
    assert 'stop_scale' in conn.cur.executed[0][0]   # FOR UPDATE reads them
    sql, up = _upsert(conn)
    assert up['stop_scale'] == 1.5
    assert up['target_scale'] == 0.8                  # kept
    assert up['stop_pct'] == 0.04 and up['size_scalar'] == 0.5
    assert up['set_by'] == 'mc:exit_search'
    assert 'stop_scale    = EXCLUDED.stop_scale' in sql or \
        'stop_scale = EXCLUDED.stop_scale' in ' '.join(sql.split())
    assert 'target_scale = EXCLUDED.target_scale' in ' '.join(sql.split())
    audit_params = conn.cur.executed[1][1]
    before, after = _json.loads(audit_params[3]), _json.loads(audit_params[4])
    assert before['stop_scale'] is None and after['stop_scale'] == 1.5
    assert before['target_scale'] == 0.8 and after['target_scale'] == 0.8
    assert res['after']['stop_scale'] == 1.5


def test_set_params_null_sentinel_resets_scales(monkeypatch):
    existing = ('s1', 'LOW_VOL', True, None, None, None, None, 1.5, 0.75)
    conn = FakeConn(rows=[existing])
    monkeypatch.setattr(em, '_connect', lambda: conn)
    monkeypatch.setattr(em, '_invalidate_cache', lambda sid, r: None)
    em.set_params(strategy_id='s1', regime_state='LOW_VOL',
                  stop_scale=em.NULL_SENTINEL, target_scale=em.NULL_SENTINEL,
                  actor='t', reason='', source='cli')
    _sql, up = _upsert(conn)
    assert up['stop_scale'] is None and up['target_scale'] is None
    after = _json.loads(conn.cur.executed[1][1][4])
    assert after['stop_scale'] is None and after['target_scale'] is None


def test_set_params_scale_alone_counts_as_field(monkeypatch):
    conn = FakeConn(rows=[])
    monkeypatch.setattr(em, '_connect', lambda: conn)
    monkeypatch.setattr(em, '_invalidate_cache', lambda sid, r: None)
    em.set_params(strategy_id='s1', regime_state='HIGH_VOL', target_scale=2.0,
                  actor='t', reason='', source='cli')
    _sql, up = _upsert(conn)
    assert up['target_scale'] == 2.0 and up['stop_scale'] is None
    assert up['eligible'] is True
    assert _json.loads(conn.cur.executed[1][1][3] or 'null') is None


def test_set_params_tolerates_pre174_row_shape(monkeypatch):
    existing = ('s1', 'LOW_VOL', True, 0.5, 0.04, None, 10)   # 7 columns
    conn = FakeConn(rows=[existing])
    monkeypatch.setattr(em, '_connect', lambda: conn)
    monkeypatch.setattr(em, '_invalidate_cache', lambda sid, r: None)
    em.set_params(strategy_id='s1', regime_state='LOW_VOL', size_scalar=0.6,
                  actor='t', reason='', source='cli')
    _sql, up = _upsert(conn)
    assert up['stop_scale'] is None and up['target_scale'] is None
    assert up['size_scalar'] == 0.6 and up['max_hold_days'] == 10


def test_list_rows_includes_scale_columns(monkeypatch):
    class Cur(FakeCursor):
        def fetchall(self):
            return [('s1', 'LOW_VOL', True, None, None, None, None, 1.5, None)]
    conn = FakeConn()
    conn.cur = Cur()
    monkeypatch.setattr(em, '_connect', lambda: conn)
    rows = em.list_rows()
    assert rows == [{'strategy_id': 's1', 'regime_state': 'LOW_VOL', 'eligible': True,
                     'size_scalar': None, 'stop_pct': None, 'target_pct': None,
                     'max_hold_days': None, 'stop_scale': 1.5, 'target_scale': None}]
    sql = conn.cur.executed[0][0]
    assert 'stop_scale' in sql and 'target_scale' in sql
