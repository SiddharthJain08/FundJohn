"""Stage 2 exit search on in-memory synthetic markets (ZZS tickers, no DB).

Books come from `montecarlo.selfproof` (uniform entries, `stored_trades` in
the engine's trade form, so kernel_match == 1). Geometry/cost/hold are set
through the module globals `stored_trades` / `run_config` read at call time.
"""
import numpy as np
import pandas as pd
import pytest

from backtest import risk_free
from montecarlo import exit_search as es, nulls, selfproof as sp
from montecarlo.kernel import BarStore, replay

SUB = 16                     # intrabar steps: OHLC from a simulated path


@pytest.fixture(autouse=True)
def _const_rf(monkeypatch):
    monkeypatch.setenv("OPENCLAW_RF_SOURCE", "const")
    risk_free.clear_cache()
    yield
    risk_free.clear_cache()


@pytest.fixture
def geom(monkeypatch):
    """Tight bracket so the 36 variants actually differ (selfproof's 15 % /
    30 % at a 10-day hold leaves most of the grid untouched)."""
    monkeypatch.setattr(sp, "STOP_FRAC", 0.03)
    monkeypatch.setattr(sp, "TARGET_FRAC", 0.05)


def _path_bars(seed, mu, n_days=sp.N_DAYS, n_tickers=sp.N_TICKERS, drift=None, sig=0.015,
               sig_f=0.008):
    """OHLC from an intrabar random walk (open/high/low/close of SUB steps), so
    a stop or target filled at its level is a fair exit — selfproof's bars put
    only a 0.4 % wick around open/close, which makes tight stops a structural
    (non-luck) edge. drift: optional (n_tickers, n_days) extra log drift."""
    rng = np.random.default_rng(seed)
    f = rng.normal(0.0, sig_f / np.sqrt(SUB), (n_days, SUB))
    out = {}
    for i in range(n_tickers):
        d = mu + (drift[i] if drift is not None else 0.0)
        steps = (np.asarray(d) / SUB + np.zeros(n_days))[:, None] + f \
            + rng.normal(0.0, sig / np.sqrt(SUB), (n_days, SUB))
        p = (50.0 * np.exp(np.cumsum(steps.ravel()))).reshape(n_days, SUB)
        out[sp.TICKERS[i]] = pd.DataFrame({"open": p[:, 0], "high": p.max(1),
                                           "low": p.min(1), "close": p[:, -1]},
                                          index=sp.DATES[:n_days])
    return out


def _noise_book(seed, n=400):
    """No-skill book: drift matched to the constant 5 % rf (zero expected
    excess return), zero cost — no exit geometry is better in expectation."""
    store = BarStore(_path_bars(1000 + seed, mu=0.00034))
    reg, cfg = sp.regimes(), sp.run_config()
    specs = sp.uniform_specs(np.random.default_rng(seed), reg, n)
    return sp.stored_trades(store, specs, cfg, reg), store, cfg


# ── (a) baseline column = the row's kernel series ──────────────────────────
def test_baseline_column_reproduces_row_series(geom):
    row, store, _, cfg, _ = sp.make_strategy("null", 0, n_trades=400)
    vm = es.variant_matrix(row.trades, store, cfg)
    assert vm["M"].shape == (len(vm["dates"]), 36) and vm["n_trades"] == 400
    assert vm["variants"][vm["baseline_idx"]] == (1.0, 1.0)
    assert vm["variants"][:2] == [(0.5, 0.5), (0.5, 1.0)]          # row-major
    assert vm["kernel_match"] >= 0.99
    km, _, dates, rets, _ = nulls._full_row(nulls._Ctx(row.trades, store, cfg), 20000)
    col = vm["M"][:, vm["baseline_idx"]]
    fin = np.isfinite(col)
    want = np.array([np.datetime64(pd.Timestamp(d).date(), "D") for d in dates])
    assert np.array_equal(vm["dates"][fin], want)
    assert np.allclose(col[fin], rets, rtol=0, atol=1e-15)
    assert km == vm["kernel_match"]
    # the union calendar is wider than the baseline's (NaN, never 0, off-position)
    assert (~fin).any() and np.isnan(col[~fin]).all()


