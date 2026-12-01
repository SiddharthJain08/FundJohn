"""Entry-hygiene gate (fix 5, 2026-07-27): stop-out cooldown + risk-exit
cooldown + pre-market veto + liquidity floor + ADV participation cap, applied
to targets with only-shed semantics — exits are never blocked. All inputs
injectable; no DB/artifact access in tests."""
import importlib

import pytest

rbs = importlib.import_module("execution.regime_blended_sizer")


@pytest.fixture(autouse=True)
def _hygiene_enabled(monkeypatch):
    # conftest defaults the gate OFF for e2e harnesses; this file tests it.
    monkeypatch.setenv("OPENCLAW_ENTRY_HYGIENE", "1")


PARAMS = {
    'stopout_cooldown_days': 7.0,
    'risk_exit_cooldown_days': 7.0,
    'entry_min_price_usd': 2.0,
    'entry_min_adv_usd': 400_000.0,
    'entry_participation_frac': 0.01,
}


def _gate(target, broker, *, stopouts=None, liq=None, risk_exits=None,
          premarket_vetoes=None):
    # Every lookup is injected: an omitted one falls through to the REAL
    # Postgres on this box (modules under src/execution load .env at import),
    # which would make these unit tests depend on live risk state.
    return rbs._apply_entry_hygiene_gate(
        dict(target), broker,
        stopouts=stopouts or {}, liq=liq or ({}, {}), params=dict(PARAMS),
        risk_exits=risk_exits or {}, premarket_vetoes=premarket_vetoes or set())


# ── stop-out cooldown ────────────────────────────────────────────────────────

def test_cooldown_blocks_same_direction_reentry():
    out = _gate({"CENN": -3000.0}, {}, stopouts={"CENN": -1})
    assert "CENN" not in out


def test_cooldown_allows_opposite_direction():
    out = _gate({"CENN": 3000.0}, {}, stopouts={"CENN": -1})
    assert out["CENN"] == 3000.0


def test_cooldown_caps_add_at_held_size():
    out = _gate({"NVNO": -9000.0}, {"NVNO": -4000.0}, stopouts={"NVNO": -1})
    assert out["NVNO"] == -4000.0


def test_cooldown_never_blocks_reduction():
    out = _gate({"NVNO": -1000.0}, {"NVNO": -4000.0}, stopouts={"NVNO": -1})
    assert out["NVNO"] == -1000.0


# ── liquidity floor ──────────────────────────────────────────────────────────

def test_subdollar_entry_blocked():
    liq = ({"ELME": 900_000}, {"ELME": 1.48})
    out = _gate({"ELME": 2000.0}, {}, liq=liq)
    assert "ELME" not in out


def test_thin_adv_entry_blocked():
    liq = ({"ACCL": 55_000}, {"ACCL": 5.00})
    out = _gate({"ACCL": 2000.0}, {}, liq=liq)
    assert "ACCL" not in out


def test_liquid_name_passes():
    liq = ({"AAPL": 9e9}, {"AAPL": 210.0})
    out = _gate({"AAPL": 5000.0}, {}, liq=liq)
    assert out["AAPL"] == 5000.0


def test_unknown_ticker_not_liquidity_gated():
    # absent from the artifact → resolver/asset-gate remain the authority
    out = _gate({"ZZZQ": 2000.0}, {}, liq=({"AAPL": 9e9}, {"AAPL": 210.0}))
    assert out["ZZZQ"] == 2000.0


def test_illiquid_held_position_flip_becomes_close_only():
    liq = ({"ELME": 90_000}, {"ELME": 1.48})
    out = _gate({"ELME": -2000.0}, {"ELME": 1500.0}, liq=liq)
    assert out["ELME"] == 0.0


# ── participation cap ────────────────────────────────────────────────────────

def test_participation_cap_shrinks_oversized_entry():
    liq = ({"SKYA": 500_000}, {"SKYA": 6.0})     # cap = 1% × 500k = $5k
    out = _gate({"SKYA": 9000.0}, {}, liq=liq)
    assert out["SKYA"] == 5000.0


def test_participation_cap_preserves_sign_short():
    liq = ({"SKYA": 500_000}, {"SKYA": 6.0})
    out = _gate({"SKYA": -9000.0}, {}, liq=liq)
    assert out["SKYA"] == -5000.0


