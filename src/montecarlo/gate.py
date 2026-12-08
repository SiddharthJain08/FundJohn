"""The Monte Carlo gate: stored verdicts -> actions.

  * a `fail` regime cell of a `pass` strategy  -> cell_off
    (strategy_regime_params.eligible=false, set_by='mc_verdict')
  * a registry-`approved` strategy whose strategy-level verdict is `fail`
    -> deprecate (registry first, then manifest — candidate_reaper.js order)
  * candidates / pending_approval / deprecated: no action (promotion is
    blocked separately in src/lib/promotion_service.js)
  * benchmark sleeves (registry parameters.benchmark_sleeve=true): exempt

Strategy-level verdict = montecarlo.verdict.judge_strategy over the current
row verdicts. OPENCLAW_MC_GATE=0 = report-only: plans are still produced but
apply_actions writes nothing (audit included) and mc_failed_cells is empty.
Nothing here deletes rows; deprecation is a status flag and resurrection is
operator-only.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Optional

ACTOR = "system:mc_verdict"
SET_BY = "mc_verdict"
CELL_REGIMES = ("LOW_VOL", "TRANSITIONING", "HIGH_VOL", "CRISIS")

_SQL_CURRENT_ROWS = ("SELECT id, regime, verdict FROM strategy_mc_verdicts_current "
                     "WHERE strategy_id = %s")
_SQL_FAILED_CELLS = ("SELECT regime FROM strategy_mc_verdicts_current "
                     "WHERE strategy_id = %s AND verdict = 'fail' AND regime <> 'ALL'")
_SQL_ROW_VERDICTS = ("SELECT regime, verdict FROM strategy_mc_verdicts_current "
                     "WHERE strategy_id = %s")
_SQL_REGISTRY = ("SELECT status, (parameters ->> 'benchmark_sleeve') FROM strategy_registry "
                 "WHERE id = %s")
_SQL_CELLS = "SELECT regime_state, eligible FROM strategy_regime_params WHERE strategy_id = %s"
_SQL_AUDIT = ("INSERT INTO strategy_mc_gate_actions "
              "(strategy_id, regime, action, verdict_id, detail, dry_run) "
              "VALUES (%s, %s, %s, %s, %s, %s)")


def _log(msg: str) -> None:
    print(f"[mc.gate] {msg}", file=sys.stderr, flush=True)


def _rollback(conn) -> None:
    try:
        conn.rollback()
    except Exception:
        pass


def _json(obj):
    import psycopg2.extras
    return psycopg2.extras.Json(obj)


def gate_enabled() -> bool:
    return os.environ.get("OPENCLAW_MC_GATE") != "0"


# ── reads ───────────────────────────────────────────────────────────────────
def _fetchall(conn, sql: str, params: tuple) -> list:
    cur = conn.cursor()
    try:
        cur.execute(sql, params)
        return list(cur.fetchall())
    finally:
        cur.close()


def mc_failed_cells(conn, strategy_id: str) -> set:
    """Regime cells whose CURRENT verdict is `fail` (never 'ALL'). Empty when
    the gate is off. Fails open (empty set, logged) on a query error so an
    un-migrated box never stalls activation."""
    if not gate_enabled():
        return set()
    try:
        return {r[0] for r in _fetchall(conn, _SQL_FAILED_CELLS, (strategy_id,))}
    except Exception as e:
        _log(f"mc_failed_cells({strategy_id}) unavailable ({e}); no MC hard-off")
        _rollback(conn)
        return set()


def strategy_verdict(conn, strategy_id: str) -> Optional[str]:
    """judge_strategy over the strategy's current rows; None = no rows.
    Query errors propagate (callers decide whether to fail open)."""
    rows = _fetchall(conn, _SQL_ROW_VERDICTS, (strategy_id,))
    if not rows:
        return None
    from montecarlo.verdict import judge_strategy
    return judge_strategy({rg: v for rg, v in rows})


def _registry(conn, sid: str) -> tuple:
    rows = _fetchall(conn, _SQL_REGISTRY, (sid,))
    if not rows:
        return None, False
    status, sleeve = rows[0]
    return status, str(sleeve).lower() == "true"


# ── planning (pure read) ────────────────────────────────────────────────────
def plan_actions(conn, results: list) -> list:
    """[{'strategy_id','regime','action','verdict_id','detail'}].

    results: compute_strategy dicts after finalize_* (result['verdict'] =
    strategy-level, result['rows'][regime]['verdict'] = row verdicts).
    verdict_id is the id of the current persisted row with the same verdict
    (None when the result was not persisted, e.g. a dry run)."""
    actions = []
    for res in results:
        sid = res["strategy_id"]
        sv = res.get("verdict")
        if sv not in ("pass", "fail"):
            continue
        status, sleeve = _registry(conn, sid)
        if sleeve or status != "approved":
            continue
        row_v = {rg: (st or {}).get("verdict") for rg, st in (res.get("rows") or {}).items()}
        cur_ids = {rg: (vid, v) for vid, rg, v in _fetchall(conn, _SQL_CURRENT_ROWS, (sid,))}

        def _vid(rg):
            hit = cur_ids.get(rg)
            return hit[0] if hit and hit[1] == row_v.get(rg) else None

        if sv == "fail":
            src = "ALL" if row_v.get("ALL") == "fail" else next(
                (rg for rg in sorted(row_v) if row_v[rg] == "fail"), None)
            actions.append({
                "strategy_id": sid, "regime": None, "action": "deprecate",
                "verdict_id": _vid(src) if src else None,
                "detail": {"strategy_verdict": sv, "row_verdicts": row_v,
                           "source_regime": src, "registry_status": status}})
            continue
        fails = [rg for rg in CELL_REGIMES if row_v.get(rg) == "fail"]
        if not fails:
            continue
        cells = {rg: el for rg, el in _fetchall(conn, _SQL_CELLS, (sid,))}
        for rg in fails:
            if cells.get(rg) is not True:      # already off / no row = not eligible
                continue
            reasons = ((res["rows"].get(rg) or {}).get("reasons") or {}).get("judge")
            actions.append({
                "strategy_id": sid, "regime": rg, "action": "cell_off",
                "verdict_id": _vid(rg),
                "detail": {"strategy_verdict": sv, "cell_verdict": "fail",
                           "judge": reasons}})
    return actions


# ── manifest seam (monkeypatched in tests) ──────────────────────────────────
def _manifest_path() -> str:
    return str(Path(__file__).resolve().parents[1] / "strategies" / "manifest.json")


def _manifest_transition(sid: str, states, *, actor: str, reason: str) -> None:
    """Walk the manifest record toward states[-1] through `states`, taking each
    step that is a valid transition from the current state; save under the
    manifest lock (LifecycleStateMachine.save_manifest). Raises when the
    final state is not reached."""
    from strategies.lifecycle import (VALID_TRANSITIONS, LifecycleError,
                                      LifecycleStateMachine, StrategyState)
    path = _manifest_path()
    lsm = LifecycleStateMachine.from_manifest(path)
    if not lsm.is_registered(sid):
        raise LifecycleError(f"strategy {sid} not in manifest")
    targets = [StrategyState(s) for s in states]
    changed = False
    for tgt in targets:
        cur = lsm.get_state(sid)
        if cur == targets[-1]:
            break
        if (cur, tgt) in VALID_TRANSITIONS:
            lsm.transition(sid, tgt, actor=actor, reason=reason)
            changed = True
    if lsm.get_state(sid) != targets[-1]:
        raise LifecycleError(
            f"{sid}: cannot reach {targets[-1].value} from {lsm.get_state(sid).value}")
    if changed:
        lsm.save_manifest(path)


# ── apply ───────────────────────────────────────────────────────────────────
def _audit(cur, a: dict, detail: dict) -> None:
    cur.execute(_SQL_AUDIT, (a["strategy_id"], a.get("regime"), a["action"],
                             a.get("verdict_id"), _json(detail), False))


def _apply_cell_off(conn, a: dict) -> bool:
    cur = conn.cursor()
    try:
        cur.execute("UPDATE strategy_regime_params SET eligible=false, set_at=NOW(), set_by=%s "
                    "WHERE strategy_id=%s AND regime_state=%s AND eligible IS TRUE",
                    (SET_BY, a["strategy_id"], a["regime"]))
        if not cur.rowcount:
            conn.rollback()
            return False
        _audit(cur, a, dict(a.get("detail") or {}))
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


def _apply_deprecate(conn, a: dict) -> bool:
    sid = a["strategy_id"]
    reason = f"mc_verdict: strategy-level Monte Carlo verdict fail (verdict_id={a.get('verdict_id')})"
    cur = conn.cursor()
    try:
        # 1. registry first — closes the engine's trade gate (candidate_reaper.js order)
        cur.execute("UPDATE strategy_registry SET status='deprecated', deprecated_at=NOW(), "
                    "deprecation_reason=%s WHERE id=%s AND status='approved'", (reason, sid))
        if not cur.rowcount:
            conn.rollback()
            return False
        conn.commit()
        # 2. manifest; an error keeps the registry deprecation (safe drift direction)
        detail = dict(a.get("detail") or {})
        try:
            _manifest_transition(sid, ("deprecated",), actor=ACTOR, reason=reason)
            detail["manifest"] = "deprecated"
        except Exception as e:
            detail["manifest_error"] = f"{type(e).__name__}: {e}"
            _log(f"{sid}: registry deprecated, manifest transition failed ({e})")
        # 3. audit
        _audit(cur, a, detail)
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


def apply_actions(conn, actions: list, *, dry_run: bool) -> dict:
    """-> {'cell_off': n, 'deprecate': n, 'skipped': n}. Every write is
    conditional on the current state, so replaying a stale plan is a no-op
    (counted as skipped, no audit row). dry_run, or the gate off, writes
    nothing at all and counts the would-be actions."""
    out = {"cell_off": 0, "deprecate": 0, "skipped": 0}
    if dry_run or not gate_enabled():
        for a in actions:
            k = a.get("action")
            out[k if k in ("cell_off", "deprecate") else "skipped"] += 1
        return out
    for a in actions:
        kind = a.get("action")
        try:
            if kind == "cell_off" and a.get("regime") in CELL_REGIMES:
                done = _apply_cell_off(conn, a)
            elif kind == "deprecate":
                done = _apply_deprecate(conn, a)
            else:
                done = False
        except Exception as e:
            _log(f"{a.get('strategy_id')} {kind} failed ({e})")
            done = False
        out[kind if done else "skipped"] += 1
    return out


# ── operator-only resurrection ──────────────────────────────────────────────
def resurrect(conn, strategy_id: str, *, actor: str) -> None:
    """Manifest -> candidate (via ARCHIVED), registry -> pending_approval,
    current verdict rows superseded (never deleted), one audit row."""
    if not str(actor or "").startswith("operator:"):
        raise ValueError(f"resurrect is operator-only (actor={actor!r})")
    reason = f"mc_verdict: resurrected by {actor}"
    _manifest_transition(strategy_id, ("archived", "candidate"), actor=actor, reason=reason)
    cur = conn.cursor()
    try:
        cur.execute("UPDATE strategy_registry SET status='pending_approval' WHERE id=%s",
                    (strategy_id,))
        cur.execute("UPDATE strategy_mc_verdicts SET superseded=true "
                    "WHERE strategy_id=%s AND NOT superseded", (strategy_id,))
        n_sup = cur.rowcount
        cur.execute(_SQL_AUDIT, (strategy_id, None, "resurrect", None,
                                 _json({"actor": actor, "superseded_rows": n_sup}), False))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