# ── (b) wider stops never add stop exits ───────────────────────────────────
def test_doubling_stop_scale_never_adds_stop_exits(geom):
    row, store, _, cfg, _ = sp.make_strategy("null", 1, n_trades=400)
    ctx = nulls._Ctx(row.trades, store, cfg)

    def n_stops(ks):
        rep = replay(store, ctx.names[ctx.tid].tolist(), ctx.sig_loc, ctx.dir,
                     ctx.sf * ks, ctx.tf, ctx.mh, run_config=cfg)
        return sum(t["exit_reason"] == "stop" for t in rep)

    counts = {ks: n_stops(ks) for ks in (0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 6.0)}
    for ks in (0.5, 0.75, 1.0, 1.5, 3.0):
        assert counts[2 * ks] <= counts[ks], (ks, counts)
    assert counts[0.5] > counts[3.0]


# ── (c) noise: no skill ⇒ never a candidate, PBO near 0.5 ──────────────────
def test_noise_book_keeps_baseline(geom, monkeypatch):
    monkeypatch.setattr(sp, "COST_BPS", 0.0)
    pbos, decisions = [], []
    for s in range(20):
        trades, store, cfg = _noise_book(s)
        r = es.search(trades, store, cfg, seed=s, n_bootstrap=300)
        assert r["kernel_match"] == 1.0 and len(r["grid"]) == 36
        pbos.append(r["pbo"])
        decisions.append(r["decision"])
    print(f"\nnoise pbo median {np.median(pbos):.3f} quartiles "
          f"{np.percentile(pbos, [25, 75]).round(3).tolist()} decisions {set(decisions)}")
    assert decisions.count("candidate") == 0
    assert set(decisions) == {"keep_baseline"}
    assert 0.30 <= float(np.median(pbos)) <= 0.70


# ── (d) planted: give-back after +3 % ⇒ tighter target ─────────────────────
def _planted(seed, n_tickers=8, n_days=400, gap=8, up=0.016, dip=None):
    """Each name runs up +2×1.6 % (≈ +3.2 %) over the two bars after every
    signal, then gives it all back over the next two. Episodes are staggered
    across names so every date mixes run-up and give-back trades. dip: the
    run-up is preceded by a one-bar dip of that size (recovered after the
    give-back), so the tightest targets are no longer the best."""
    drift = np.zeros((n_tickers, n_days))
    specs = []
    for i in range(n_tickers):
        for s in range(i % gap, n_days - sp.HOLD - 1, gap):
            if dip is None:
                drift[i, s + 1:s + 3] += up
                drift[i, s + 3:s + 5] -= up
            else:
                drift[i, s + 1] -= dip
                drift[i, s + 2:s + 4] += up
                drift[i, s + 4:s + 6] -= up
                drift[i, s + 6] += dip
            specs.append((sp.TICKERS[i], s, 1))
    bars = _path_bars(seed, mu=0.0, n_days=n_days, n_tickers=n_tickers, drift=drift,
                      sig=0.004, sig_f=0.0)
    store = BarStore(bars)
    reg, cfg = sp.regimes().iloc[:n_days], sp.run_config()
    return sp.stored_trades(store, specs, cfg, reg), store, cfg


def test_planted_give_back_whole_grid_moves_keeps_baseline(monkeypatch):
    """−1 % dip, then +3.2 % run-up and give-back: wider targets are better
    (level DSR passes), but the effect moves the WHOLE grid — the 35
    difference Sharpes spread ≈ ±12 around zero, so an improvement of ≈ 10
    is what the best of 35 such trials would show by chance (F1): the
    improvement DSR refuses it."""
    monkeypatch.setattr(sp, "STOP_FRAC", 0.04)
    monkeypatch.setattr(sp, "TARGET_FRAC", 0.005)
    monkeypatch.setattr(sp, "HOLD", 7)
    trades, store, cfg = _planted(7, dip=0.01)
    r = es.search(trades, store, cfg, seed=3, n_bootstrap=500)
    assert r["decision"] == "keep_baseline"
    assert [x for x in r["reasons"] if x.startswith("dsr=")] == r["reasons"]
    assert r["dsr_level"] >= es.DSR_MIN and r["dsr"] < es.DSR_MIN
    assert r["p_improve"] >= es.P_IMPROVE_MIN and r["pbo"] < es.PBO_MAX