def test_participation_cap_never_forces_shrink_of_held():
    # held above cap → limit = |held|, target passes at held size (no churn)
    liq = ({"SKYA": 500_000}, {"SKYA": 6.0})
    out = _gate({"SKYA": 8000.0}, {"SKYA": 8000.0}, liq=liq)
    assert out["SKYA"] == 8000.0


def test_within_cap_untouched():
    liq = ({"WW": 2_000_000}, {"WW": 30.0})      # cap $20k
    out = _gate({"WW": 4000.0}, {}, liq=liq)
    assert out["WW"] == 4000.0


# ── scope + kill switch ──────────────────────────────────────────────────────

def test_occ_and_crypto_symbols_out_of_scope():
    out = _gate({"AAPL260821C00200000": 2000.0, "BTC/USD": 2000.0}, {},
                stopouts={"AAPL260821C00200000": 1, "BTC/USD": 1})
    assert len(out) == 2


def test_kill_switch(monkeypatch):
    monkeypatch.setenv("OPENCLAW_ENTRY_HYGIENE", "0")
    # Injected like every other call here. The early return happens before any
    # lookup today, so omitting these would still pass — but that would make
    # this file's DB-free claim depend on statement order inside the function
    # rather than on injection.
    out = rbs._apply_entry_hygiene_gate(
        {"CENN": -3000.0}, {}, stopouts={"CENN": -1},
        liq=({}, {}), params=dict(PARAMS),
        risk_exits={}, premarket_vetoes=set())
    assert out["CENN"] == -3000.0


# ── risk-exit cooldown: circuit-breaker fires + forced liquidations ──────────
# Operator item from 2026-07-29: the breaker closed 8 of 10 SNDK for risk at
# 13:40Z and the SAME afternoon's 15:00 chain re-bought 5 (avg entry
# 1292 -> 1083). The stop-out cooldown could not have caught it — a PARTIAL
# flatten leaves signal_pnl 'open', so no close_reason is ever written.

def test_risk_exit_blocks_same_direction_reentry_from_flat():
    out = _gate({"SNDK": 7000.0}, {}, risk_exits={"SNDK": 1})
    assert "SNDK" not in out


def test_risk_exit_caps_an_add_at_the_held_size():
    """The SNDK case exactly: 2 sh left after a partial flatten, chain wants 7.
    Only-shed — we never force an exit, we just refuse to grow the risk."""
    out = _gate({"SNDK": 7000.0}, {"SNDK": 2000.0}, risk_exits={"SNDK": 1})
    assert out["SNDK"] == 2000.0


def test_risk_exit_allows_opposite_direction():
    """A breaker fire says 'this LONG lost'; a short is a different trade —
    same reasoning as the stop-out cooldown."""
    out = _gate({"SNDK": -7000.0}, {}, risk_exits={"SNDK": 1})
    assert out["SNDK"] == -7000.0


def test_risk_exit_never_blocks_an_exit():
    out = _gate({"SNDK": 0.0}, {"SNDK": 5000.0}, risk_exits={"SNDK": 1})
    assert out["SNDK"] == 0.0


def test_risk_exit_forces_close_only_on_a_flip():
    out = _gate({"SNDK": 5000.0}, {"SNDK": -3000.0}, risk_exits={"SNDK": 1})
    assert out["SNDK"] == 0.0


def test_risk_exit_is_independent_of_the_stopout_window():
    """Distinct knob: an operator lengthening one must not move the other."""
    assert 'risk_exit_cooldown_days' in rbs._ENTRY_HYGIENE_DEFAULTS
    assert 'stopout_cooldown_days' in rbs._ENTRY_HYGIENE_DEFAULTS


def test_untouched_tickers_pass_through():
    out = _gate({"MSFT": 5000.0}, {}, risk_exits={"SNDK": 1})
    assert out == {"MSFT": 5000.0}


