"""Series builder + parity check for the Monte Carlo validation engine.

Turns a strategy's stored primary-run trades into the exact equal-weight daily
return series the backtest of record used (engine code: _portfolio_daily_returns
/ aggregate_metrics), one Row per regime cell plus an overall 'ALL' row, and
checks each row's Sharpe against the stored number the activation layer reads.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Callable, Optional

import numpy as np
import pandas as pd

from backtest.unified_backtest import (
    CANONICAL_REGIMES, _portfolio_daily_returns, aggregate_metrics,
)

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MIN_TRADES = 100
PARITY_TOL_ENV = "OPENCLAW_MC_PARITY_TOL"
DEFAULT_PARITY_TOL = 0.10
ALL = "ALL"


def _log(msg: str) -> None:
    print(f"[mc.series] {msg}", file=sys.stderr, flush=True)


@dataclass
class Row:
    regime: str
    trades: list = field(default_factory=list)
    dates: list = field(default_factory=list)
    returns: np.ndarray = field(default_factory=lambda: np.array([]))
    sharpe: Optional[float] = None
    stored_sharpe: Optional[float] = None
    parity_ok: Optional[bool] = None
    status: Optional[str] = None


@dataclass
class StrategySeries:
    strategy_id: str
    run_id: str
    instrument_class: str
    trade_set: str
    rows: dict
    bars: dict
    run_config: dict


def unsupported_reason(config: Optional[dict]) -> Optional[str]:
    """Why the run cannot be judged by the daily kernel, else None."""
    cfg = config or {}
    if "options" in str(cfg.get("methodology") or "").lower():
        return "options trades"
    try:
        if int(cfg.get("intraday_trades") or 0) > 0:
            return "intraday trades"
    except (TypeError, ValueError):
        pass
    return None


def _as_float(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if np.isfinite(v) else None


def _make_row(regime: str, trades: list, stored, min_trades: int,
              parity_tol: float) -> Row:
    rets, dates = _portfolio_daily_returns(trades) if trades else (np.array([]), [])
    sharpe = aggregate_metrics(trades)["sharpe"] if trades else None
    sharpe = _as_float(sharpe)
    stored = _as_float(stored)
    parity = None if stored is None else (
        sharpe is not None and abs(sharpe - stored) <= parity_tol)
    status = "insufficient" if (len(trades) < min_trades or sharpe is None) else None
    return Row(regime=regime, trades=trades, dates=list(dates),
               returns=np.asarray(rets, dtype=float), sharpe=sharpe,
               stored_sharpe=stored, parity_ok=parity, status=status)


def build_rows(trades: list, stored: dict, min_trades: int,
               parity_tol: float) -> dict:
    """Pure, DB-free. Cells group by `entry_regime` (aggregate_per_regime
    semantics); 'ALL' is every trade. `stored` maps regime / 'ALL' -> Sharpe."""
    stored = stored or {}
    rows = {}
    for reg in CANONICAL_REGIMES:
        cell = [t for t in trades if t.get("entry_regime") == reg]
        rows[reg] = _make_row(reg, cell, stored.get(reg), min_trades, parity_tol)
    rows[ALL] = _make_row(ALL, list(trades), stored.get(ALL), min_trades, parity_tol)
    # No stored whole-window reference: the ALL row inherits a failure from any
    # cell, otherwise it is judged on the cell checks alone (None).
    if rows[ALL].stored_sharpe is None:
        cells = [rows[r].parity_ok for r in CANONICAL_REGIMES]
        rows[ALL].parity_ok = False if any(p is False for p in cells) else None
    return rows


# ── data access ─────────────────────────────────────────────────────────────
def default_prices_loader(path=None) -> Callable:
    """loader(tickers) -> long [ticker,date,open,high,low,close]. Never reads
    the whole panel: an empty ticker list returns an empty frame."""
    def _load(tickers):
        wanted = sorted({str(t) for t in (tickers or ()) if t})
        cols = ["ticker", "date", "open", "high", "low", "close"]
        if not wanted:
            return pd.DataFrame(columns=cols)
        from data import parquet_store as ps
        return ps.prices_read_table(
            cols, filters=[("ticker", "in", wanted)], path=path).to_pandas()
    return _load


def _latest_artifact() -> Optional[Path]:
    found = sorted((ROOT / "data").glob("universe_tier_membership_shrink-*.parquet"))
    return found[-1] if found else None


def _bars_from_prices(prices: pd.DataFrame) -> dict:
    bars = {}
    if prices is None or not len(prices):
        return bars
    for tkr, g in prices.groupby("ticker", sort=False):
        g = g.assign(date=pd.to_datetime(g["date"])).sort_values("date")
        g = g.drop_duplicates("date", keep="last").set_index("date")
        bars[str(tkr)] = g[["open", "high", "low", "close"]].astype(float)
    return bars


def _clean_trade(row: dict) -> dict:
    return {k: (float(v) if isinstance(v, Decimal) else v) for k, v in row.items()}


def scored_trade_counts(conn, run_id) -> dict:
    """{regime: trade_count} of the rows activation scores for this run —
    the same source and precedence as activation_assigner._fetch_backtest_rows:
    chosen universe_shrink_metrics_effective sleeves (non-TOTAL) when present,
    else strategy_backtest_regimes. NULL counts are omitted."""
    cur = conn.cursor()
    try:
        cur.execute("""SELECT regime_state, trade_count
                         FROM universe_shrink_metrics_effective
                        WHERE run_id = %s AND chosen AND regime_state <> 'TOTAL'""",
                    (run_id,))
        rows = list(cur.fetchall())
        if not rows:
            cur.execute("""SELECT regime_state, trade_count
                             FROM strategy_backtest_regimes WHERE run_id = %s""", (run_id,))
            rows = list(cur.fetchall())
    finally:
        cur.close()
    return {str(rg): int(n) for rg, n in rows if n is not None}


def load_strategy_series(conn, strategy_id: str, *, parity_tol: float = None,
                         prices_loader=None, artifact_path=None
                         ) -> Optional[StrategySeries]:
    """None = the strategy has no primary run."""
    import psycopg2.extras
    from backtest import backtest_panel
    from backtest.activation_assigner import get_activation_min_trades
    from backtest.trades_primary import LEGACY_TABLE
    from backtest.universe_shrink import FULL_TIER, bucket_trades, load_membership

    if parity_tol is None:
        parity_tol = float(os.environ.get(PARITY_TOL_ENV) or DEFAULT_PARITY_TOL)
    cur = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
    cur.execute("""SELECT run_id::text AS run_id, total_sharpe, config_json
                     FROM strategy_backtest_runs
                    WHERE strategy_id=%s AND primary_window
                    ORDER BY run_at DESC LIMIT 1""", (strategy_id,))
    run = cur.fetchone()
    if not run:
        return None
    run_id, config = run["run_id"], dict(run["config_json"] or {})
    cls = backtest_panel.instrument_class_for(strategy_id)

    # Always the base table: the hot cache may be absent and carries the same rows.
    cur.execute(f"SELECT * FROM {LEGACY_TABLE} WHERE run_id=%s ORDER BY trade_seq",
                (run_id,))
    trades = [_clean_trade(dict(r)) for r in cur.fetchall()]

    cur.execute("""SELECT tier FROM universe_shrink_metrics
                    WHERE run_id=%s AND chosen LIMIT 1""", (run_id,))
    chosen = cur.fetchone()
    cur.execute("""SELECT parity_ok FROM universe_shrink_parity
                    WHERE strategy_id=%s AND run_id=%s""", (strategy_id, run_id))
    par = cur.fetchone()
    use_chosen = chosen is not None and not (par is not None and par["parity_ok"] is False)

    n_run_trades = len(trades)
    if use_chosen:
        tier = chosen["tier"]
        if tier != FULL_TIER:
            art = Path(artifact_path) if artifact_path else _latest_artifact()
            if art is None or not art.exists():
                raise RuntimeError(
                    f"{strategy_id}: chosen tier {tier!r} but no membership artifact")
            snaps, members = load_membership(art)
            trades = bucket_trades(trades, snaps, members)[tier]
        cur.execute("""SELECT regime_state, sharpe FROM universe_shrink_metrics_effective
                        WHERE run_id=%s AND chosen""", (run_id,))
        stored = {("ALL" if r["regime_state"] == "TOTAL" else r["regime_state"]):
                  _as_float(r["sharpe"]) for r in cur.fetchall()}
        # The stored TOTAL row is a regime-frequency blend (different
        # methodology): never a parity reference. The run's whole-window
        # total_sharpe is, but only when the judged set is the whole run.
        stored[ALL] = (_as_float(run["total_sharpe"])
                       if len(trades) == n_run_trades else None)
        trade_set = "chosen"
    else:
        cur.execute("""SELECT regime_state, sharpe FROM strategy_backtest_regimes
                        WHERE run_id=%s""", (run_id,))
        stored = {r["regime_state"]: _as_float(r["sharpe"]) for r in cur.fetchall()}
        stored[ALL] = _as_float(run["total_sharpe"])
        trade_set = "full"

    try:
        min_trades = get_activation_min_trades(cur, cls)
    except Exception:
        conn.rollback()
        min_trades = None
    min_trades = DEFAULT_MIN_TRADES if min_trades is None else int(min_trades)

    tickers = sorted({t["ticker"] for t in trades if t.get("ticker")})
    bars = {}
    if tickers:
        loader = prices_loader or default_prices_loader()
        prices = loader(tickers)
        closes_for = backtest_panel.build_close_lookup(prices)
        trades = backtest_panel.prepare_trades_for_curve(trades, closes_for)
        bars = _bars_from_prices(prices)
        del prices

    rows = build_rows(trades, stored, min_trades, parity_tol)
    why = unsupported_reason(config)
    if why:
        _log(f"{strategy_id}: unsupported ({why})")
        for r in rows.values():
            r.status = "unsupported"
    return StrategySeries(strategy_id=strategy_id, run_id=run_id,
                          instrument_class=cls, trade_set=trade_set,
                          rows=rows, bars=bars, run_config=config)