def _planted_stop(seed, n_tickers=8, n_days=400, gap=8, dip=0.05, up=0.016):
    """Two of every three episodes dip −5 % for one bar, recover, then run up
    +3.2 % and give it back; every third crashes −7 % then −8 % (and is
    restored after the hold). The 4 % baseline stop is shaken out of every
    dip; ×1.5 (6 %) survives the dips but caps the crash loss best; wider
    stops lose more on the crashes ⇒ an interior stop optimum. Target 50 %
    is never reached, so the target axis is flat."""
    drift = np.zeros((n_tickers, n_days))
    specs, k = [], 0
    for i in range(n_tickers):
        for s in range(i % gap, n_days - sp.HOLD - 1, gap):
            if k % 3 == 2:
                drift[i, s + 1] -= 0.07
                drift[i, s + 2] -= 0.08
                drift[i, s + 3:s + 7] += 0.15 / 4
            else:
                drift[i, s + 1] -= dip
                drift[i, s + 2] += dip
                drift[i, s + 3:s + 5] += up
                drift[i, s + 5:s + 7] -= up
            k += 1
            specs.append((sp.TICKERS[i], s, 1))
    bars = _path_bars(seed, mu=0.0, n_days=n_days, n_tickers=n_tickers, drift=drift,
                      sig=0.004, sig_f=0.0)
    store = BarStore(bars)
    reg, cfg = sp.regimes().iloc[:n_days], sp.run_config()
    return sp.stored_trades(store, specs, cfg, reg), store, cfg


def test_planted_shakeout_selects_interior_stop(monkeypatch):
    monkeypatch.setattr(sp, "STOP_FRAC", 0.04)
    monkeypatch.setattr(sp, "TARGET_FRAC", 0.5)
    monkeypatch.setattr(sp, "HOLD", 4)
    trades, store, cfg = _planted_stop(7)
    assert len(trades) >= es.MIN_TRADES
    r = es.search(trades, store, cfg, seed=3, n_bootstrap=500)
    print(f"\nplanted: {({k: v for k, v in r.items() if k != 'grid'})}")
    assert r["decision"] == "candidate" and r["reasons"] == []
    c = r["candidate"]
    assert 1.0 < c["stop_scale"] < max(es.STOP_SCALES)
    assert min(es.TARGET_SCALES) < c["target_scale"] < max(es.TARGET_SCALES)
    assert r["pbo"] < es.PBO_MAX and r["p_improve"] >= es.P_IMPROVE_MIN
    assert r["dsr"] >= es.DSR_MIN and r["improve_sharpe"] > 0
    assert r["dsr_level"] is not None and r["dsr_level"] < es.DSR_MIN   # level alone would refuse
    assert r["candidate_sharpe"] > r["baseline_sharpe"]


def test_planted_edge_optimum_is_candidate_at_edge(monkeypatch):
    """Baseline target 5 % is never reached: the best target is the grid's
    tightest (x0.5) — an unbracketed edge optimum, never auto-applied."""
    monkeypatch.setattr(sp, "STOP_FRAC", 0.04)
    monkeypatch.setattr(sp, "TARGET_FRAC", 0.05)
    monkeypatch.setattr(sp, "HOLD", 5)
    trades, store, cfg = _planted(7)
    r = es.search(trades, store, cfg, seed=3, n_bootstrap=500)
    assert r["decision"] == "candidate_at_edge" and r["reasons"] == ["grid_edge"]
    assert r["candidate"]["target_scale"] == min(es.TARGET_SCALES)
    assert r["p_improve"] >= es.P_IMPROVE_MIN and r["dsr"] >= es.DSR_MIN
    assert r["candidate_sharpe"] > r["baseline_sharpe"]


@pytest.mark.parametrize("variant,edge", [
    ((1.0, 1.5), False), ((2.0, 3.0), False), ((0.75, 1.0), False),
    ((0.5, 1.5), True), ((3.0, 1.5), True), ((1.0, 0.5), True), ((1.0, 4.0), True)])
def test_is_edge(variant, edge):
    assert es.is_edge(*variant) is edge