def test_gate_sits_inside_the_shared_emission_tail():
    """Wiring, not logic. Both emission paths (normal sizing and the
    zero-conviction flatten) go through _emit_orders_from_targets, so the gate
    living inside IT rather than at each caller is what makes the cooldowns
    unskippable — including on the intraday-redeploy `trade` step, which runs
    the same sizer. A second emission route that bypassed it would look fixed
    while re-opening the exact position the breaker just closed."""
    import inspect
    tail = inspect.getsource(rbs._emit_orders_from_targets)
    assert '_apply_entry_hygiene_gate(' in tail
    module = inspect.getsource(rbs)
    # Exactly one call site: the definition plus this single invocation.
    assert module.count('_apply_entry_hygiene_gate(') == 2


# ── 2026-12-01: risk-exit cooldown WAIVER windows (pipeline_config.risk_exit_cooldown_waivers) ──
from datetime import datetime, timezone, timedelta
import json as _json
from execution import regime_blended_sizer as _rbs


class _WCur:
    def __init__(self, waiver_value, fires, liqs):
        self._wv, self._fires, self._liqs = waiver_value, fires, liqs
        self._q = None
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def execute(self, sql, params=()):
        self._q = sql
    def fetchone(self):
        return (self._wv,) if self._wv is not None else None
    def fetchall(self):
        return self._fires if 'circuit_breaker_fires' in self._q else self._liqs


class _WConn:
    def __init__(self, cur): self._cur = cur
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def cursor(self): return self._cur


def _stub_db(monkeypatch, waiver_value, fires, liqs):
    import psycopg2
    monkeypatch.setenv('POSTGRES_URI', 'postgresql://stub')
    monkeypatch.setattr(psycopg2, 'connect', lambda *a, **k: _WConn(_WCur(waiver_value, fires, liqs)))


def test_waiver_parsing_and_membership():
    cur = _WCur(_json.dumps([{"from": "2026-11-27T14:30:00Z", "to": "2026-11-27T14:45:00Z", "reason": "x"},
                             {"from": "bad", "to": "2026-11-27T14:45:00Z"},            # skipped
                             {"from": "2026-11-28T00:00:00Z", "to": "2026-11-27T00:00:00Z"}]),  # to < from: skipped
                [], [])
    w = _rbs._load_risk_exit_waivers(cur)
    assert len(w) == 1
    inside = datetime(2026, 11, 27, 14, 31, tzinfo=timezone.utc)
    naive_inside = datetime(2026, 11, 27, 14, 40)                      # naive = UTC
    outside = datetime(2026, 11, 27, 15, 0, tzinfo=timezone.utc)
    assert _rbs._in_waiver(inside, w) and _rbs._in_waiver(naive_inside, w)
    assert not _rbs._in_waiver(outside, w) and not _rbs._in_waiver(None, w)
    assert _rbs._load_risk_exit_waivers(_WCur(None, [], [])) == []
    assert _rbs._load_risk_exit_waivers(_WCur('{not json', [], [])) == []


def test_waived_fires_do_not_start_a_cooldown_but_others_do(monkeypatch):
    waiver = _json.dumps([{"from": "2026-11-27T14:30:00Z", "to": "2026-11-27T14:45:00Z", "reason": "timing incident"}])
    fires = [('AKTS', 21.0, datetime(2026, 11, 27, 14, 31, tzinfo=timezone.utc)),   # inside → waived
             ('SNDK', 8.0, datetime(2026, 11, 29, 13, 40, tzinfo=timezone.utc)),    # outside → cooldown
             ('XYZ', -5.0, datetime(2026, 11, 27, 14, 44, 59, tzinfo=timezone.utc))]  # inside → waived
    liqs = [('ABC', 'long', datetime(2026, 11, 27, 14, 35, tzinfo=timezone.utc)),    # inside → waived
            ('DEF', 'short', datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc))]    # outside → cooldown
    _stub_db(monkeypatch, waiver, fires, liqs)
    out = _rbs._load_recent_risk_exits(7)
    assert out == {'SNDK': 1, 'DEF': -1}


def test_no_waiver_row_keeps_every_fire(monkeypatch):
    fires = [('AKTS', 21.0, datetime(2026, 11, 27, 14, 31, tzinfo=timezone.utc))]
    _stub_db(monkeypatch, None, fires, [])
    assert _rbs._load_recent_risk_exits(7) == {'AKTS': 1}
