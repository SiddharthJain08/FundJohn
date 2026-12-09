"""Stage 2 exit search: replay a strategy's real entries under a grid of
stop / target scales and choose a variant under overfitting controls.

Each variant rescales every non-hook trade's stored stop and target
fractions (a NaN leg stays absent) and replays the whole book through the
kernel (`nulls._full_row`), giving one daily return column per variant on
the union calendar (NaN = no open position that day). Selection:

* CSCV (`stats.cscv_pbo`) → per-variant median out-of-sample rank,
  smoothed over its grid neighbours (`stats.plateau_scores`);
* candidate = argmax plateau; tied maxima go to the variant nearest the
  baseline (|log ks| + |log kt|), so a tie with the baseline keeps it;
* gates on the candidate: PBO < 0.30, paired-bootstrap P(candidate beats
  baseline) >= 0.90, White reality check on every non-baseline
  candidate − baseline daily difference series (len(VARIANTS) − 1) (joint stationary block bootstrap of the
  max-statistic) p_reality <= 0.05;
* a gated candidate on the grid boundary is `candidate_at_edge` (reason
  grid_edge): its optimum is not bracketed, and tight stop+target corners
  match a known daily-bar fill bias — recorded, never auto-applied.

No DB access and no backtests here: the caller confirms and persists.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from backtest.risk_free import rf_daily_for
from montecarlo import nulls, stats as mcstats
from montecarlo.bootstrap import paired_bootstrap, series_sharpe

# 0.25× added on both axes on operator order 2026-12-08 21:58Z (7 × 7 = 49 variants).
STOP_SCALES = (0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0)
TARGET_SCALES = (0.25, 0.5, 1.0, 1.5, 2.0, 3.0, 4.0)
MIN_TRADES = 300
MIN_KERNEL_MATCH = 0.99
PBO_MAX = 0.30
P_IMPROVE_MIN = 0.90
DSR_MIN = 0.95             # applied to dsr := 1 − p_reality (see search)
P_REALITY_MAX = 0.05
REALITY_MIN_DAYS = 20
REALITY_CHUNK = 200
GRID_SHAPE = (len(STOP_SCALES), len(TARGET_SCALES))
VARIANTS = [(ks, kt) for ks in STOP_SCALES for kt in TARGET_SCALES]
BASELINE_IDX = VARIANTS.index((1.0, 1.0))


def is_edge(stop_scale: float, target_scale: float) -> bool:
    return (stop_scale in (min(STOP_SCALES), max(STOP_SCALES))
            or target_scale in (min(TARGET_SCALES), max(TARGET_SCALES)))


def pick_candidate(plat: np.ndarray, b: int) -> int:
    """argmax plateau; tied maxima go to the variant nearest the baseline
    (smallest |log ks| + |log kt|; the baseline itself wins any tie)."""
    best = np.nanmax(plat)
    ties = np.flatnonzero(plat == best)
    return int(min(ties, key=lambda j: (abs(math.log(VARIANTS[j][0]))
                                        + abs(math.log(VARIANTS[j][1])), j)))


def _non_hook(trades) -> list:
    return [t for t in (trades or []) if not nulls._is_hook(t)]


def variant_matrix(trades: list, store, run_config: dict, *, chunk: int = 20000) -> dict:
    """(n_days, len(VARIANTS)) daily return matrix of the book's real entries replayed
    under every (stop_scale, target_scale); hook-exit trades excluded."""
    book = _non_hook(trades)
    ctx = nulls._Ctx(book, store, run_config)
    base_sf, base_tf = ctx.sf.copy(), ctx.tf.copy()
    cols, km = [], None
    for j, (ks, kt) in enumerate(VARIANTS):
        ctx.sf, ctx.tf = base_sf * ks, base_tf * kt
        m, _, dates, rets, _ = nulls._full_row(ctx, chunk)
        if j == BASELINE_IDX:
            km = m
        d = np.array([np.datetime64(pd.Timestamp(x).date(), "D") for x in dates],
                     dtype="datetime64[D]")
        cols.append((d, rets))
    ctx.sf, ctx.tf = base_sf, base_tf
    U = (np.unique(np.concatenate([d for d, _ in cols])) if cols
         else np.array([], dtype="datetime64[D]"))
    M = np.full((len(U), len(VARIANTS)), np.nan)
    for j, (d, r) in enumerate(cols):
        if len(d):
            M[np.searchsorted(U, d), j] = r
    return {"dates": U, "M": M, "variants": list(VARIANTS), "baseline_idx": BASELINE_IDX,
            "n_trades": len(book), "kernel_match": km}


def _fin(x):
    return float(x) if x is not None and math.isfinite(float(x)) else None


def _dsr(sharpe, returns, n_trials, sd):
    from montecarlo import verdict   # Stage 1's DSR conventions (raw kurtosis, ddof=1 sd)
    return verdict._dsr(sharpe, returns, n_trials, sd)


def _resampled_sharpes(Dc: np.ndarray, idx: np.ndarray, sd: np.ndarray = None) -> np.ndarray:
    """(R, k) annualised statistic of every column of Dc resampled with the
    SAME row indices idx (R, n): mean of the resampled finite values divided
    by the column's FULL-SAMPLE sd (ddof=1) — the observed Sharpe at rf 0,
    studentised with a fixed scale as in Hansen's SPA, so a resample that
    happens to drop a sparse column's few non-zero days cannot divide by a
    near-zero sd. < REALITY_MIN_DAYS finite days in a draw, or a column whose
    full-sample sd is below the engine floor ⇒ −inf."""
    if sd is None:
        sd = _col_sd(Dc)
    out = np.empty((idx.shape[0], Dc.shape[1]))
    for v in range(Dc.shape[1]):
        X = Dc[idx, v]
        ok = np.isfinite(X)
        cnt = ok.sum(axis=1)
        if not np.isfinite(sd[v]) or sd[v] < 1e-9:
            out[:, v] = -np.inf
            continue
        m = np.where(ok, X, 0.0).sum(axis=1) / np.maximum(cnt, 1)
        st = m / sd[v] * math.sqrt(mcstats.TRADING_DAYS)
        st[cnt < REALITY_MIN_DAYS] = -np.inf
        out[:, v] = st
    return out


def _col_sd(D: np.ndarray) -> np.ndarray:
    fin = np.isfinite(D)
    cnt = fin.sum(axis=0)
    with np.errstate(invalid="ignore", divide="ignore"):
        mu = np.where(fin, D, 0.0).sum(axis=0) / np.maximum(cnt, 1)
        ss = (np.where(fin, D - mu, 0.0) ** 2).sum(axis=0)
        sd = np.sqrt(ss / np.maximum(cnt - 1, 1))
    sd[cnt < 2] = np.nan
    return sd


def reality_check(D: np.ndarray, c: int, *, n: int, seed: int, block_floor: int = 5) -> dict:
    """White (2000) reality check of column c of the difference matrix D
    (n_days, k; NaN = no observation). Statistic t_v = Sharpe (rf 0) of d_v
    (engine `series_sharpe`); null = each column centred on its nan-mean;
    n joint stationary-block resamples of the row indices (block =
    Politis-White of d_c), max over columns of the resampled centred
    statistic (`_resampled_sharpes`). p = (1 + #{max* >= t_c}) / (n + 1)."""
    from montecarlo.bootstrap import _stationary_indices
    D = np.asarray(D, dtype=float)
    t = series_sharpe(D.T, np.zeros((D.shape[1], D.shape[0])))
    out = {"p_reality": None, "t": t, "block": None, "n": int(n)}
    tc = t[c]
    if not np.isfinite(tc) or D.shape[0] < 2 or n < 1:
        return out
    with np.errstate(invalid="ignore"):
        mu = np.nanmean(D, axis=0)
    Dc = D - np.where(np.isfinite(mu), mu, 0.0)[None, :]
    sd = _col_sd(D)
    block = mcstats.politis_white_block(D[:, c], floor=block_floor)
    rng = np.random.default_rng(seed)
    hits, done = 0, 0
    while done < n:
        r = min(REALITY_CHUNK, n - done)
        idx = _stationary_indices(rng, r, D.shape[0], block)
        mx = _resampled_sharpes(Dc, idx, sd).max(axis=1)
        hits += int(np.sum(mx >= tc))
        done += r
    out.update(p_reality=(1 + hits) / (n + 1), block=int(block))
    return out


def search(trades: list, store, run_config: dict, *, seed: int, n_bootstrap: int = 5000,
           block_floor: int = 5, n_reality: int = 2000) -> dict:
    out = {"decision": None, "reasons": [], "n_trades": len(_non_hook(trades)), "pbo": None,
           "candidate": None, "baseline_sharpe": None, "candidate_sharpe": None,
           "p_improve": None, "dsr": None, "dsr_level": None, "improve_sharpe": None,
           "p_reality": None,
           "kernel_match": None, "grid": []}
    if out["n_trades"] < MIN_TRADES:
        out["decision"] = "insufficient"
        out["reasons"].append(f"n_trades={out['n_trades']}<{MIN_TRADES}")
        return out
    vm = variant_matrix(trades, store, run_config)
    out["kernel_match"] = km = vm["kernel_match"]
    if km is None or km < MIN_KERNEL_MATCH:
        out["decision"] = "unsupported"
        out["reasons"].append(f"kernel_match={km}<{MIN_KERNEL_MATCH}")
        return out

    dates, M, b = vm["dates"], vm["M"], vm["baseline_idx"]
    rf = rf_daily_for(pd.DatetimeIndex(dates))
    sh = series_sharpe(M.T, np.broadcast_to(rf, M.T.shape))
    cv = mcstats.cscv_pbo(M, rf)
    med = (np.median(cv["oos_rank"], axis=0) if cv["n_splits"]
           else np.full(len(VARIANTS), np.nan))
    plat = mcstats.plateau_scores(med, GRID_SHAPE)
    out["pbo"] = _fin(cv["pbo"])
    out["baseline_sharpe"] = _fin(sh[b])
    out["grid"] = [{"stop_scale": ks, "target_scale": kt, "sharpe": _fin(sh[j]),
                    "median_oos_rank": _fin(med[j]), "plateau": _fin(plat[j])}
                   for j, (ks, kt) in enumerate(VARIANTS)]

    if not np.isfinite(plat).any():
        out["decision"] = "keep_baseline"
        out["reasons"].append("no_rankable_variant")
        return out
    c = pick_candidate(plat, b)
    if c == b:
        out["decision"] = "keep_baseline"
        out["reasons"].append("baseline_is_best")
        return out

    ks, kt = VARIANTS[c]
    out["candidate"] = {"stop_scale": ks, "target_scale": kt}
    out["candidate_sharpe"] = _fin(sh[c])
    bs = paired_bootstrap(dates, M[:, c], dates, M[:, b], n=n_bootstrap,
                          block_floor=block_floor, seed=nulls._subseed(seed, "exit_improve"))
    out["p_improve"] = _fin(bs.get("p_beat_bench"))
    fin_sh = sh[np.isfinite(sh)]
    sd = float(np.std(fin_sh, ddof=1)) if fin_sh.size > 1 else 0.0
    out["dsr_level"] = _fin(_dsr(out["candidate_sharpe"], M[:, c], len(VARIANTS), sd))
    others = [v for v in range(len(VARIANTS)) if v != b]
    rc = reality_check(M[:, others] - M[:, [b]], others.index(c), n=n_reality,
                       seed=nulls._subseed(seed, "exit_reality"), block_floor=block_floor)
    out["improve_sharpe"] = _fin(rc["t"][others.index(c)])
    out["p_reality"] = pr = _fin(rc["p_reality"])
    # `dsr` is kept as 1 − p_reality so the >= DSR_MIN rule, the chosen JSONB
    # and the dashboard column stay consistent; it is NOT a deflated Sharpe.
    out["dsr"] = None if pr is None else 1.0 - pr

    pbo, pi = out["pbo"], out["p_improve"]
    if pbo is None or pbo >= PBO_MAX:
        out["reasons"].append(f"pbo={pbo}>={PBO_MAX}")
    if pi is None or pi < P_IMPROVE_MIN:
        out["reasons"].append(f"p_improve={pi}<{P_IMPROVE_MIN}")
    if pr is None or pr > P_REALITY_MAX:
        out["reasons"].append(f"reality_check p_reality={pr}>{P_REALITY_MAX}")
    if out["reasons"]:
        out["decision"] = "keep_baseline"
    elif is_edge(ks, kt):
        out["decision"] = "candidate_at_edge"      # unbracketed optimum: never auto-applied
        out["reasons"].append("grid_edge")
    else:
        out["decision"] = "candidate"
    return out


# ── apply path (DB + confirming backtest) ───────────────────────────────────
STAGE = "exit"
ACTOR = "mc_exit_search"
STOP_SCALE_BOUNDS = (0.25, 4.0)
TARGET_SCALE_BOUNDS = (0.25, 6.0)
CELL_REGIMES = ("LOW_VOL", "TRANSITIONING", "HIGH_VOL", "CRISIS")
HOOK_UNSUPPORTED_FRAC = 0.01
CONFIRM_MIN_DELTA = 0.10           # confirm Sharpe − baseline must show a real effect
CONFIRM_MIN_TRADES = 30
LIVE_DISTANCE_BOUNDS = (0.01, 0.50)   # live executor floors bracket distances at 1 %, caps at 50 %
_OVERRIDE_KEYS = ("stop_pct", "target_pct", "stop_scale", "target_scale")


def _log(msg: str) -> None:
    import sys
    print(f"[mc.exit_search] {msg}", file=sys.stderr, flush=True)


def _rollback(conn) -> None:
    try:
        conn.rollback()
    except Exception:
        pass


def eligible(conn, strategy_id: str) -> tuple:
    """(ok, reason): registry approved, not a benchmark sleeve, enforced
    strategy-level MC verdict == 'pass'."""
    from montecarlo import gate
    status, sleeve = gate._registry(conn, strategy_id)
    if status != "approved":
        return False, f"registry status={status}"
    if sleeve:
        return False, "benchmark sleeve"
    v = gate.strategy_verdict(conn, strategy_id, enforced_only=True)
    if v != "pass":
        return False, f"mc verdict={v}"
    return True, "ok"


def _cell_eligibility(conn, strategy_id: str) -> dict:
    cur = conn.cursor()
    try:
        cur.execute("SELECT regime_state, eligible FROM strategy_regime_params "
                    "WHERE strategy_id = %s", (strategy_id,))
        return {str(rg): bool(e) for rg, e in cur.fetchall()}
    finally:
        cur.close()


def eligible_cells(cells: dict) -> list:
    """Canonical regimes whose row is eligible; a missing row is NOT eligible."""
    return [rg for rg in CELL_REGIMES if cells.get(rg) is True]


def _empty(strategy_id, base_run_id, regimes, decision, reason) -> dict:
    return {"strategy_id": strategy_id, "base_run_id": base_run_id, "regimes": list(regimes),
            "decision": decision, "reasons": [reason], "n_trades": 0, "pbo": None,
            "candidate": None, "baseline_sharpe": None, "candidate_sharpe": None,
            "p_improve": None, "dsr": None, "p_reality": None, "kernel_match": None,
            "grid": []}


def median_distances(trades: list) -> dict:
    """{regime: {'stop': median |stop/entry − 1|, 'target': …}} from the
    stored levels of the non-hook trades (None where a leg is absent)."""
    by: dict = {}
    for t in _non_hook(trades):
        e = t.get("entry_price")
        try:
            e = float(e)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(e) or e <= 0:
            continue
        d = by.setdefault(str(t.get("entry_regime")), {"stop": [], "target": []})
        for leg, key in (("stop", "signal_stop"), ("target", "signal_target")):
            v = t.get(key)
            try:
                v = float(v)
            except (TypeError, ValueError):
                continue
            if math.isfinite(v) and v > 0:
                d[leg].append(abs(v / e - 1.0))
    return {rg: {leg: (float(np.median(v)) if v else None) for leg, v in d.items()}
            for rg, d in by.items()}


def live_bounds_violations(distances: dict, candidate: dict, regimes) -> list:
    """Searched regimes whose median stored distance × candidate scale falls
    outside LIVE_DISTANCE_BOUNDS (a leg without stored levels is not checked)."""
    lo, hi = LIVE_DISTANCE_BOUNDS
    bad = []
    for rg in regimes:
        md = (distances or {}).get(rg) or {}
        for leg, key in (("stop", "stop_scale"), ("target", "target_scale")):
            if md.get(leg) is None:
                continue
            x = float(md[leg]) * float(candidate[key])
            if not (lo <= x <= hi):
                bad.append(f"{rg} {leg} {x:.4f}")
    return bad


def search_strategy(conn, strategy_id: str, *, cfg: dict) -> dict:
    """Load the primary run as Stage 1 does (judged trade set, engine bars
    trimmed to the run window), keep trades entered in currently eligible
    cells, and run `search`."""
    import gc
    import zlib
    from montecarlo import kernel, series, verdict
    from montecarlo.kernel import _setting

    ss = series.load_strategy_series(conn, strategy_id, parity_tol=(cfg or {}).get("parity_tol"),
                                     prices_loader=kernel.engine_prices_loader())
    if ss is None:
        return _empty(strategy_id, None, [], "insufficient", "no primary run")
    run_id = ss.run_id
    run_cfg = dict(ss.run_config or {})
    gap_fill = _setting(run_cfg, "gap_fill", "OPENCLAW_BT_GAP_FILL", "level")
    regimes: list = []

    def _out(res):
        res.update({"strategy_id": strategy_id, "base_run_id": run_id, "regimes": regimes,
                    "gap_fill": gap_fill, "trade_set": ss.trade_set})
        return res

    why = series.unsupported_reason(run_cfg)
    if why:
        return _out(_empty(strategy_id, run_id, regimes, "unsupported", why))
    if not run_cfg.get("start_date") or not run_cfg.get("end_date"):
        s_date, e_date = verdict._run_window(conn, run_id)
        run_cfg["start_date"] = run_cfg.get("start_date") or verdict._iso(s_date)
        run_cfg["end_date"] = run_cfg.get("end_date") or verdict._iso(e_date)
    regimes.extend(eligible_cells(_cell_eligibility(conn, strategy_id)))
    if not run_cfg.get("start_date") or not run_cfg.get("end_date"):
        return _out(_empty(strategy_id, run_id, regimes, "unsupported", "no_run_window"))
    if not regimes:
        return _out(_empty(strategy_id, run_id, regimes, "insufficient", "no_eligible_cells"))
    allowed = set(regimes)
    trades = [t for t in ss.rows["ALL"].trades if t.get("entry_regime") in allowed]
    if trades:
        hook_frac = sum(1 for t in trades if nulls._is_hook(t)) / len(trades)
        if hook_frac > HOOK_UNSUPPORTED_FRAC:
            return _out(_empty(strategy_id, run_id, regimes, "unsupported",
                               f"hook_exits frac={hook_frac:.3f}>{HOOK_UNSUPPORTED_FRAC}"))
    distances = median_distances(trades)
    store = kernel.BarStore(verdict._trim(ss.bars, run_cfg.get("end_date")))
    _rollback(conn)        # no idle-in-transaction across the replay
    ss.bars = {}
    ss.rows = {}
    gc.collect()
    try:
        res = search(trades, store, run_cfg,
                     seed=zlib.crc32(f"{run_id}:exit_search".encode()),
                     n_bootstrap=int((cfg or {}).get("n_bootstrap") or 5000),
                     block_floor=int((cfg or {}).get("block_floor") or 5))
    finally:
        del store, trades
        gc.collect()
    res["median_distances"] = distances
    return _out(res)


def _existing_params(conn, strategy_id: str) -> dict:
    """{regime: {stop_pct, target_pct, stop_scale, target_scale}} of every row."""
    cur = conn.cursor()
    try:
        cur.execute("SELECT regime_state, stop_pct, target_pct, stop_scale, target_scale "
                    "FROM strategy_regime_params WHERE strategy_id = %s", (strategy_id,))
        return {str(r[0]): {k: (None if v is None else float(v))
                            for k, v in zip(_OVERRIDE_KEYS, r[1:])}
                for r in cur.fetchall()}
    finally:
        cur.close()


def _clamp(raw: float, bounds: tuple) -> float:
    return min(bounds[1], max(bounds[0], raw))


def compose_scales(existing: dict, candidate: dict, regimes) -> tuple:
    """new scale = existing scale (or 1.0) x candidate, clamped. A composed
    1.0 on a NULL scale stays NULL (None) so the leg keeps the exact pre-scale
    expression. -> ({regime: {'stop_scale','target_scale'}}, reasons)."""
    out, why = {}, []
    for rg in regimes:
        ex = existing.get(rg) or {}
        row = {}
        for key, bounds in (("stop_scale", STOP_SCALE_BOUNDS),
                            ("target_scale", TARGET_SCALE_BOUNDS)):
            old = ex.get(key)
            raw = (1.0 if old is None else float(old)) * float(candidate[key])
            val = _clamp(raw, bounds)
            if val != raw:
                why.append(f"clamped {key} {rg} {raw:.4g}->{val:.4g}")
            row[key] = None if (old is None and val == 1.0) else val
        out[rg] = row
    return out, why


def build_override_map(existing: dict, composed: dict) -> dict:
    """Injected param_override equal to the post-apply DB state: every regime
    with any override keeps its values; searched regimes get the composed
    scales. (A regime absent from an injected map gets NO override.)"""
    out = {}
    for rg, ex in existing.items():
        row = {k: ex.get(k) for k in _OVERRIDE_KEYS if ex.get(k) is not None}
        if row:
            out[rg] = row
    for rg, c in composed.items():
        row = dict(out.get(rg) or {})
        for k, v in c.items():
            if v is None:
                row.pop(k, None)
            else:
                row[k] = v
        if row:
            out[rg] = row
        else:
            out.pop(rg, None)
    return out


def _rebuild_panel(strategy_id: str) -> None:
    from backtest.backtest_panel import rebuild
    rebuild(strategy_id)


def _reassign(strategy_id: str) -> int:
    """Chosen-tier sleeve/eligibility refresh, exactly as coupling runs it."""
    import os
    import subprocess
    import sys
    from execution import backtest_coupled_recs as bcr
    r = subprocess.run([sys.executable, "scripts/run_universe_shrink.py",
                        "--strategy", strategy_id, "--reassign"],
                       cwd=str(bcr._repo_root()), timeout=900, capture_output=True, text=True,
                       env={**os.environ, "PYTHONPATH": "src"})
    return r.returncode


def _set_scales(em, sid, rg, stop_scale, target_scale, **kw) -> None:
    em.set_params(strategy_id=sid, regime_state=rg, stop_scale=stop_scale,
                  target_scale=target_scale, actor=ACTOR, source=ACTOR, **kw)


def _run_end_date(cconn, run_id):
    """end_date of a (possibly uncommitted) run, read on its own connection."""
    with cconn.cursor() as cur:
        cur.execute("SELECT end_date FROM strategy_backtest_runs WHERE run_id = %s", (run_id,))
        row = cur.fetchone()
    return _iso_date(row[0]) if row else None


def _iso_date(d):
    if d is None:
        return None
    import pandas as pd
    return str(pd.Timestamp(d).date())


def confirm_and_apply(conn, result: dict, *, dry_run: bool, runner=None,
                      window_hit=None) -> dict:
    """Candidate only: one deferred-commit confirming backtest with the
    composed scales (chosen-tier strategies: a tier probe judged against the
    chosen-tier baseline, then the full-universe canonical run, refused
    `full_run_worse` when its total Sharpe is below the base run's stored
    total), accepted iff confirm Sharpe − baseline ≥ CONFIRM_MIN_DELTA on
    ≥ 30 trades. Before any compute, a candidate whose scaled median stop or
    target distance leaves LIVE_DISTANCE_BOUNDS is refused
    `distance_out_of_live_bounds`. Any failure rolls the run back and leaves
    strategy_regime_params as it was.

    window_hit(lead_minutes) -> bool: checked before the first confirming
    run (lead 60, chosen-tier 80 — two runs) and before the chosen-tier
    canonical run (lead 45); a hit ⇒ nothing applied, reason `window`."""
    from execution import backtest_coupled_recs as bcr
    from execution import regime_param_override as rpo
    from montecarlo import gate
    from strategies import eligibility_manager as em

    out = dict(result)
    out["reasons"] = list(out.get("reasons") or [])
    out.update({"applied": False, "confirm_sharpe": None, "confirm_baseline": None,
                "new_run_id": None, "apply_reason": None})
    if out.get("decision") != "candidate":
        out["apply_reason"] = "not_candidate"
        return out
    sid, cand = out["strategy_id"], out["candidate"]
    regimes = list(out.get("regimes") or [])
    existing = _existing_params(conn, sid)
    composed, clamped = compose_scales(existing, cand, regimes)
    out["reasons"].extend(clamped)
    out["composed"] = composed
    cmap = build_override_map(existing, composed)
    out["override_map"] = cmap

    def _refuse(reason, decision="confirm_rejected"):
        out["decision"], out["apply_reason"] = decision, reason
        _log(f"{sid}: not applied ({reason})")
        return out

    bad = live_bounds_violations(out.get("median_distances"), cand, regimes)
    if bad:
        out["reasons"].extend(f"live_bounds {b}" for b in bad)
        return _refuse("distance_out_of_live_bounds")
    if dry_run:
        out["apply_reason"] = "dry_run"
        return out
    if not rpo.gate_on():
        return _refuse("coupling_gate_off")
    if not regimes:
        return _refuse("no_regimes")
    if gate._primary_run_id(conn, sid) != str(out.get("base_run_id")):
        return _refuse("stale_base_run")
    resolver, tier = bcr._chosen_resolver(sid)
    sb = bcr._stored_baseline(sid) or {}
    out["base_end_date"] = _iso_date(sb.get("end_date"))
    if resolver is not None:
        # a tier probe is only comparable with the chosen-tier baseline
        base, src = bcr._chosen_baseline_sharpe(sid, tier), f"chosen:{tier}"
        if base is None:
            return _refuse("no_chosen_baseline")
    else:
        base, src = sb.get("sharpe"), "stored_total"
    if base is None:
        return _refuse("no_baseline")
    base = float(base)
    out["confirm_baseline"], out["confirm_baseline_source"] = base, src
    full_base = sb.get("sharpe")
    if resolver is not None and full_base is None:
        return _refuse("no_full_baseline")
    if window_hit is not None and window_hit(80 if resolver is not None else 60):
        return _refuse("window")
    _rollback(conn)        # end the read transaction before a long backtest

    runner = runner or bcr._run_candidate
    cconn, written, phase = None, [], "confirm_error"
    try:
        cconn, run_id, metrics = runner(sid, cmap, resolver=resolver)
        cs = float((metrics or {}).get("sharpe") or 0.0)
        n = int((metrics or {}).get("total_trades") or 0)
        out["confirm_sharpe"], out["confirm_n_trades"] = cs, n
        out["confirm_end_date"] = _run_end_date(cconn, run_id)
        if not (cs - base >= CONFIRM_MIN_DELTA and n >= CONFIRM_MIN_TRADES):
            cconn.rollback()
            _log(f"{sid}: confirm {base:.3f}->{cs:.3f} n={n} on {tier or 'full'} -> reject")
            return _refuse("confirm_not_better")
        if resolver is not None:
            cconn.rollback()
            cconn.close()
            cconn = None
            if window_hit is not None and window_hit(45):
                return _refuse("window")
            cconn, run_id, full = runner(sid, cmap)
            fs = (full or {}).get("sharpe")
            out["confirm_full_sharpe"] = fs
            out["confirm_full_baseline"] = float(full_base)
            out["confirm_end_date"] = _run_end_date(cconn, run_id)
            if fs is None or float(fs) < float(full_base):
                cconn.rollback()
                _log(f"{sid}: full canonical {float(full_base):.3f}->{fs} -> reject")
                return _refuse("full_run_worse")
        note = (f"mc exit search: stop x{cand['stop_scale']} target x{cand['target_scale']} "
                f"confirm {base:.3f}->{cs:.3f} on {tier or 'full'} n={n}")
        phase = "apply_failed"
        for rg in regimes:
            c = composed[rg]
            prior = existing.get(rg) or {}
            _set_scales(em, sid, rg,
                        c["stop_scale"] if c["stop_scale"] is not None
                        else (em.NULL_SENTINEL if prior.get("stop_scale") is not None else None),
                        c["target_scale"] if c["target_scale"] is not None
                        else (em.NULL_SENTINEL if prior.get("target_scale") is not None else None),
                        reason=note, bt_sharpe_before=base, bt_sharpe_after=cs, bt_n_trades=n)
            written.append(rg)
        with cconn.cursor() as cur:
            cur.execute("UPDATE strategy_backtest_runs SET notes=%s WHERE run_id=%s",
                        (note, run_id))
        cconn.commit()
    except Exception as e:  # noqa: BLE001 — nothing may stay half-applied
        msg = f"{type(e).__name__}: {e}"[:300]
        if cconn is not None:
            _rollback(cconn)
        for rg in written:
            prior = existing.get(rg) or {}
            try:
                _set_scales(em, sid, rg,
                            prior.get("stop_scale") if prior.get("stop_scale") is not None
                            else em.NULL_SENTINEL,
                            prior.get("target_scale") if prior.get("target_scale") is not None
                            else em.NULL_SENTINEL,
                            reason=f"mc exit search restore after failure: {msg}")
            except Exception as e2:  # noqa: BLE001
                out["reasons"].append(f"restore_failed {rg}: {type(e2).__name__}: {e2}"[:300])
        _log(f"{sid}: confirm/apply failed ({msg}); rolled back")
        return _refuse(f"{phase}: {msg}", decision="error")
    finally:
        if cconn is not None:
            try:
                cconn.close()
            except Exception:
                pass

    out.update({"applied": True, "decision": "applied", "new_run_id": str(run_id),
                "apply_reason": "confirm_better"})
    _log(f"{sid}: APPLIED {note} new run {run_id}")
    try:
        _rebuild_panel(sid)
    except Exception as e:  # noqa: BLE001
        out["reasons"].append(f"panel_rebuild_skipped: {e}"[:200])
    if resolver is not None:
        try:
            out["reassign_rc"] = _reassign(sid)
        except Exception as e:  # noqa: BLE001
            out["reasons"].append(f"reassign_skipped: {e}"[:200])
    return out


_SQL_SUPERSEDE = ("UPDATE strategy_mc_searches SET superseded = TRUE "
                  "WHERE strategy_id = %s AND stage = 'exit' AND NOT superseded")
_SQL_SUPERSEDE_STAGE = ("UPDATE strategy_mc_searches SET superseded = TRUE "
                        "WHERE strategy_id = %s AND stage = %s AND NOT superseded")
_SQL_INSERT = """INSERT INTO strategy_mc_searches
    (strategy_id, stage, base_run_id, grid, pbo, chosen, decision, new_run_id, reasons,
     superseded, applied)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id"""


def record(conn, result: dict, stage: str = STAGE, chosen: dict = None) -> int:
    """Supersede the strategy's older rows OF THIS STAGE (never DELETE) and
    append one. result['superseded'] = True (an attempt cut short by the
    environment, e.g. the compute window) is appended as evidence only and
    touches no other row, so the backlog still offers the strategy.
    chosen: the stage's own JSONB payload (default: the exit-search one)."""
    import psycopg2.extras
    from montecarlo.verdict import _jsonable
    if chosen is None:
        chosen = _exit_chosen(result)
    reasons = list(result.get("reasons") or [])
    if result.get("apply_reason"):
        reasons.append(f"apply:{result['apply_reason']}")
    cur = conn.cursor()
    try:
        superseded = bool(result.get("superseded"))
        if not superseded:
            if stage == STAGE:
                cur.execute(_SQL_SUPERSEDE, (result["strategy_id"],))
            else:
                cur.execute(_SQL_SUPERSEDE_STAGE, (result["strategy_id"], stage))
        cur.execute(_SQL_INSERT, (
            result["strategy_id"], stage, result.get("base_run_id"),
            psycopg2.extras.Json(_jsonable(result.get("grid") or [])), _fin(result.get("pbo")),
            psycopg2.extras.Json(_jsonable(chosen)), result.get("decision"),
            result.get("new_run_id"), psycopg2.extras.Json(_jsonable(reasons)),
            superseded, bool(result.get("applied"))))
        rid = int(cur.fetchone()[0])
        conn.commit()
        return rid
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


def _exit_chosen(result: dict) -> dict:
    cand = result.get("candidate") or {}
    return {
        "stop_scale": cand.get("stop_scale"), "target_scale": cand.get("target_scale"),
        "baseline_sharpe": result.get("baseline_sharpe"),
        "candidate_sharpe": result.get("candidate_sharpe"),
        "p_improve": result.get("p_improve"), "dsr": result.get("dsr"),
        "dsr_level": result.get("dsr_level"), "improve_sharpe": result.get("improve_sharpe"),
        "p_reality": result.get("p_reality"),
        "kernel_match": result.get("kernel_match"), "n_trades": result.get("n_trades"),
        "regimes": result.get("regimes"), "confirm_sharpe": result.get("confirm_sharpe"),
        "confirm_baseline": result.get("confirm_baseline"),
        "confirm_baseline_source": result.get("confirm_baseline_source"),
        "confirm_n_trades": result.get("confirm_n_trades"),
        "composed": result.get("composed"), "gap_fill": result.get("gap_fill"),
        "trade_set": result.get("trade_set"), "apply_reason": result.get("apply_reason"),
        "new_run_verdict": result.get("new_run_verdict"),
        "base_end_date": result.get("base_end_date"),
        "confirm_end_date": result.get("confirm_end_date"),
        "confirm_full_sharpe": result.get("confirm_full_sharpe"),
        "confirm_full_baseline": result.get("confirm_full_baseline"),
        "median_distances": result.get("median_distances"),
    }