def test_tie_break_prefers_variant_nearest_baseline():
    plat = np.zeros(36)
    far = es.VARIANTS.index((3.0, 4.0))
    near = es.VARIANTS.index((1.5, 1.0))
    first = es.VARIANTS.index((0.5, 0.5))
    plat[[first, near, far]] = 0.9
    assert es.pick_candidate(plat, es.BASELINE_IDX) == near
    plat[es.BASELINE_IDX] = 0.9
    assert es.pick_candidate(plat, es.BASELINE_IDX) == es.BASELINE_IDX


# ── F1: the DSR gate tests the improvement, not the level ──────────────────
def _dsr_matrix(seed, lift):
    rng = np.random.default_rng(seed)
    n = 600
    base = rng.normal(0.002, 0.01, n)                    # strong level Sharpe
    M = base[:, None] + rng.normal(0.0, 0.002, (n, 36))  # variants ≈ baseline
    M[:, es.BASELINE_IDX] = base
    c = es.VARIANTS.index((1.5, 2.0))
    M[:, c] = base + lift + rng.normal(0.0, 0.002, n)
    M[:5, 3] = np.nan                                    # partial columns tolerated
    return M, c


def test_improvement_dsr_rejects_level_only_candidate():
    """A candidate equal to the baseline plus noise has a high LEVEL Sharpe
    but no improvement: the improvement DSR must stay far below 0.95."""
    M, c = _dsr_matrix(11, 0.0)
    dsr, dsh = es.improvement_dsr(M, es.BASELINE_IDX, c)
    level = es._dsr(float(es.series_sharpe(M[:, c][None, :], np.zeros((1, len(M))))[0]),
                    M[:, c], 36, 0.1)
    assert level > 0.99
    assert dsr is not None and dsr < es.DSR_MIN


def test_improvement_dsr_accepts_real_improvement():
    M, c = _dsr_matrix(12, 0.0015)
    dsr, dsh = es.improvement_dsr(M, es.BASELINE_IDX, c)
    assert dsh > 0 and dsr >= es.DSR_MIN


# ── (e) too few trades ─────────────────────────────────────────────────────
def test_insufficient_below_min_trades(geom):
    row, store, _, cfg, _ = sp.make_strategy("null", 2, n_trades=200)
    r = es.search(row.trades, store, cfg, seed=1, n_bootstrap=100)
    assert r["decision"] == "insufficient" and r["n_trades"] == 200
    assert r["grid"] == [] and r["candidate"] is None and r["pbo"] is None


# ── (f) hook exits excluded ────────────────────────────────────────────────
def test_hook_trades_excluded(geom):
    row, store, _, cfg, _ = sp.make_strategy("null", 3, n_trades=400)
    trades = [dict(t) for t in row.trades]
    hooked = set(range(0, 400, 20))
    for k in hooked:
        trades[k]["exit_reason"] = "strategy_exit:regime_exit"
    vm = es.variant_matrix(trades, store, cfg)
    assert vm["n_trades"] == 400 - len(hooked) and vm["kernel_match"] == 1.0
    ref = es.variant_matrix([t for k, t in enumerate(trades) if k not in hooked], store, cfg)
    assert np.array_equal(vm["dates"], ref["dates"])
    assert np.array_equal(vm["M"], ref["M"], equal_nan=True)
    # 101 hooks ⇒ 299 bracket trades < MIN_TRADES
    many = [dict(t, exit_reason="strategy_exit:x") if k < 101 else t
            for k, t in enumerate(row.trades)]
    assert es.search(many, store, cfg, seed=1, n_bootstrap=50)["decision"] == "insufficient"


# ── unsupported: kernel cannot reproduce the stored exits ──────────────────
def test_unsupported_when_kernel_mismatch(geom):
    row, store, _, cfg, _ = sp.make_strategy("null", 4, n_trades=400)
    bad = [dict(t, exit_reason="roll") if k % 50 == 0 else t
           for k, t in enumerate(row.trades)]
    r = es.search(bad, store, cfg, seed=1, n_bootstrap=50)
    assert r["decision"] == "unsupported" and r["kernel_match"] == pytest.approx(392 / 400)
    assert r["grid"] == []
