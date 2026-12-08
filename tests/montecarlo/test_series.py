import numpy as np
import pandas as pd
import pytest

from backtest.unified_backtest import aggregate_metrics
from montecarlo import series


def _trades(n, regime, seed, start="2024-01-02"):
    rng = np.random.default_rng(seed)
    out = []
    base = pd.Timestamp(start)
    for i in range(n):
        entry = base + pd.offsets.BDay(i * 2)
        days = pd.bdate_range(entry + pd.offsets.BDay(1), periods=4)
        marks = [(d, float(rng.normal(0.002, 0.01))) for d in days]
        pnl = float(np.prod([1 + r for _, r in marks]) - 1)
        out.append({
            "ticker": f"ZZT{i % 3 + 1}", "direction": "long",
            "entry_date": entry.date(), "exit_date": days[-1].date(),
            "pnl_pct": pnl, "holding_days": 4, "entry_regime": regime,
            "daily_marks": marks,
        })
    return out


def _two_regime():
    return _trades(12, "LOW_VOL", 1) + _trades(12, "HIGH_VOL", 2, "2024-06-03")


def _stored(trades):
    st = {"ALL": aggregate_metrics(trades)["sharpe"]}
    for r in ("LOW_VOL", "HIGH_VOL"):
        st[r] = aggregate_metrics([t for t in trades if t["entry_regime"] == r])["sharpe"]
    return st


def test_two_regimes_populated_and_all_matches_engine():
    tr = _two_regime()
    rows = series.build_rows(tr, _stored(tr), min_trades=5, parity_tol=0.10)
    assert set(rows) == {"LOW_VOL", "TRANSITIONING", "HIGH_VOL", "CRISIS", "ALL"}
    assert len(rows["LOW_VOL"].trades) == 12 and len(rows["HIGH_VOL"].trades) == 12
    assert rows["ALL"].sharpe == aggregate_metrics(tr)["sharpe"]
    assert len(rows["LOW_VOL"].returns) == len(rows["LOW_VOL"].dates) > 0
    assert rows["LOW_VOL"].parity_ok and rows["ALL"].parity_ok
    assert rows["LOW_VOL"].status is None
    assert rows["CRISIS"].status == "insufficient"


def test_parity_fails_when_stored_off():
    tr = _two_regime()
    st = _stored(tr)
    st["LOW_VOL"] += 0.5
    rows = series.build_rows(tr, st, min_trades=5, parity_tol=0.10)
    assert rows["LOW_VOL"].parity_ok is False
    assert rows["HIGH_VOL"].parity_ok is True


def test_zero_trades_all_insufficient():
    rows = series.build_rows([], {}, min_trades=5, parity_tol=0.10)
    assert set(rows) == {"LOW_VOL", "TRANSITIONING", "HIGH_VOL", "CRISIS", "ALL"}
    assert all(r.status == "insufficient" for r in rows.values())
    assert all(len(r.returns) == 0 for r in rows.values())


def test_small_cell_insufficient():
    tr = _trades(12, "LOW_VOL", 1) + _trades(3, "HIGH_VOL", 2, "2024-06-03")
    rows = series.build_rows(tr, _stored(tr), min_trades=5, parity_tol=0.10)
    assert rows["HIGH_VOL"].status == "insufficient"
    assert rows["LOW_VOL"].status is None


def test_stored_none_gives_parity_none():
    tr = _two_regime()
    rows = series.build_rows(tr, {}, min_trades=5, parity_tol=0.10)
    assert rows["LOW_VOL"].parity_ok is None
    assert rows["LOW_VOL"].stored_sharpe is None
    assert rows["LOW_VOL"].status is None


def test_unsupported_config():
    assert series.unsupported_reason({"methodology": "options_backtest"})
    assert series.unsupported_reason({"intraday_trades": 3})
    assert series.unsupported_reason({"methodology": "discovery", "intraday_trades": 0}) is None
    assert series.unsupported_reason(None) is None


def test_all_without_stored_inherits_cell_failure():
    tr = _two_regime()
    st = _stored(tr)
    del st["ALL"]
    st["LOW_VOL"] += 0.5
    rows = series.build_rows(tr, st, min_trades=5, parity_tol=0.10)
    assert rows["ALL"].stored_sharpe is None
    assert rows["ALL"].parity_ok is False


def test_all_without_stored_and_clean_cells_is_none():
    tr = _two_regime()
    st = _stored(tr)
    del st["ALL"]
    rows = series.build_rows(tr, st, min_trades=5, parity_tol=0.10)
    assert rows["ALL"].parity_ok is None


def test_all_with_stored_compared_normally():
    tr = _two_regime()
    st = _stored(tr)
    st["ALL"] += 0.5
    rows = series.build_rows(tr, st, min_trades=5, parity_tol=0.10)
    assert rows["ALL"].parity_ok is False


# ── F4: the trade_count activation scores (activation_assigner._fetch_backtest_rows) ──
class _FakeCur:
    def __init__(self, shrink, regimes):
        self.shrink, self.regimes, self.sql = shrink, regimes, []

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        self.sql.append((s, params))
        if "FROM universe_shrink_metrics_effective" in s:
            assert "chosen" in s and "TOTAL" in s
            self._rows = list(self.shrink)
        elif "FROM strategy_backtest_regimes" in s:
            self._rows = list(self.regimes)
        else:
            raise AssertionError(s)

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class _FakeConn:
    def __init__(self, cur):
        self.cur = cur

    def cursor(self, *a, **k):
        return self.cur


def test_scored_trade_counts_prefers_chosen_shrink_rows():
    cur = _FakeCur([("LOW_VOL", 120), ("CRISIS", None)], [("LOW_VOL", 999)])
    assert series.scored_trade_counts(_FakeConn(cur), "r1") == {"LOW_VOL": 120}
    assert len(cur.sql) == 1 and cur.sql[0][1] == ("r1",)


def test_scored_trade_counts_falls_back_to_run_regimes():
    cur = _FakeCur([], [("LOW_VOL", 50), ("HIGH_VOL", 7)])
    assert series.scored_trade_counts(_FakeConn(cur), "r1") == {"LOW_VOL": 50, "HIGH_VOL": 7}
    assert "strategy_backtest_regimes" in cur.sql[1][0]
