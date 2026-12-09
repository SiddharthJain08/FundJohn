#!/usr/bin/env python3
"""Monte Carlo Stage 3 variant worker: ONE deferred-commit backtest of a
strategy under an explicit parameter dict, its whole-run daily return series
read back on the SAME (uncommitted) connection, then ROLLED BACK.

  mc_param_variant.py --strategy SID --params JSON --out PATH
                      [--universe-cap X] [--end-date D] [--start-date D]

Never commits. The series is read before anything can roll back, and its
run_id must equal the run_id run_backtest returned (else the variant fails:
the series would belong to another run). Writes PATH atomically as .npz
(dates datetime64[D], returns, n_trades, sharpe = Sharpe of the series REBUILT
from daily closes, engine_sharpe = run_backtest's own metrics['sharpe'],
parity_ok / status of the ALL row, elapsed_s, params_json).
Exit 0 on success, non-zero otherwise.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT / "src"), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from backtest import unified_backtest as ub  # noqa: E402
from montecarlo import series  # noqa: E402

LOCK_TIMEOUT_MS = 30000
IDLE_IN_TXN_TIMEOUT_MS = 600000


def _log(msg: str) -> None:
    print(f"[mc.param_variant] {msg}", file=sys.stderr, flush=True)


def _connect():
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except Exception:
        pass
    import psycopg2
    # lock_timeout as a session option: a SET statement would open the
    # transaction before the simulation (idle-in-transaction for its length).
    return psycopg2.connect(os.environ["POSTGRES_URI"],
                            options=(f"-c lock_timeout={int(LOCK_TIMEOUT_MS)} "
                                     f"-c idle_in_transaction_session_timeout="
                                     f"{int(IDLE_IN_TXN_TIMEOUT_MS)}"))


def _canon(params: dict) -> str:
    from montecarlo.param_search import _canon as c
    return c(params)


def write_npz(path, *, dates, returns, n_trades, sharpe, elapsed_s, params,
              engine_sharpe=None, parity_ok=None, status=None) -> None:
    """tmp (non-.npz name, so a crashed write never looks like a cache hit) + os.replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    d = np.array([np.datetime64(pd.Timestamp(x).date(), "D") for x in (dates or [])],
                 dtype="datetime64[D]")
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    with open(tmp, "wb") as fh:
        np.savez(fh, dates=d, returns=np.asarray(returns, dtype=float),
                 n_trades=np.int64(n_trades),
                 sharpe=np.float64(np.nan if sharpe is None else sharpe),
                 engine_sharpe=np.float64(np.nan if engine_sharpe is None else engine_sharpe),
                 parity_ok=np.array("none" if parity_ok is None else str(bool(parity_ok)).lower()),
                 status=np.array("" if status is None else str(status)),
                 elapsed_s=np.float64(elapsed_s), params_json=np.array(_canon(params)))
    os.replace(tmp, path)


def run(strategy_id: str, params: dict, out, *, universe_cap=None, end_date=None,
        start_date=None) -> int:
    t0 = time.monotonic()
    c = _connect()
    kw = {"start_date": str(start_date)} if start_date else {}
    try:
        run_id, metrics = ub.run_backtest(
            strategy_id, conn=c, commit=False, return_metrics=True,
            strategy_params=dict(params), universe_cap=universe_cap, end_date=end_date,
            generate_tearsheet=False, **kw)
        ss = series.load_strategy_series(c, strategy_id)
        if ss is None or str(ss.run_id) != str(run_id):
            got = None if ss is None else ss.run_id
            _log(f"{strategy_id}: series run_id {got} != variant run {run_id}; variant failed")
            return 3
        row = ss.rows["ALL"]
        dates, rets = list(row.dates), np.asarray(row.returns, dtype=float)
        n_trades, sharpe = len(row.trades), row.sharpe
        engine_sharpe = (metrics or {}).get("sharpe")
        parity_ok, status = row.parity_ok, row.status
        del ss
    finally:
        try:
            c.rollback()
        finally:
            try:
                c.close()
            except Exception:
                pass
    write_npz(out, dates=dates, returns=rets, n_trades=n_trades, sharpe=sharpe,
              elapsed_s=time.monotonic() - t0, params=params, engine_sharpe=engine_sharpe,
              parity_ok=parity_ok, status=status)
    _log(f"{strategy_id}: run {run_id} rolled back; n_trades={n_trades} sharpe={sharpe} "
         f"engine_sharpe={engine_sharpe} "
         f"parity_ok={parity_ok} status={status} "
         f"-> {out}")
    return 0


OOM_SCORE_ADJ_PATH = "/proc/self/oom_score_adj"


def _mark_oom_victim(path: str = OOM_SCORE_ADJ_PATH) -> bool:
    """oom_score_adj=1000 for this worker only (best-effort; systemd scopes
    reject OOMScoreAdjust): on the no-swap box the kernel evicts a variant
    before the live engine."""
    try:
        with open(path, "w") as fh:
            fh.write("1000")
        return True
    except OSError:
        return False


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--strategy", required=True)
    ap.add_argument("--params", required=True, help="JSON object")
    ap.add_argument("--out", required=True)
    ap.add_argument("--universe-cap", default=None)
    ap.add_argument("--end-date", default=None)
    ap.add_argument("--start-date", default=None)
    a = ap.parse_args(argv)
    _mark_oom_victim()
    try:
        params = json.loads(a.params)
        if not isinstance(params, dict):
            raise ValueError("--params must be a JSON object")
        return run(a.strategy, params, a.out, universe_cap=a.universe_cap or None,
                   end_date=a.end_date or None, start_date=a.start_date or None)
    except Exception as e:  # noqa: BLE001
        _log(f"{a.strategy}: variant failed ({type(e).__name__}: {e})")
        return 2


if __name__ == "__main__":
    sys.exit(main())
