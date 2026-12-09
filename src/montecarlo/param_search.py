"""Stage 3 signal-parameter search: pure core (no DB, no backtests).

A strategy declares `PARAM_SPACE` (free parameters with bounds). The caller
backtests <= 16 variants (variant 0 = the defaults) and hands one daily
return series per variant to `select`, which applies the Stage 2 overfitting
gates (CSCV PBO, paired bootstrap vs the defaults, White reality check on
the candidate - defaults differences) to a parameter-plateau winner.
"""
from __future__ import annotations

import hashlib
import json
import math

import numpy as np
import pandas as pd

from backtest.risk_free import rf_daily_for
from montecarlo import nulls, stats as mcstats
from montecarlo.bootstrap import paired_bootstrap, series_sharpe
from montecarlo.exit_search import PBO_MAX, P_IMPROVE_MIN, P_REALITY_MAX, reality_check

MIN_VARIANTS = 6
MIN_VARIANT_TRADES = 30
APPLY_MIN_DELTA = 0.10
N_NEIGHBOURS = 2
_REDRAW_ROUNDS = 60


def _is_num(x) -> bool:
    return isinstance(x, (int, float, np.integer, np.floating)) and not isinstance(x, (bool, np.bool_))


def _is_int(x) -> bool:
    return isinstance(x, (int, np.integer)) and not isinstance(x, (bool, np.bool_))


def parse_space(strategy_cls) -> tuple:
    raw = getattr(strategy_cls, "PARAM_SPACE", None)
    if raw is None:
        return {}, ["no_param_space"]
    if not isinstance(raw, dict):
        return {}, ["not_a_dict"]
    defaults = strategy_cls().default_parameters()
    space, problems = {}, []
    for k, spec in raw.items():
        if k not in defaults:
            problems.append(f"unknown_key:{k}")
            continue
        d = defaults[k]
        if isinstance(spec, tuple):
            if len(spec) != 2 or not all(_is_num(x) for x in spec) or not spec[0] < spec[1]:
                problems.append(f"bad_bounds:{k}")
                continue
            lo, hi = spec
            if not _is_num(d) or not lo <= d <= hi:
                problems.append(f"default_outside:{k}")
            elif _is_int(lo) and _is_int(hi) and _is_int(d):
                space[k] = ("int", int(lo), int(hi))
            else:
                space[k] = ("float", float(lo), float(hi))
        elif isinstance(spec, list):
            if not spec:
                problems.append(f"empty_choices:{k}")
            elif _is_num(d) and any(isinstance(x, (bool, np.bool_)) for x in spec):
                problems.append(f"bad_choices:{k}")      # True == 1: never a numeric choice
            elif d not in spec:
                problems.append(f"default_outside:{k}")
            else:
                space[k] = ("choice", list(spec))
        else:
            problems.append(f"bad_bounds:{k}")
    return space, problems


