"""Operator hold in activation (2026-12-09): pipeline_config.
activation_operator_hold forces every regime cell of a listed strategy
ineligible (audit rule 'operator_hold') until a primary run NEWER than
until_run_after exists. DB fully faked — no live DB, no network."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'src'))

from backtest import activation_assigner as aa  # noqa: E402
from tests.backtest.test_activation_assigner import FakeConn, _prior_row, _regime_row  # noqa: E402

ROWS = [_regime_row(r, 2.0, 300) for r in aa.CANONICAL_REGIMES]     # all clear the bench
UNTIL = '2026-12-09T19:00:00Z'
UNTIL_DT = datetime(2026, 12, 9, 19, 0, tzinfo=timezone.utc)


def _cfg(payload):
    return FakeConn([(payload,)])


# ── load_operator_holds ─────────────────────────────────────────────────────
def test_load_parses_list_text_or_jsonb():
    entry = {'strategy_id': 'ZZT1', 'reason': 'look-ahead', 'until_run_after': UNTIL}
    for payload in (json.dumps([entry]), [entry]):
        holds = aa.load_operator_holds(_cfg(payload))
        assert holds == {'ZZT1': {'reason': 'look-ahead', 'until_run_after': UNTIL_DT,
                                  'require_config': None}}


def test_load_absent_until_is_an_open_ended_hold():
    holds = aa.load_operator_holds(_cfg(json.dumps([{'strategy_id': 'ZZT1', 'reason': 'x'}])))
    assert holds['ZZT1']['until_run_after'] is None


def test_load_fails_open_on_missing_or_malformed_key():
    assert aa.load_operator_holds(FakeConn([None])) == {}                 # no row
    assert aa.load_operator_holds(_cfg('{not json')) == {}
    assert aa.load_operator_holds(_cfg(json.dumps({'strategy_id': 'ZZT1'}))) == {}   # not a list

    class Boom(FakeConn):
        def cursor(self, cursor_factory=None):
            raise RuntimeError('db down')
    conn = Boom()
    assert aa.load_operator_holds(conn) == {}
    assert conn.rolled_back


def test_load_entry_level_rules():
    holds = aa.load_operator_holds(_cfg(json.dumps([
        {'reason': 'no sid'}, 'garbage',
        {'strategy_id': 'ZZT2', 'reason': 'typo', 'until_run_after': 'next tuesday'},
        {'strategy_id': 'ZZT3', 'until_run_after': '2026-12-09T19:00:00'}])))   # naive = UTC
    assert set(holds) == {'ZZT2', 'ZZT3'}
    assert holds['ZZT2']['until_run_after'] is None          # bad timestamp: held, no expiry
    assert holds['ZZT3']['until_run_after'] == UNTIL_DT


# ── operator_hold_reason ────────────────────────────────────────────────────
HOLDS = {'ZZT1': {'reason': 'look-ahead', 'until_run_after': UNTIL_DT}}
REQ = {'ZZT1': {'reason': 'look-ahead', 'until_run_after': UNTIL_DT,
                'require_config': {'event_sameday_visible': False}}}
NEWER = datetime(2026, 12, 10, tzinfo=timezone.utc)


def test_held_while_the_primary_run_is_not_newer():
    at = FakeConn([(UNTIL_DT,)])                              # created exactly AT the stamp
    assert aa.operator_hold_reason(at, 'ZZT1', HOLDS) == 'look-ahead'
    older = FakeConn([(datetime(2026, 12, 1, tzinfo=timezone.utc),)])
    assert aa.operator_hold_reason(older, 'ZZT1', HOLDS) == 'look-ahead'


def test_released_by_a_newer_primary_run():
    newer = FakeConn([(datetime(2026, 12, 9, 19, 0, 1, tzinfo=timezone.utc),)])
    assert aa.operator_hold_reason(newer, 'ZZT1', HOLDS) is None


def test_require_config_gates_the_release():
    def reason(cfg):
        return aa.operator_hold_reason(FakeConn([(NEWER, cfg)]), 'ZZT1', REQ)
    assert reason({'financials_pit': True}) == 'look-ahead'             # key absent: pre-fix code
    assert reason(None) == 'look-ahead'
    assert reason({'event_sameday_visible': True}) == 'look-ahead'      # kill switch run
    assert reason({'event_sameday_visible': 0}) == 'look-ahead'         # 0 is not false
    assert reason({'event_sameday_visible': False}) is None             # conforming: released
    assert reason(json.dumps({'event_sameday_visible': False})) is None  # text column
    # an older conforming run does not release; no require_config = as before
    old = FakeConn([(UNTIL_DT, {'event_sameday_visible': False})])
    assert aa.operator_hold_reason(old, 'ZZT1', REQ) == 'look-ahead'
    assert aa.operator_hold_reason(FakeConn([(NEWER, {})]), 'ZZT1', HOLDS) is None


def test_load_require_config():
    holds = aa.load_operator_holds(_cfg(json.dumps([
        {'strategy_id': 'ZZT1', 'until_run_after': UNTIL,
         'require_config': {'event_sameday_visible': False}},
        {'strategy_id': 'ZZT2', 'until_run_after': UNTIL, 'require_config': 'nope'}])))
    assert holds['ZZT1']['require_config'] == {'event_sameday_visible': False}
    assert holds['ZZT2'] == {'reason': '', 'until_run_after': None, 'require_config': None}


def test_held_strategy_without_a_primary_run_is_still_forced_off():
    prior = [_prior_row('LOW_VOL', True), _prior_row('CRISIS', False)]
    conn = FakeConn(responses=[None, prior])               # no primary run, then _load_prior
    r = aa.apply_one(conn, 'ZZT1', dry_run=False, operator_hold='look-ahead')
    assert r['status'] == 'ok' and not any(r['new'].values())
    assert r['actions'] == {'LOW_VOL': 'deactivated', 'TRANSITIONING': 'unchanged',
                            'HIGH_VOL': 'unchanged', 'CRISIS': 'unchanged'}
    audits = [str(p) for sql, p in conn.executed if 'strategy_regime_param_changes' in sql]
    assert len(audits) == 1 and 'rule=operator_hold' in audits[0] and 'no primary run' in audits[0]
    assert conn.committed
    dry = FakeConn(responses=[None, prior])
    d = aa.apply_one(dry, 'ZZT1', dry_run=True, operator_hold='look-ahead')
    assert d['actions']['LOW_VOL'] == 'deactivated'
    assert not any('INSERT' in sql for sql, _ in dry.executed)
    # no hold / sleeve: the old skip, nothing read beyond the run lookup
    assert aa.apply_one(FakeConn([None]), 'ZZT1', dry_run=False)['status'] == 'skipped_no_run'
    assert aa.apply_one(FakeConn([None]), 'S_beta_spy', dry_run=False, always_on=True,
                        operator_hold='x')['status'] == 'skipped_no_run'


def test_unlisted_strategy_issues_no_query():
    conn = FakeConn([])
    assert aa.operator_hold_reason(conn, 'ZZT9', HOLDS) is None
    assert aa.operator_hold_reason(conn, 'ZZT9', {}) is None
    assert conn.executed == []


def test_open_ended_hold_and_lookup_error_keep_the_hold():
    open_holds = {'ZZT1': {'reason': 'x', 'until_run_after': None}}
    conn = FakeConn([])
    assert aa.operator_hold_reason(conn, 'ZZT1', open_holds) == 'x'
    assert conn.executed == []

    class Boom(FakeConn):
        def cursor(self, cursor_factory=None):
            raise RuntimeError('db down')
    assert aa.operator_hold_reason(Boom(), 'ZZT1', HOLDS) == 'look-ahead'


# ── apply_one ───────────────────────────────────────────────────────────────
def _conn(prior=True):
    return FakeConn(responses=[{'run_id': 'r1'}, [], ROWS,
                               [_prior_row(r, prior) for r in aa.CANONICAL_REGIMES]])


def test_hold_forces_every_cell_off_and_audits_the_rule():
    conn = _conn(prior=True)
    result = aa.apply_one(conn, 'ZZT1', dry_run=False, operator_hold='look-ahead')
    assert result['new'] == {r: False for r in aa.CANONICAL_REGIMES}
    assert set(result['actions'].values()) == {'deactivated'}
    assert all(result['diag'][r]['rule'] == 'operator_hold' for r in aa.CANONICAL_REGIMES)
    reasons = [str(p) for sql, p in conn.executed if 'strategy_regime_param_changes' in sql]
    assert len(reasons) == 4
    assert all("rule=operator_hold hold_reason='look-ahead'" in r for r in reasons)


def test_hold_never_switches_cells_back_on_and_shows_in_dry_run():
    conn = _conn(prior=False)
    result = aa.apply_one(conn, 'ZZT1', dry_run=True, operator_hold='look-ahead')
    assert not any(result['new'].values())
    assert set(result['actions'].values()) == {'unchanged'}
    assert result['diag']['LOW_VOL']['rule'] == 'operator_hold'
    assert not any('INSERT' in sql for sql, _ in conn.executed)       # dry-run writes nothing


def test_hold_wins_over_mc_and_no_hold_is_byte_identical():
    r = aa.apply_one(_conn(), 'ZZT1', dry_run=True, operator_hold='x', mc_failed={'HIGH_VOL'})
    assert r['diag']['HIGH_VOL']['rule'] == 'operator_hold'
    assert aa.apply_one(_conn(), 'ZZT1', dry_run=True) == \
        aa.apply_one(_conn(), 'ZZT1', dry_run=True, operator_hold=None)
    assert all(aa.apply_one(_conn(), 'ZZT1', dry_run=True)['new'].values())   # normal judging


def test_benchmark_sleeve_is_exempt():
    r = aa.apply_one(_conn(), 'S_beta_spy', dry_run=True, always_on=True, operator_hold='x')
    assert all(r['new'].values())


# ── main() wiring ───────────────────────────────────────────────────────────
def _run_main(argv, holds, bench_ids=frozenset(), hold_reason='look-ahead'):
    ok = {'status': 'ok', 'strategy_id': 'ZZT1', 'prior': {r: False for r in aa.CANONICAL_REGIMES},
          'new': {r: False for r in aa.CANONICAL_REGIMES}, 'diag': {},
          'actions': {r: 'unchanged' for r in aa.CANONICAL_REGIMES}}
    vec = {r: 1.0 for r in aa.CANONICAL_REGIMES}
    meta = {'sleeve_id': 'S_beta_spy', 'sleeve_source': 'registry', 'run_id': 'r1',
            'regime_source': {r: 'sleeve' for r in aa.CANONICAL_REGIMES}}
    out = io.StringIO()
    with mock.patch.object(aa, 'psycopg2') as pg, \
         mock.patch('execution.benchmark_sleeve.load_benchmark_sleeve_ids', return_value=set(bench_ids)), \
         mock.patch.object(aa, 'load_bench_sharpe', return_value=(vec, meta)), \
         mock.patch.object(aa, '_load_instrument_classes', return_value={}), \
         mock.patch.object(aa, '_mc_failed_cells', return_value=set()), \
         mock.patch.object(aa, 'load_operator_holds', return_value=holds), \
         mock.patch.object(aa, 'operator_hold_reason', return_value=hold_reason) as ohr, \
         mock.patch.object(aa, 'apply_one', return_value=ok) as apply_one, \
         mock.patch.object(aa, 'stamp_last_applied'), mock.patch.object(aa, 'stamp_bench_sharpe_config'), \
         mock.patch.object(aa, '_notify_botjohn_log'), \
         mock.patch.object(sys, 'argv', ['activation_assigner.py'] + argv), \
         mock.patch.dict(os.environ, {'POSTGRES_URI': 'postgres://fake/fake'}), \
         contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        pg.connect.return_value = FakeConn([])
        aa.main()
    return apply_one, ohr, out.getvalue()


def test_main_threads_the_hold_into_apply_one_and_prints_it_on_dry_run():
    apply_one, _, text = _run_main(['--strategy-id', 'ZZT1', '--dry-run'], HOLDS)
    assert apply_one.call_args.kwargs['operator_hold'] == 'look-ahead'
    assert apply_one.call_args.kwargs['dry_run'] is True
    assert 'HOLD  ZZT1: operator_hold (look-ahead)' in text
    assert 'operator_hold: 1 listed: ZZT1(until_run_after=2026-12-09T19:00:00+00:00)' in text


def test_main_exempts_benchmark_sleeves_from_the_hold():
    apply_one, ohr, text = _run_main(['--strategy-id', 'ZZT1', '--dry-run'], HOLDS, bench_ids={'ZZT1'})
    assert apply_one.call_args.kwargs['operator_hold'] is None
    ohr.assert_not_called()
    assert 'HOLD  ZZT1' not in text


def test_main_all_visits_a_held_strategy_that_has_no_primary_run():
    apply_one, _, text = _run_main(['--all', '--dry-run'], {'ZZNORUN': HOLDS['ZZT1']})
    visited = [c.args[1] for c in apply_one.call_args_list]
    assert 'ZZNORUN' in visited
    assert 'held without a primary run, visited too: ZZNORUN' in text


def test_main_without_holds_passes_none():
    apply_one, _, text = _run_main(['--strategy-id', 'ZZT1', '--dry-run'], {}, hold_reason=None)
    assert apply_one.call_args.kwargs['operator_hold'] is None
    assert 'operator_hold' not in text