def _py(x):
    if isinstance(x, (np.bool_, bool)):
        return bool(x)
    if isinstance(x, (np.integer,)):
        return int(x)
    if isinstance(x, (np.floating, float)):
        return float(f"{float(x):.12g}")
    if isinstance(x, dict):
        return {str(k): _py(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_py(v) for v in x]
    return x


def _canon(obj) -> str:
    return json.dumps(_py(obj), sort_keys=True, separators=(",", ":"))


def space_fingerprint(space: dict, defaults: dict) -> str:
    payload = {k: {"spec": list(space[k]), "default": defaults.get(k)} for k in sorted(space)}
    return hashlib.sha1(_canon(payload).encode()).hexdigest()


def variant_key(params: dict) -> str:
    return hashlib.sha1(_canon(params).encode()).hexdigest()


def _lhs(rng, n: int, d: int) -> np.ndarray:
    """(n, d) Latin hypercube on [0, 1): one point per stratum per dimension."""
    u = np.empty((n, d))
    for j in range(d):
        u[:, j] = (rng.permutation(n) + rng.random(n)) / n
    return u


def draw_variants(space: dict, defaults: dict, n: int, seed: int) -> list:
    keys = sorted(space)
    base = {k: defaults[k] for k in keys}
    out, seen = [base], {variant_key(base)}
    if n <= 1 or not keys:
        return out                      # the defaults only
    num = [k for k in keys if space[k][0] != "choice"]
    m = n - 1
    for rnd in range(_REDRAW_ROUNDS):
        rng = np.random.default_rng(seed + 1_000_003 * rnd)
        u = _lhs(rng, m, len(num)) if num else np.empty((m, 0))
        cols = {}
        for j, k in enumerate(num):
            kind, lo, hi = space[k]
            v = lo + u[:, j] * (hi - lo)
            if kind == "int":
                v = np.clip(np.rint(v), lo, hi)
                cols[k] = [int(x) for x in v]
            else:
                cols[k] = [float(min(max(x, lo), hi)) for x in v]
        for k in keys:
            if space[k][0] == "choice":
                ch = space[k][1]
                idx = np.tile(np.arange(len(ch)), m // len(ch) + 1)[:m]
                cols[k] = [ch[i] for i in rng.permutation(idx)]
        for i in range(m):
            p = {k: cols[k][i] for k in keys}
            kk = variant_key(p)
            if kk not in seen:
                seen.add(kk)
                out.append(p)
                if len(out) >= n:
                    return out
    return out


def build_matrix(series: list) -> dict:
    cols, usable = [], []
    for s in series:
        ok = (s is not None and int(s.get("n_trades") or 0) >= MIN_VARIANT_TRADES
              and len(s.get("dates") if s.get("dates") is not None else []) > 0)
        usable.append(ok)
        if ok:
            d = np.array([np.datetime64(pd.Timestamp(x).date(), "D") for x in s["dates"]],
                         dtype="datetime64[D]")
            cols.append((d, np.asarray(s["returns"], dtype=float)))
        else:
            cols.append(None)
    parts = [c[0] for c in cols if c is not None]
    U = np.unique(np.concatenate(parts)) if parts else np.array([], dtype="datetime64[D]")
    M = np.full((len(U), len(series)), np.nan)
    for j, c in enumerate(cols):
        if c is not None:
            M[np.searchsorted(U, c[0]), j] = c[1]
    return {"dates": U, "M": M}


def _fin(x):
    return float(x) if x is not None and math.isfinite(float(x)) else None


def _dist(a: dict, b: dict, space: dict) -> float:
    s = 0.0
    for k, spec in space.items():
        if spec[0] == "choice":
            s += 0.0 if a.get(k) == b.get(k) else 1.0
        else:
            span = float(spec[2] - spec[1])
            s += ((float(a[k]) - float(b[k])) / span) ** 2
    return math.sqrt(s)


def _space_from(variants: list) -> dict:
    """Infer per-key spec from the variants themselves (select gets no space):
    numeric -> bounds over the drawn values, otherwise choice."""
    space = {}
    for k in sorted(variants[0]):
        vals = [v[k] for v in variants]
        if all(_is_num(x) for x in vals):
            lo, hi = min(vals), max(vals)
            space[k] = ("float", float(lo), float(hi)) if hi > lo else ("choice", [lo])
        else:
            space[k] = ("choice", list(vals))
    return space


def select(variants: list, series: list, *, seed: int, n_bootstrap: int = 5000,
           n_reality: int = 2000, space: dict | None = None, baseline_idx: int = 0) -> dict:
    """baseline_idx: the column every candidate is judged against (0 = the
    coded defaults; a re-search passes the incumbent tuned set). Selection
    ties break toward it, the paired bootstrap and the reality-check
    differences are taken against it. The defaults (variant 0) are an
    ordinary candidate when baseline_idx != 0."""
    n = len(variants)
    bi = int(baseline_idx)
    out = {"decision": None, "reasons": [], "pbo": None, "p_improve": None, "p_reality": None,
           "candidate_idx": None, "candidate": None, "defaults_sharpe": None,
           "candidate_sharpe": None, "grid": [], "baseline_idx": bi, "baseline_sharpe": None}
    built = build_matrix(series)
    dates, M = built["dates"], built["M"]
    usable = np.array([bool(np.isfinite(M[:, j]).any()) for j in range(n)]) if n else np.array([], bool)
    ntr = [int((s or {}).get("n_trades") or 0) for s in series]
    sh = np.full(n, np.nan)
    rf = np.zeros(len(dates))
    if len(dates) and usable.any():
        rf = rf_daily_for(pd.DatetimeIndex(dates))
        sh = series_sharpe(M.T, np.broadcast_to(rf, M.T.shape))
    med = np.full(n, np.nan)
    score = np.full(n, np.nan)
    out["grid"] = [{"params": variants[i], "sharpe": _fin(sh[i]) if usable[i] else None,
                    "n_trades": ntr[i], "median_oos_rank": None, "score": None,
                    "usable": bool(usable[i])} for i in range(n)]

    def _fill_grid():
        for i in range(n):
            out["grid"][i]["median_oos_rank"] = _fin(med[i])
            out["grid"][i]["score"] = _fin(score[i])

    base_name = "defaults" if bi == 0 else "incumbent"
    if n == 0 or not 0 <= bi < n or not usable[bi]:
        out["decision"] = "insufficient"
        out["reasons"].append(f"{base_name}_unusable")
        _fill_grid()
        return out
    out["defaults_sharpe"] = _fin(sh[0]) if usable[0] else None
    out["baseline_sharpe"] = _fin(sh[bi])
    if int(usable.sum()) < MIN_VARIANTS:
        out["decision"] = "insufficient"
        out["reasons"].append("too_few_variants")
        _fill_grid()
        return out

    uidx = np.flatnonzero(usable)
    cv = mcstats.cscv_pbo(M[:, uidx], rf)
    out["pbo"] = _fin(cv["pbo"])
    if cv["n_splits"]:
        med[uidx] = np.median(cv["oos_rank"], axis=0)
    ok_rank = [i for i in uidx if np.isfinite(med[i])]
    if bi not in ok_rank:
        out["decision"] = "keep_defaults"
        out["reasons"].append("no_rankable_variant")
        _fill_grid()
        return out

    sp = space or _space_from(variants)
    for i in ok_rank:
        others = sorted((_dist(variants[i], variants[j], sp), j) for j in ok_rank if j != i)
        nb = [j for _, j in others[:N_NEIGHBOURS]]
        score[i] = float(np.mean([med[i]] + [med[j] for j in nb]))
    _fill_grid()

    cands = [i for i in ok_rank if i != bi]
    if not cands:
        out["decision"] = "insufficient"
        out["reasons"].append("too_few_variants")
        return out
    d0 = {i: _dist(variants[i], variants[bi], sp) for i in cands}
    c = min(cands, key=lambda i: (-round(score[i], 12), d0[i], i))
    if round(score[bi], 12) >= round(score[c], 12):
        out["decision"] = "keep_defaults"
        out["reasons"].append(f"{base_name}_are_best" if bi == 0 else f"{base_name}_is_best")
        return out

    out["candidate_idx"], out["candidate"] = int(c), variants[c]
    out["candidate_sharpe"] = _fin(sh[c])
    bs = paired_bootstrap(dates, M[:, c], dates, M[:, bi], n=n_bootstrap,
                          seed=nulls._subseed(seed, "param_improve"))
    out["p_improve"] = pi = _fin(bs.get("p_beat_bench"))
    rest = [j for j in uidx if j != bi]
    rc = reality_check(M[:, rest] - M[:, [bi]], rest.index(c), n=n_reality,
                       seed=nulls._subseed(seed, "param_reality"))
    out["p_reality"] = pr = _fin(rc["p_reality"])

    pbo = out["pbo"]
    if pbo is None or pbo >= PBO_MAX:
        out["reasons"].append(f"pbo={pbo}>={PBO_MAX}")
    if pi is None or pi < P_IMPROVE_MIN:
        out["reasons"].append(f"p_improve={pi}<{P_IMPROVE_MIN}")
    if pr is None or pr > P_REALITY_MAX:
        out["reasons"].append(f"reality_check p_reality={pr}>{P_REALITY_MAX}")
    out["decision"] = "keep_defaults" if out["reasons"] else "candidate"
    return out


# ── orchestration: plan → capped variant runs (resumable cache) → select ───
# The orchestrator's own connection never stays inside a transaction across
# the variant loop or the confirming backtest (rolled back after each read).
STAGE = "param"
ACTOR = "mc_param_search"
DEFAULT_EST_MINUTES = 15.0
VARIANT_TIMEOUT_S = 2700
VARIANT_MEMORY_MAX = "4500M"
WINDOW_LEAD_MIN = 50
CACHE_DIR_ENV = "OPENCLAW_MC_PARAM_CACHE_DIR"
CONFIRM_LOCK_TIMEOUT_MS = 30000
CONFIRM_REPRO_TOL = 0.05       # |confirm − candidate variant| engine Sharpe, same vintage
BASE_REPRO_TOL = 0.05          # |variant 0 − base primary run total_sharpe| (no tuned row)
_SQL_PRIMARY = ("SELECT run_id::text, total_sharpe, end_date, start_date, config_json "
                "FROM strategy_backtest_runs WHERE strategy_id = %s AND primary_window "
                "ORDER BY run_at DESC LIMIT 1")
_DURATION_KEYS = ("elapsed_s", "duration_s", "runtime_s")


class SearchInterrupted(Exception):
    """A guarded window or the deadline came up before an uncached variant."""

    def __init__(self, reason: str, done: int, series: list = None):
        super().__init__(f"{reason} after {done} variant(s)")
        self.reason, self.done = reason, done
        self.series = list(series or [])


def _log(msg: str) -> None:
    import sys
    print(f"[mc.param_search] {msg}", file=sys.stderr, flush=True)


def _repo_root():
    from pathlib import Path
    return Path(__file__).resolve().parents[2]


def default_cache_dir():
    import os
    from pathlib import Path
    return Path(os.environ.get(CACHE_DIR_ENV) or (_repo_root() / "data/cache/mc_param_search"))


CODE_FILES = ("src/backtest/unified_backtest.py", "scripts/mc_param_variant.py",
              "src/montecarlo/series.py")      # repo-relative; + the strategy file


def _content_sha(path) -> str:
    """sha1 of the file's bytes. Raises when the file cannot be read (never a
    constant fallback: a key that ignores the code would mix versions)."""
    with open(path, "rb") as fh:
        return hashlib.sha1(fh.read()).hexdigest()


def code_identity(strategy_id: str) -> dict:
    """{'strategy': sha1(strategy file bytes), '<CODE_FILES path>': sha1, …}:
    the CONTENT of every file that shapes a variant's series. Part of the
    variant cache key; independent of the repo HEAD, so commits elsewhere
    keep the partial cache and uncommitted edits change the key."""
    from backtest import unified_backtest as ub
    fp = ub.find_strategy_file(strategy_id)
    if not fp:
        raise FileNotFoundError(f"no implementation file for {strategy_id}")
    out = {"strategy": _content_sha(fp)}
    root = _repo_root()
    for rel in CODE_FILES:
        out[rel] = _content_sha(root / rel)
    return out


def cache_fingerprint(space_fp: str, identity: dict) -> str:
    if not identity:
        raise ValueError("cache_fingerprint needs a code identity")
    return hashlib.sha1(_canon({"space": space_fp, "code": identity}).encode()).hexdigest()


def _seed(strategy_id: str, space_fp: str) -> int:
    """Variant draw + selection seed: the same strategy and PARAM_SPACE give
    the same variants on every re-search (no fresh trial family per primary
    run)."""
    import zlib
    return zlib.crc32(f"{strategy_id}:{space_fp}".encode())


def _tuned_row(conn, strategy_id: str):
    """The strategy's tuned row (tuned_params.load_row) or None. Raises on a
    DB error: a search must not mistake an unreadable incumbent for none."""
    from strategies import tuned_params
    cur = conn.cursor()
    try:
        return tuned_params.load_row(cur, strategy_id)
    finally:
        try:
            cur.close()
        except Exception:
            pass


def _with_incumbent(variants: list, space: dict, defaults: dict, tuned: dict, n: int) -> tuple:
    """(variants, baseline_idx, incumbent|None). A non-empty tuned dict
    (restricted to the space keys, merged over the defaults) becomes variant
    1 — replacing a drawn slot, deduplicated — and the baseline; equal to the
    defaults ⇒ baseline 0."""
    if not tuned:
        return variants, 0, None
    base = {k: defaults[k] for k in sorted(space)}
    inc = {**base, **{k: tuned[k] for k in sorted(space) if k in tuned}}
    if variant_key(inc) == variant_key(base):
        return variants, 0, inc
    kk = variant_key(inc)
    rest = [v for v in variants[1:] if variant_key(v) != kk]
    return ([variants[0], inc] + rest)[:max(int(n), 2)], 1, inc


def _primary_run(conn, strategy_id: str):
    """{'run_id','total_sharpe','end_date','start_date','config'} or None."""
    cur = conn.cursor()
    try:
        cur.execute(_SQL_PRIMARY, (strategy_id,))
        row = cur.fetchone()
    finally:
        cur.close()
    if not row:
        return None
    cfg = row[4]
    if isinstance(cfg, str):
        try:
            cfg = json.loads(cfg)
        except ValueError:
            cfg = {}
    return {"run_id": str(row[0]), "total_sharpe": _fin(row[1]) if row[1] is not None else None,
            "end_date": _iso(row[2]), "start_date": _iso(row[3]),
            "config": dict(cfg or {}) if isinstance(cfg, dict) else {}}


def _iso(d):
    return None if d is None else str(pd.Timestamp(d).date())


def strategy_class(strategy_id: str):
    """The class exactly as the backtest loads it."""
    from backtest import unified_backtest as ub
    fp = ub.find_strategy_file(strategy_id)
    if not fp:
        raise FileNotFoundError(f"no implementation file for {strategy_id}")
    return ub.load_strategy_class(fp)


def _universe_cap(config: dict):
    """The base run's explicit cap; a filter_ref / declared binding is
    env- or module-driven and re-derives by itself (passing it as a cap
    would change how the universe is bound)."""
    src = str(config.get("universe_bound_source") or "")
    return config.get("universe_bound_tier") if src.startswith("cap") else None


def _est_minutes(config: dict) -> float:
    for k in _DURATION_KEYS:
        try:
            v = float(config.get(k))
        except (TypeError, ValueError):
            continue
        if math.isfinite(v) and v > 0:
            return max(v / 60.0, 1.0)
    return DEFAULT_EST_MINUTES


def eligible(conn, strategy_id: str) -> tuple:
    """(ok, reason): registry pending_approval/approved, not a benchmark
    sleeve, a primary run with total_sharpe > 0, enforced strategy-level MC
    verdict not 'fail', a non-empty PARAM_SPACE that parses cleanly."""
    from montecarlo import gate
    try:
        status, sleeve = gate._registry(conn, strategy_id)
        if status not in ("pending_approval", "approved"):
            return False, f"registry status={status}"
        if sleeve:
            return False, "benchmark sleeve"
        pr = _primary_run(conn, strategy_id)
        if pr is None:
            return False, "no primary run"
        if pr["total_sharpe"] is None or pr["total_sharpe"] <= 0:
            return False, f"primary run total_sharpe={pr['total_sharpe']}"
        v = gate.strategy_verdict(conn, strategy_id, enforced_only=True)
        if v == "fail":
            return False, "mc verdict=fail"
    finally:
        _rollback(conn)
    try:
        space, problems = parse_space(strategy_class(strategy_id))
    except Exception as e:  # noqa: BLE001
        return False, f"strategy class: {type(e).__name__}: {e}"[:200]
    if problems:
        return False, problems[0]
    if not space:
        return False, "empty_param_space"
    return True, "ok"


def plan(conn, strategy_id: str, *, n_variants: int, budget_mins: int) -> dict:
    try:
        pr = _primary_run(conn, strategy_id)
        row = _tuned_row(conn, strategy_id) if pr is not None else None
    finally:
        _rollback(conn)
    if pr is None:
        raise ValueError(f"{strategy_id}: no primary run")
    tuned = dict((row or {}).get("params") or {})
    cls = strategy_class(strategy_id)
    space, problems = parse_space(cls)
    if problems:
        raise ValueError(f"{strategy_id}: PARAM_SPACE problem {problems[0]}")
    defaults = cls().default_parameters()
    est = _est_minutes(pr["config"])
    ident = code_identity(strategy_id)
    sfp = space_fingerprint(space, defaults)
    n = int(min(int(n_variants), math.floor(float(budget_mins) / est)))
    out = {"strategy_id": strategy_id, "base_run_id": pr["run_id"], "space": space,
           "defaults": {k: defaults[k] for k in sorted(space)}, "variants": [],
           "universe_cap": _universe_cap(pr["config"]), "end_date": pr["end_date"],
           "start_date": pr["start_date"], "est_minutes_per_run": est,
           "fingerprint": sfp, "cache_fingerprint": cache_fingerprint(sfp, ident),
           "code_identity": ident, "n_planned": n, "budget_mins": budget_mins,
           "base_total_sharpe": pr["total_sharpe"],
           "baseline": "incumbent" if tuned else "defaults", "baseline_idx": 0,
           "incumbent": None, "tuned_row": row,
           "decision": None, "reasons": []}
    if n < MIN_VARIANTS:
        out["decision"] = "insufficient_budget"
        out["reasons"].append(f"n={n}<{MIN_VARIANTS} (budget {budget_mins} min / "
                              f"{est:g} min per run)")
        return out
    drawn = draw_variants(space, defaults, n, _seed(strategy_id, sfp))
    out["variants"], out["baseline_idx"], out["incumbent"] = _with_incumbent(
        drawn, space, defaults, tuned, n)
    return out


def cache_path(plan: dict, params: dict, cache_dir):
    from pathlib import Path
    return (Path(cache_dir) / plan["strategy_id"] / str(plan["base_run_id"])
            / plan["cache_fingerprint"] / f"{variant_key(params)}.npz")


def load_cached(path, params: dict):
    """The series dict of a cached variant, or None (absent / unreadable /
    written for different parameters / written before engine_sharpe,
    parity_ok and status were stored)."""
    import os
    if not os.path.exists(path):
        return None
    try:
        with np.load(path, allow_pickle=False) as z:
            if str(z["params_json"]) != _canon(params):
                return None
            if not all(k in z.files for k in ("engine_sharpe", "parity_ok", "status")):
                return None
            sh, esh = float(z["sharpe"]), float(z["engine_sharpe"])
            par = str(z["parity_ok"])
            return {"dates": z["dates"].astype("datetime64[D]"),
                    "returns": np.asarray(z["returns"], dtype=float),
                    "n_trades": int(z["n_trades"]),
                    "sharpe": sh if math.isfinite(sh) else None,
                    "engine_sharpe": esh if math.isfinite(esh) else None,
                    "parity_ok": {"true": True, "false": False}.get(par),
                    "status": str(z["status"]) or None,
                    "elapsed_s": float(z["elapsed_s"])}
    except Exception as e:  # noqa: BLE001
        _log(f"cache {path} unreadable ({type(e).__name__}: {e}); re-running")
        return None


_SCOPE_OK = None


def _scope_props(memory_max: str = None) -> list:
    """The -p properties of a variant scope. OOMScoreAdjust is NOT a scope
    property (systemd rejects it: 'Unknown assignment'); the worker sets its
    own oom_score_adj (scripts/mc_param_variant.py)."""
    return ["-p", f"MemoryMax={memory_max or VARIANT_MEMORY_MAX}"]


def _scope_available() -> bool:
    """uid 0 and a transient scope with the variant's own properties works
    (probed once)."""
    global _SCOPE_OK
    if _SCOPE_OK is None:
        import os
        import subprocess
        ok = False
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            try:
                ok = subprocess.run(["systemd-run", "--scope", "--quiet"] + _scope_props("64M")
                                    + ["/bin/true"], capture_output=True, timeout=30).returncode == 0
            except Exception:
                ok = False
        _SCOPE_OK = ok
    return _SCOPE_OK


# ── box-level backtest exclusivity (2 cores / 8 GB, no swap) ───────────────
BUSY_WAIT_S = 600
BUSY_POLL_S = 30
BUSY_SCRIPTS = ("unified_backtest", "mc_param_variant", "rebacktest_runner",
                "refresh_backtests_resumable")
_INTERPRETERS = ("python", "node")


def _sleep(s: float) -> None:
    import time
    time.sleep(s)


def _script_of(argv: list):
    """The script / module an interpreter process runs (python X.py, python -m
    a.b, node X.js), stem only; None for anything else (grep, pytest, …)."""
    import os
    if not argv:
        return None
    if not os.path.basename(argv[0]).startswith(_INTERPRETERS):
        return None
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == "-m" and i + 1 < len(argv):
            return argv[i + 1].rsplit(".", 1)[-1]
        if tok.startswith("-"):
            i += 1
            continue
        base = os.path.basename(tok)
        for ext in (".py", ".js"):
            if base.endswith(ext):
                base = base[: -len(ext)]
        return base
    return None


def _proc_table() -> dict:
    """{pid: (ppid, argv)} from /proc (unreadable entries skipped)."""
    import os
    out = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/cmdline", "rb") as fh:
                argv = [a.decode(errors="replace") for a in fh.read().split(b"\0") if a]
            with open(f"/proc/{d}/stat") as fh:
                ppid = int(fh.read().rsplit(")", 1)[1].split()[1])
        except Exception:
            continue
        out[int(d)] = (ppid, argv)
    return out


def _busy_pids(table: dict = None, me: int = None) -> list:
    """pids of other backtest processes on the box (own pid and own
    descendants excluded)."""
    import os
    table = _proc_table() if table is None else table
    me = os.getpid() if me is None else me
    mine = {me}
    grew = True
    while grew:
        grew = False
        for pid, (ppid, _) in table.items():
            if ppid in mine and pid not in mine:
                mine.add(pid)
                grew = True
    return sorted(pid for pid, (_, argv) in table.items()
                  if pid not in mine and _script_of(argv) in BUSY_SCRIPTS)


def wait_until_idle(wait_s: float = None, poll_s: float = None) -> list:
    """[] once no other backtest runs; polls every poll_s for up to wait_s,
    then returns the still-busy pids."""
    wait_s = BUSY_WAIT_S if wait_s is None else wait_s
    poll_s = BUSY_POLL_S if poll_s is None else poll_s
    waited = 0.0
    while True:
        busy = _busy_pids()
        if not busy or waited >= wait_s:
            if busy:
                _log(f"another backtest is running (pids {busy[:5]}) after {waited:.0f}s")
            return busy
        _sleep(poll_s)
        waited += poll_s


def variant_cmd(plan: dict, params: dict, out_path, *, scope: bool) -> tuple:
    """(argv, env, cwd) of one capped worker run."""
    import os
    import sys
    root = _repo_root()
    argv = [sys.executable, str(root / "scripts" / "mc_param_variant.py"),
            "--strategy", plan["strategy_id"], "--params", _canon(params),
            "--out", str(out_path)]
    if plan.get("universe_cap"):
        argv += ["--universe-cap", str(plan["universe_cap"])]
    if plan.get("end_date"):
        argv += ["--end-date", str(plan["end_date"])]
    if plan.get("start_date"):
        argv += ["--start-date", str(plan["start_date"])]
    argv = ["nice", "-n", "19"] + argv
    if scope:
        argv = ["systemd-run", "--scope", "--quiet"] + _scope_props() + argv
    env = {**os.environ, "PYTHONPATH": "src", "PYTHONHASHSEED": "0",
           "NUMEXPR_MAX_THREADS": "1", "OPENCLAW_MC_ON_PRIMARY_RUN": "0",
           "OPENCLAW_BT_TEARSHEET": "0"}
    return argv, env, str(root)


def default_runner(plan: dict, params: dict, out_path, *, timeout_s: int = VARIANT_TIMEOUT_S) -> bool:
    """Spawn the worker in its own process group; kill the whole group on timeout."""
    import os
    import signal
    import subprocess
    argv, env, cwd = variant_cmd(plan, params, out_path, scope=_scope_available())
    p = subprocess.Popen(argv, env=env, cwd=cwd, start_new_session=True)

    def _kill_group():
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except Exception:
            pass

    prev = None
    try:
        def _on_term(signum, frame):
            _kill_group()
            signal.signal(signal.SIGTERM, prev if prev is not None else signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGTERM)
        prev = signal.signal(signal.SIGTERM, _on_term)
    except (ValueError, OSError):        # not the main thread: no handler, finally still kills
        prev = None
    try:
        try:
            rc = p.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _kill_group()
            p.wait()
            _log(f"{plan['strategy_id']}: variant timed out after {timeout_s}s (group killed)")
            return False
        return rc == 0
    finally:
        _kill_group()                     # any exit path: no orphaned worker / grandchild
        if p.poll() is None:
            try:
                p.wait(timeout=30)
            except Exception:
                pass
        if prev is not None:
            try:
                signal.signal(signal.SIGTERM, prev)
            except (ValueError, OSError):
                pass


MAX_VARIANT_ATTEMPTS = 2


def _fail_marker(path):
    from pathlib import Path
    path = Path(path)
    return path.with_name(path.name[:-len(".npz")] + ".fail.json")


def _read_json(path) -> dict:
    try:
        with open(path) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_json(path, obj: dict) -> None:
    import os
    from pathlib import Path
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    with open(tmp, "w") as fh:
        json.dump(obj, fh, sort_keys=True)
    os.replace(tmp, path)


def _reestimate(plan: dict, s, done: int) -> None:
    """After variant 0: est_minutes_per_run from its own elapsed_s and the
    planned list re-trimmed to the budget (order kept; never below what is
    finished, nor below the baseline)."""
    if s is None or not plan.get("budget_mins"):
        return
    try:
        el = float(s.get("elapsed_s"))
    except (TypeError, ValueError):
        return
    if not math.isfinite(el) or el <= 0:
        return
    est = max(el / 60.0, 1.0)
    n = int(math.floor(float(plan["budget_mins"]) / est))
    keep = max(done, int(plan.get("baseline_idx") or 0) + 1, min(len(plan["variants"]), n))
    old_est = plan.get("est_minutes_per_run")
    plan["est_minutes_per_run"] = est
    if keep < len(plan["variants"]):
        plan["n_planned"] = keep
        _log(f"{plan['strategy_id']}: variant 0 took {est:.1f} min (plan {old_est} min) — "
             f"trimming {len(plan['variants'])} -> {keep} variants for the "
             f"{plan['budget_mins']}-min budget")
        plan["variants"] = list(plan["variants"][:keep])
        plan["retrimmed"] = True


def run_variants(plan: dict, *, cache_dir, runner=None, window_hit=None, deadline=None) -> list:
    """One series dict (or None) per plan variant, serially. Cached variants
    are loaded. Before each uncached variant: window_hit(WINDOW_LEAD_MIN) ⇒
    SearchInterrupted('window'); less than one est_minutes_per_run left
    before `deadline` (time.monotonic() seconds) ⇒ SearchInterrupted
    ('deadline'); another backtest keeping the box busy ⇒
    SearchInterrupted('backtest_busy'). Each carries the finished series;
    finished variants stay cached for the retry. After variant 0 the
    estimate is re-derived from its elapsed_s and plan['variants'] re-trimmed
    (MUTATES the plan). A variant that failed MAX_VARIANT_ATTEMPTS times
    (`<key>.fail.json`) is not run again (None = excluded column)."""
    import os
    import time
    runner = runner or default_runner
    out = []
    i = 0
    while i < len(plan["variants"]):
        params = plan["variants"][i]
        est_s = float(plan.get("est_minutes_per_run") or DEFAULT_EST_MINUTES) * 60.0
        path = cache_path(plan, params, cache_dir)
        s = load_cached(path, params)
        if s is None:
            marker = _fail_marker(path)
            attempts = int(_read_json(marker).get("attempts") or 0)
            if attempts >= MAX_VARIANT_ATTEMPTS:
                _log(f"{plan['strategy_id']}: variant {i} failed {attempts}x before; excluded "
                     f"{_canon(params)}")
            else:
                if wait_until_idle():                # first: the wait must not eat the window lead
                    raise SearchInterrupted("backtest_busy", i, out)
                if window_hit is not None and window_hit(WINDOW_LEAD_MIN):
                    raise SearchInterrupted("window", i, out)
                if deadline is not None and deadline - time.monotonic() < est_s:
                    raise SearchInterrupted("deadline", i, out)
                path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    ok = runner(plan, params, path, timeout_s=VARIANT_TIMEOUT_S)
                except Exception as e:  # noqa: BLE001
                    _log(f"{plan['strategy_id']}: variant {i} runner raised "
                         f"({type(e).__name__}: {e})")
                    ok = False
                s = load_cached(path, params) if ok else None
                if s is None:
                    _log(f"{plan['strategy_id']}: variant {i} failed {_canon(params)}")
                    try:
                        _write_json(marker, {"attempts": attempts + 1, "params": _py(params)})
                    except Exception as e:  # noqa: BLE001
                        _log(f"failure marker not written ({e})")
                elif attempts:
                    try:
                        os.unlink(marker)
                    except OSError:
                        pass
        out.append(s)
        if i == 0:
            _reestimate(plan, s, len(out))
        i += 1
    return out


def _truncations_path(plan: dict, cache_dir):
    return cache_path(plan, {}, cache_dir).parent / "truncations.json"


def _representative(s) -> bool:
    """The rebuilt series stands for the engine run: parity not failed and
    the row is not unsupported."""
    return s is not None and s.get("parity_ok") is not False and s.get("status") != "unsupported"


def _usable(s) -> bool:
    return s is not None and int(s.get("n_trades") or 0) >= MIN_VARIANT_TRADES


def search_strategy(conn, strategy_id: str, *, cfg: dict, runner=None, window_hit=None) -> dict:
    """eligible → plan → run_variants → select. A window hit is returned as
    decision 'interrupted' with superseded=True (never raised). The wall
    clock is capped at cfg['deadline'] (time.monotonic()) or start +
    budget_mins·60: a truncated search selects on what finished when ≥
    MIN_VARIANTS usable variants exist (reason budget_truncated), else
    'insufficient_budget'."""
    import time
    t0 = time.monotonic()
    cfg = cfg or {}
    budget_mins = int(cfg.get("budget_mins") or 300)
    deadline = cfg.get("deadline")
    if deadline is None:
        deadline = t0 + budget_mins * 60.0
    base = {"strategy_id": strategy_id, "base_run_id": None, "n_variants": 0, "n_usable": 0,
            "fingerprint": None, "candidate": None, "grid": [], "pbo": None, "reasons": []}

    def _done(res):
        res["elapsed_s"] = round(time.monotonic() - t0, 1)
        return res

    ok, why = eligible(conn, strategy_id)
    if not ok:
        return _done({**base, "decision": "ineligible", "reasons": [why]})
    p = plan(conn, strategy_id, n_variants=int(cfg.get("n_variants") or 16),
             budget_mins=budget_mins)
    meta = {"base_run_id": p["base_run_id"], "fingerprint": p["fingerprint"],
            "cache_fingerprint": p.get("cache_fingerprint"),
            "code_identity": p.get("code_identity"),
            "n_variants": len(p["variants"]), "universe_cap": p["universe_cap"],
            "end_date": p["end_date"], "start_date": p["start_date"],
            "defaults": p["defaults"], "space": {k: list(v) for k, v in p["space"].items()},
            "est_minutes_per_run": p["est_minutes_per_run"],
            "baseline": p.get("baseline", "defaults"), "baseline_idx": p.get("baseline_idx", 0),
            "incumbent": p.get("incumbent"), "base_total_sharpe": p.get("base_total_sharpe")}
    if p["decision"]:
        return _done({**base, **meta, "decision": p["decision"], "reasons": list(p["reasons"])})
    extra = []
    cdir = cfg.get("cache_dir") or default_cache_dir()
    try:
        series = run_variants(p, cache_dir=cdir,
                              runner=runner, window_hit=window_hit, deadline=deadline)
        variants = p["variants"]
    except SearchInterrupted as e:
        variants = p["variants"]
        if e.reason in ("window", "backtest_busy"):
            return _done({**base, **meta, "decision": "interrupted", "superseded": True,
                          "reasons": [f"interrupted:{e.reason} after {e.done} variant(s)"]})
        series, variants = e.series, variants[:e.done]
        n_ok = sum(1 for x in series if _usable(x) and _representative(x))
        if n_ok < MIN_VARIANTS:
            why = (f"budget_truncated after {e.done} variant(s): "
                   f"{n_ok} usable < {MIN_VARIANTS}")
            tpath = _truncations_path(p, cdir)
            n_trunc = int(_read_json(tpath).get("count") or 0) + 1
            try:
                _write_json(tpath, {"count": n_trunc})
            except Exception as e2:  # noqa: BLE001
                _log(f"truncation marker not written ({e2})")
            if n_trunc >= 2:
                # terminal: the same cache dir was cut short twice — a live row,
                # the backlog no longer retries this primary run
                return _done({**base, **meta, "decision": "insufficient",
                              "n_variants": len(variants), "n_usable": n_ok,
                              "reasons": [why, "budget_exhausted_twice"]})
            # superseded: the finished variants are cached, the backlog retries
            # (only the PLAN-stage insufficient_budget is a live row)
            return _done({**base, **meta, "decision": "insufficient_budget",
                          "superseded": True,
                          "n_variants": len(variants), "n_usable": n_ok,
                          "reasons": [why]})
        extra.append(f"budget_truncated after {e.done} of {len(p['variants'])} variant(s)")
    meta["n_variants"] = len(variants)
    meta["est_minutes_per_run"] = p["est_minutes_per_run"]
    if p.get("retrimmed") and len(variants) < MIN_VARIANTS:
        return _done({**base, **meta, "decision": "insufficient_budget",
                      "reasons": extra + [f"re-estimated after variant 0: n={len(variants)}<"
                                          f"{MIN_VARIANTS} (budget {p.get('budget_mins')} min / "
                                          f"{p['est_minutes_per_run']:.1f} min per run)"]})
    eng = [None if x is None else x.get("engine_sharpe") for x in series]
    meta["variant_sharpes_engine"] = eng
    meta["variant_sharpes_rebuilt"] = [None if x is None else x.get("sharpe") for x in series]
    meta["defaults_engine_sharpe"] = eng[0] if eng else None
    bi = int(meta["baseline_idx"])
    bname = "defaults" if bi == 0 else "incumbent"
    sb = series[bi] if bi < len(series) else None
    meta["baseline_engine_sharpe"] = eng[bi] if bi < len(eng) else None
    if sb is not None and not _representative(sb):
        return _done({**base, **meta, "decision": "insufficient",
                      "reasons": extra + [f"series_unrepresentative parity_ok="
                                          f"{sb.get('parity_ok')} "
                                          f"status={sb.get('status')}"]})
    if sb is not None and meta["baseline_engine_sharpe"] is None:
        return _done({**base, **meta, "decision": "insufficient",
                      "reasons": extra + [f"no_{bname}_engine_sharpe"]})
    # no tuned row: variant 0 must reproduce the base primary run (same data /
    # env vintage), else the search compares against a different world
    bts, d0e = _fin_or_none(meta.get("base_total_sharpe")), _fin_or_none(meta["defaults_engine_sharpe"])
    if meta["baseline"] == "defaults" and series and series[0] is not None:
        if bts is None or d0e is None or abs(d0e - bts) > BASE_REPRO_TOL:
            return _done({**base, **meta, "decision": "insufficient",
                          "reasons": extra + [f"base_not_reproduced variant0={d0e} "
                                              f"base_run={bts} tol={BASE_REPRO_TOL}"]})
    excluded = [i for i, x in enumerate(series)
                if i != bi and x is not None and not _representative(x)]
    if excluded:
        extra.append(f"excluded_unrepresentative={excluded}")
    cols = [None if i in excluded else x for i, x in enumerate(series)]
    res = select(variants, cols, seed=_seed(strategy_id, p["fingerprint"]),
                 n_bootstrap=int(cfg.get("n_bootstrap") or 5000),
                 n_reality=int(cfg.get("n_reality") or 2000), space=p["space"],
                 baseline_idx=bi if bi < len(variants) else 0)
    res["reasons"] = extra + list(res.get("reasons") or [])
    res = {**base, **res, **meta}
    ci = res.get("candidate_idx")
    res["candidate_engine_sharpe"] = eng[ci] if ci is not None and ci < len(eng) else None
    res["n_usable"] = int(sum(1 for g in res.get("grid") or [] if g.get("usable")))
    return _done(res)


def _fin_or_none(x):
    """float(x) when finite, else None (None / NaN / inf / unparsable)."""
    try:
        return _fin(x)
    except (TypeError, ValueError):
        return None


def _rollback(conn) -> None:
    try:
        conn.rollback()
    except Exception:
        pass


def _confirm_backtest(strategy_id: str, *, strategy_params: dict, universe_cap=None,
                      end_date=None, start_date=None):
    """Deferred-commit run on its own connection -> (conn, run_id, metrics);
    the caller commits or rolls back, then closes. On failure the connection
    is cleaned up here and the error propagates."""
    import os
    import psycopg2
    from backtest import unified_backtest as ub
    c = psycopg2.connect(os.environ["POSTGRES_URI"],
                         options=f"-c lock_timeout={CONFIRM_LOCK_TIMEOUT_MS}")
    kw = {"start_date": str(start_date)} if start_date else {}
    try:
        run_id, metrics = ub.run_backtest(
            strategy_id, conn=c, commit=False, return_metrics=True,
            strategy_params=dict(strategy_params), universe_cap=universe_cap,
            end_date=end_date, generate_tearsheet=False, **kw)
    except Exception:
        try:
            c.rollback()
        finally:
            c.close()
        raise
    return c, run_id, metrics


def _registry_status_for_share(c, sid: str):
    """Registry status read on the apply connection with a FOR SHARE row lock
    (a concurrent approve/demote waits for our commit / rollback)."""
    cur = c.cursor()
    try:
        cur.execute("SELECT status FROM strategy_registry WHERE id = %s FOR SHARE", (sid,))
        row = cur.fetchone()
    finally:
        cur.close()
    return None if not row else row[0]


def _other_primary_on(c, sid: str, run_id) -> list:
    """Rows of the strategy other than the new run still primary in the apply
    transaction (run_backtest demoted every row it saw; one here was
    committed after that UPDATE)."""
    cur = c.cursor()
    try:
        cur.execute("SELECT run_id::text FROM strategy_backtest_runs WHERE strategy_id = %s "
                    "AND primary_window AND run_id <> %s", (sid, run_id))
        return [r[0] for r in (cur.fetchall() or [])]
    finally:
        cur.close()


def confirm_and_apply(conn, result: dict, *, dry_run: bool, allow_live: bool, backtest=None,
                      window_hit=None, actor: str = None) -> dict:
    """Candidate only. ONE deferred-commit confirming run with the candidate
    parameters (same universe cap / end date as the variants). Every Sharpe
    compared here is the ENGINE's (run_backtest metrics) of the same data
    vintage: the confirm must reproduce the candidate variant (|Δ| ≤
    CONFIRM_REPRO_TOL, else confirm_not_reproducible) and beat variant 0 by
    ≥ APPLY_MIN_DELTA on ≥ MIN_VARIANT_TRADES trades ⇒ the tuned row is
    written on the SAME connection and committed with the new primary run
    (atomic). Reject / exception ⇒ rollback, nothing written. The new run
    keeps the base run's start / end date by design (base_end_date in its
    notes). Right before the write, on the apply connection: registry status
    re-read FOR SHARE (approved without allow_live ⇒ stays `candidate`,
    live_requires_explicit) and the base run re-checked as the committed
    primary (else stale_base_run). A budget-truncated selection is never
    applied (`candidate`, truncated_review_only). actor ⇒ set_by / audit
    `mc_param_search:<actor>`."""
    from montecarlo import exit_search as es
    from montecarlo import gate
    from strategies import tuned_params

    out = dict(result)
    out["reasons"] = list(out.get("reasons") or [])
    out.update({"applied": False, "new_run_id": None, "confirm_sharpe": None,
                "confirm_vs_variant_delta": None, "apply_reason": None,
                "base_end_date": out.get("end_date")})
    if out.get("decision") != "candidate":
        out["apply_reason"] = "not_candidate"
        return out
    sid, cand = out["strategy_id"], dict(out["candidate"])
    if any("budget_truncated" in str(r) for r in out["reasons"]):
        out["apply_reason"] = "truncated_review_only"     # stays a candidate (operator review)
        return out
    who = f"{ACTOR}:{actor}" if actor else ACTOR

    def _refuse(reason, decision="confirm_rejected"):
        out["decision"], out["apply_reason"] = decision, reason
        _log(f"{sid}: not applied ({reason})")
        return out

    try:
        status, _ = gate._registry(conn, sid)
        primary = gate._primary_run_id(conn, sid)
    finally:
        _rollback(conn)
    out["registry_status"] = status
    if status == "approved" and not allow_live:
        out["apply_reason"] = "live_requires_explicit"
        return out
    if dry_run:
        out["apply_reason"] = "dry_run"
        return out
    if primary != str(out.get("base_run_id")):
        return _refuse("stale_base_run")
    if wait_until_idle():                        # before the window check (lead kept)
        out["superseded"] = True
        return _refuse("backtest_busy", decision="interrupted")
    if window_hit is not None and window_hit(WINDOW_LEAD_MIN):
        out["superseded"] = True
        return _refuse("window", decision="interrupted")
    bkey = "baseline_engine_sharpe" if "baseline_engine_sharpe" in out else "defaults_engine_sharpe"
    bname = out.get("baseline") or "defaults"
    base, cand_eng = _fin_or_none(out.get(bkey)), \
        _fin_or_none(out.get("candidate_engine_sharpe"))
    if base is None:
        return _refuse(f"no_{bname}_engine_sharpe")
    if cand_eng is None:
        return _refuse("no_candidate_engine_sharpe")
    base, cand_eng = float(base), float(cand_eng)

    reverted = bool(out.get("baseline_idx")) and out.get("candidate_idx") == 0
    out["reverted_to_defaults"] = reverted
    backtest = backtest or _confirm_backtest
    c, run_id = None, None
    try:
        c, run_id, metrics = backtest(sid, strategy_params={} if reverted else cand,
                                      universe_cap=out.get("universe_cap"),
                                      end_date=out.get("end_date"),
                                      start_date=out.get("start_date"))
        cs = _fin_or_none((metrics or {}).get("sharpe"))
        n = int((metrics or {}).get("total_trades") or 0)
        out["confirm_sharpe"], out["confirm_n_trades"] = cs, n
        if cs is None:
            c.rollback()
            return _refuse("no_confirm_sharpe")
        out["confirm_vs_variant_delta"] = dv = cs - cand_eng
        if abs(dv) > CONFIRM_REPRO_TOL:
            c.rollback()
            _log(f"{sid}: confirm {cs:.3f} vs candidate variant {cand_eng:.3f} -> not reproducible")
            return _refuse("confirm_not_reproducible")
        if not (cs - base >= APPLY_MIN_DELTA and n >= MIN_VARIANT_TRADES):
            c.rollback()
            _log(f"{sid}: confirm {bname} {base:.3f}->{cs} n={n} -> reject")
            return _refuse("confirm_not_better")
        note = (f"mc param search: {'defaults (row emptied)' if reverted else _canon(cand)} "
                f"confirm {bname} {base:.3f}->{cs:.3f} n={n} "
                f"(base run {out.get('base_run_id')}, base_end_date {out.get('base_end_date')})")
        n_tr = int(out.get("n_variants") or 0) or None
        # races since the search: re-read right before the write, on c
        st_now = _registry_status_for_share(c, sid)
        out["registry_status"] = st_now
        if st_now == "approved" and not allow_live:
            c.rollback()
            out["apply_reason"] = "live_requires_explicit"      # decision stays candidate
            _log(f"{sid}: approved since the search; not applied (live_requires_explicit)")
            return out
        try:
            primary_now = gate._primary_run_id(conn, sid)
        finally:
            _rollback(conn)
        others = _other_primary_on(c, sid, run_id)
        if primary_now != str(out.get("base_run_id")) or others:
            c.rollback()
            return _refuse("stale_base_run")
        cur = c.cursor()
        try:
            prior = tuned_params.set_params(cur, sid, None if reverted else cand, actor=who,
                                            reason=note, base_run_id=out.get("base_run_id"),
                                            run_id=run_id, n_trials=n_tr,
                                            code_sha=(out.get("code_identity") or {}).get("strategy"),
                                            space_fingerprint=out.get("fingerprint"))
            cur.execute("UPDATE strategy_backtest_runs SET notes=%s WHERE run_id=%s",
                        (note, run_id))
        finally:
            cur.close()
        c.commit()
        out["params_before"] = (prior or {}).get("before")
    except Exception as e:  # noqa: BLE001 — nothing may stay half-applied
        msg = f"{type(e).__name__}: {e}"[:300]
        if c is not None:
            _rollback(c)
        _log(f"{sid}: confirm/apply failed ({msg}); rolled back")
        return _refuse(f"confirm_error: {msg}", decision="error")
    finally:
        if c is not None:
            try:
                c.close()
            except Exception:
                pass

    out.update({"applied": True, "decision": "applied", "new_run_id": str(run_id),
                "apply_reason": "confirm_better", "actor": who})
    _log(f"{sid}: APPLIED {note} new run {run_id} by {who}")
    _after_commit(sid, out)
    return out


def _after_commit(sid: str, out: dict) -> None:
    """Panel rebuild + reassign of the chosen tier after a committed apply /
    revert (best-effort; failures are noted in reasons)."""
    from execution import backtest_coupled_recs as bcr
    from montecarlo import exit_search as es
    try:
        es._rebuild_panel(sid)
    except Exception as e:  # noqa: BLE001
        out["reasons"].append(f"panel_rebuild_skipped: {e}"[:200])
    try:
        resolver, _tier = bcr._chosen_resolver(sid)
        if resolver is not None:
            out["reassign_rc"] = es._reassign(sid)
    except Exception as e:  # noqa: BLE001
        out["reasons"].append(f"reassign_skipped: {e}"[:200])


def revert(conn, strategy_id: str, *, actor: str, backtest=None, window_hit=None) -> dict:
    """Operator revert to the coded defaults: ONE deferred-commit backtest
    with strategy_params={} (config_json identical to a defaults run) on its
    own connection; on success the tuned row is emptied (set_params None,
    reason 'revert', n_trials kept) and committed in the SAME transaction as
    the new primary run. No (or an empty) tuned row ⇒ decision
    'no_tuned_row', nothing run."""
    from strategies import tuned_params
    sid = strategy_id
    out = {"strategy_id": sid, "decision": None, "reasons": [], "applied": False,
           "new_run_id": None, "candidate": None, "params_before": None,
           "reverted_to_defaults": True, "actor": actor}
    if not actor:
        raise ValueError("revert requires an actor")
    cur = conn.cursor()
    try:
        row = tuned_params.load_row(cur, sid)
        pr = _primary_run(conn, sid)
    finally:
        try:
            cur.close()
        except Exception:
            pass
        _rollback(conn)
    if not row or not row.get("params"):
        out["decision"] = "no_tuned_row"
        return out
    out["params_before"] = dict(row["params"])
    if pr is None:
        out["decision"] = "error"
        out["reasons"].append("no primary run")
        out["superseded"] = True
        return out
    out.update({"base_run_id": pr["run_id"], "universe_cap": _universe_cap(pr["config"]),
                "end_date": pr["end_date"], "start_date": pr["start_date"],
                "base_end_date": pr["end_date"]})
    if wait_until_idle():                        # before the window check (lead kept)
        out.update(decision="interrupted", superseded=True, apply_reason="backtest_busy")
        out["reasons"].append("interrupted:backtest_busy before the revert backtest")
        return out
    if window_hit is not None and window_hit(WINDOW_LEAD_MIN):
        out.update(decision="interrupted", superseded=True, apply_reason="window")
        out["reasons"].append("interrupted:window before the revert backtest")
        return out
    backtest = backtest or _confirm_backtest
    c, run_id = None, None
    try:
        c, run_id, metrics = backtest(sid, strategy_params={},
                                      universe_cap=out["universe_cap"],
                                      end_date=out["end_date"], start_date=out["start_date"])
        out["confirm_sharpe"] = _fin_or_none((metrics or {}).get("sharpe"))
        out["confirm_n_trades"] = int((metrics or {}).get("total_trades") or 0)
        note = (f"mc param revert by {actor}: {_canon(out['params_before'])} -> defaults "
                f"(base run {pr['run_id']}, base_end_date {pr['end_date']})")
        cur = c.cursor()
        try:
            tuned_params.set_params(cur, sid, None, actor=actor, reason="revert",
                                    base_run_id=pr["run_id"], run_id=run_id)
            cur.execute("UPDATE strategy_backtest_runs SET notes=%s WHERE run_id=%s",
                        (note, run_id))
        finally:
            cur.close()
        c.commit()
    except Exception as e:  # noqa: BLE001 — nothing may stay half-applied
        msg = f"{type(e).__name__}: {e}"[:300]
        if c is not None:
            _rollback(c)
        _log(f"{sid}: revert failed ({msg}); rolled back")
        out.update(decision="error", superseded=True, apply_reason=f"revert_error: {msg}")
        out["reasons"].append(f"revert_error: {msg}")
        return out
    finally:
        if c is not None:
            try:
                c.close()
            except Exception:
                pass
    out.update({"applied": True, "decision": "reverted", "new_run_id": str(run_id),
                "apply_reason": "revert"})
    _log(f"{sid}: REVERTED {note} new run {run_id}")
    _after_commit(sid, out)
    return out


_CHOSEN_KEYS = ("candidate_idx", "defaults_sharpe", "candidate_sharpe",
                "defaults_engine_sharpe", "candidate_engine_sharpe", "confirm_vs_variant_delta",
                "base_end_date", "cache_fingerprint", "code_identity",
                "variant_sharpes_rebuilt", "p_improve",
                "p_reality", "n_variants", "n_usable", "fingerprint", "universe_cap",
                "end_date", "start_date", "est_minutes_per_run", "elapsed_s", "space",
                "confirm_sharpe", "confirm_n_trades", "apply_reason", "new_run_verdict",
                "registry_status", "params_before", "variant_sharpes_engine",
                "reverted_to_defaults", "actor", "baseline", "baseline_idx",
                "baseline_sharpe", "baseline_engine_sharpe", "incumbent")


def record(conn, result: dict) -> int:
    """One strategy_mc_searches row, stage 'param' (older param rows of the
    strategy superseded unless this one is itself superseded)."""
    from montecarlo import exit_search as es
    chosen = {"params": result.get("candidate"), "defaults": result.get("defaults")}
    chosen.update({k: result.get(k) for k in _CHOSEN_KEYS})
    return es.record(conn, result, stage=STAGE, chosen=chosen)
