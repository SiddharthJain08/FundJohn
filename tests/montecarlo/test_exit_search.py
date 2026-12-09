"""Stage 2 exit search on in-memory synthetic markets (ZZS tickers, no DB).

Books come from `montecarlo.selfproof` (uniform entries, `stored_trades` in
the engine's trade form, so kernel_match == 1). Geometry/cost/hold are set
through the module globals `stored_trades` / `run_config` read at call time.
Prices come from `_path_bars` (bridge-consistent high/low, so a fill at the
stop/target level is the true continuous crossing) — not selfproof's bars.
"""
import numpy as np
import pandas as pd
import pytest

from backtest import risk_free
from montecarlo import exit_search as es, nulls, selfproof as sp
from montecarlo.kernel import BarStore, replay

SUB = 16                     # intrabar samples per bar (+ bridge extremes between them)


@pytest.fixture(autouse=True)
def _const_rf(monkeypatch):
    monkeypatch.setenv("OPENCLAW_RF_SOURCE", "const")
    risk_free.clear_cache()
    yield
    risk_free.clear_cache()


@pytest.fixture
def geom(monkeypatch):
    """Tight bracket so the grid variants actually differ (selfproof's 15 % /
    30 % at a 10-day hold leaves most of the grid untouched)."""
    monkeypatch.setattr(sp, "STOP_FRAC", 0.03)
    monkeypatch.setattr(sp, "TARGET_FRAC", 0.05)


def _path_bars(seed, mu, n_days=sp.N_DAYS, n_tickers=sp.N_TICKERS, drift=None, sig=0.015,
               sig_f=0.008, bridge=True):
    """OHLC of a continuous-time log-price path observed at SUB intrabar samples.

    The replay kernel (like the engine) fills a stop or target exactly AT its
    level whenever the bar's low/high reaches it. That is only a fair fill if
    the bar's high/low are the extremes of the CONTINUOUS path, so the level is
    the true first-crossing price. With high/low = max/min of the samples alone
    (bridge=False, the pre-2026-12-09 fixture) the triggering sample is already
    ~0.25 % beyond the level, so every stop exit gets a free gain and every
    target exit a matching loss — tight stops look skilful on pure noise.

    bridge=True (default) extends high/low to the Brownian-bridge extremes
    between consecutive samples a, b (log space, per-step variance v):
        max = (a + b + sqrt((b − a)² − 2·v·ln U)) / 2,   U ~ U(0, 1]
        min = (a + b − sqrt((b − a)² − 2·v·ln U')) / 2
    (exact conditional law of a Brownian bridge's extreme; drift-free given the
    endpoints). The samples themselves (open/close and the sampled path) are
    identical for either setting. The overnight step into the open stays a gap
    (filled at the open by `gap_fill="open"`). drift: optional
    (n_tickers, n_days) extra log drift per day."""
    rng = np.random.default_rng(seed)
    rb = np.random.default_rng([seed, 777])          # bridge draws: own stream
    f = rng.normal(0.0, sig_f / np.sqrt(SUB), (n_days, SUB))
    v = (sig ** 2 + sig_f ** 2) / SUB
    out = {}
    for i in range(n_tickers):
        d = mu + (drift[i] if drift is not None else 0.0)
        steps = (np.asarray(d) / SUB + np.zeros(n_days))[:, None] + f \
            + rng.normal(0.0, sig / np.sqrt(SUB), (n_days, SUB))
        lp = (np.log(50.0) + np.cumsum(steps.ravel())).reshape(n_days, SUB)
        hi, lo = lp.max(1), lp.min(1)
        if bridge:
            a, b = lp[:, :-1], lp[:, 1:]
            d2 = (b - a) ** 2
            u_hi = 1.0 - rb.random(a.shape)                  # (0, 1]
            u_lo = 1.0 - rb.random(a.shape)
            hi = np.maximum(hi, ((a + b + np.sqrt(d2 - 2 * v * np.log(u_hi))) / 2).max(1))
            lo = np.minimum(lo, ((a + b - np.sqrt(d2 - 2 * v * np.log(u_lo))) / 2).min(1))
        out[sp.TICKERS[i]] = pd.DataFrame({"open": np.exp(lp[:, 0]), "high": np.exp(hi),
                                           "low": np.exp(lo), "close": np.exp(lp[:, -1])},
                                          index=sp.DATES[:n_days])
    return out


def _stop_continuation(bars, store, stop_frac=0.0075, target_frac=0.05, n=4000, seed=0):
    """Close-of-exit-bar move relative to the stop level, over level-filled
    long stop exits (bars that opened through the level — gap fills at the
    open — excluded): close/level − 1 per exit. Measured against the level,
    not `exit_price`, which carries the exit cost."""
    reg, cfg = sp.regimes(), sp.run_config()
    specs = sp.uniform_specs(np.random.default_rng(seed), reg, n)
    out = replay(store, [s[0] for s in specs], [s[1] for s in specs], [1] * n,
                 [stop_frac] * n, [target_frac] * n, [sp.HOLD] * n, run_config=cfg)
    cont = []
    for o in out:
        if o["exit_reason"] != "stop":
            continue
        row = bars[o["ticker"]].loc[pd.Timestamp(o["exit_date"])]
        level = o["entry_price"] * (1 - stop_frac)
        if row["open"] <= level:
            continue                                         # gapped through: open fill
        cont.append(row["close"] / level - 1.0)
    return np.asarray(cont)


# Log drift whose ARITHMETIC daily mean equals the constant rf:
# E[r] ≈ mu + (sig² + sig_f²)/2 for the _path_bars defaults (1.5 % / 0.8 %).
# (Was mu=0.00034 = rf + σ²/2 — a sign slip that left the long-only "noise"
# book ≈ +2.9 bp/day over rf, i.e. a drift premium that rewards holding.)
NOISE_MU = risk_free.RISK_FREE_ANNUAL_CONST / 252 - (0.015 ** 2 + 0.008 ** 2) / 2


def _noise_book(seed, n=400):
    """No-skill book: drift matched to the constant 5 % rf (zero expected
    excess return), zero cost — no exit geometry is better in expectation."""
    store = BarStore(_path_bars(1000 + seed, mu=NOISE_MU))
    reg, cfg = sp.regimes(), sp.run_config()
    specs = sp.uniform_specs(np.random.default_rng(seed), reg, n)
    return sp.stored_trades(store, specs, cfg, reg), store, cfg


# ── fixture fairness: a level fill is the true crossing ─────────────────────
def test_fixture_level_fill_is_fair():
    """On a driftless-in-excess market a stop filled AT its level must carry no
    information about the rest of the bar: over many level-filled stop exits
    at a tight (0.75 %) level, the mean move from the fill to that bar's close
    is within 4 standard errors of 0. The sampled-only bars (bridge=False)
    fail this by ~−0.25 % per exit (many SE) — the bias that made tight stops
    look good on the noise book; asserted here so the test keeps its teeth."""
    res = {}
    for bridge in (True, False):
        bars = _path_bars(4242, mu=NOISE_MU, bridge=bridge)
        c = _stop_continuation(bars, BarStore(bars))
        res[bridge] = (c.mean(), c.std(ddof=1) / np.sqrt(len(c)), len(c))
        print(f"\nbridge={bridge}: mean={res[bridge][0]:+.5f} se={res[bridge][1]:.5f} "
              f"n={res[bridge][2]}")
    m, se, n = res[True]
    assert n >= 1000 and abs(m) <= 4 * se
    mb, seb, _ = res[False]
    assert mb < -0.001 and mb < -6 * seb
    # the bridge only widens high/low; the sampled path is unchanged
    a, b = _path_bars(5, mu=NOISE_MU, n_days=50, n_tickers=2), \
        _path_bars(5, mu=NOISE_MU, n_days=50, n_tickers=2, bridge=False)
    for t in a:
        assert np.array_equal(a[t][["open", "close"]].to_numpy(), b[t][["open", "close"]].to_numpy())
        assert (a[t]["high"] >= b[t]["high"]).all() and (a[t]["low"] <= b[t]["low"]).all()


# ── (a) baseline column = the row's kernel series ──────────────────────────
def test_baseline_column_reproduces_row_series(geom):
    row, store, _, cfg, _ = sp.make_strategy("null", 0, n_trades=400)
    vm = es.variant_matrix(row.trades, store, cfg)
    assert vm["M"].shape == (len(vm["dates"]), len(es.VARIANTS)) and vm["n_trades"] == 400
    assert vm["variants"][vm["baseline_idx"]] == (1.0, 1.0)
    assert len(es.VARIANTS) == es.GRID_SHAPE[0] * es.GRID_SHAPE[1] == 49
    s0, t0, t1 = es.STOP_SCALES[0], es.TARGET_SCALES[0], es.TARGET_SCALES[1]
    assert vm["variants"][:2] == [(s0, t0), (s0, t1)]                # row-major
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
        assert r["kernel_match"] == 1.0 and len(r["grid"]) == len(es.VARIANTS)
        pbos.append(r["pbo"])
        decisions.append(r["decision"])
        print(f"\nnoise seed {s}: {r['decision']} cand={r['candidate']} pbo={r['pbo']} "
              f"p_improve={r['p_improve']} p_reality={r['p_reality']}")
    print(f"\nnoise pbo median {np.median(pbos):.3f} quartiles "
          f"{np.percentile(pbos, [25, 75]).round(3).tolist()} decisions {set(decisions)}")
    assert decisions.count("candidate") == 0
    # the gates form an α≈0.05 test: one gated (edge, never applied) false
    # positive in 20 seeds is the expected rate. History: on the sampled-only
    # bars (high/low = max/min of the 16 samples, pre-2026-12-09) every level
    # fill was ~0.25 % favourable to stops, so tight stops won on noise —
    # median PBO 0.14, seed 7 `candidate` at (0.5, 2.0), seed 12
    # `candidate_at_edge` at (0.25, 0.5) on the 7×7 grid. That was a fixture
    # defect, not a gate one (see test_fixture_level_fill_is_fair); on the
    # bridge-consistent bars all 20 seeds keep baseline, median PBO ≈ 0.63.
    assert set(decisions) <= {"keep_baseline", "candidate_at_edge"}
    assert decisions.count("candidate_at_edge") <= 1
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


def test_planted_give_back_selects_interior_target(monkeypatch):
    """−1 % dip, then +3.2 % run-up and give-back: a ~1 % target is best, so
    the 0.5 % baseline target is too tight and the optimum (target ×2; on
    the bridge-consistent 7×7 grid the plateau picks stop ×1.5) is an
    interior grid point. The effect moves the whole target axis — the reality
    check (not a deflated Sharpe over the trial dispersion) must still pass
    it."""
    monkeypatch.setattr(sp, "STOP_FRAC", 0.04)
    monkeypatch.setattr(sp, "TARGET_FRAC", 0.005)
    monkeypatch.setattr(sp, "HOLD", 7)
    trades, store, cfg = _planted(7, dip=0.01)
    assert len(trades) >= es.MIN_TRADES
    r = es.search(trades, store, cfg, seed=3, n_bootstrap=500, n_reality=500)
    print(f"\nplanted: {({k: v for k, v in r.items() if k != 'grid'})}")
    assert r["decision"] == "candidate" and r["reasons"] == []
    c = r["candidate"]
    assert 1.0 < c["target_scale"] < max(es.TARGET_SCALES)
    assert min(es.STOP_SCALES) < c["stop_scale"] < max(es.STOP_SCALES)
    assert r["pbo"] < es.PBO_MAX and r["p_improve"] >= es.P_IMPROVE_MIN
    assert r["p_reality"] <= es.P_REALITY_MAX and r["dsr"] == pytest.approx(1 - r["p_reality"])
    assert r["improve_sharpe"] > 0 and r["dsr_level"] is not None
    assert r["candidate_sharpe"] > r["baseline_sharpe"] > 0


def test_planted_edge_optimum_is_candidate_at_edge(monkeypatch):
    """Baseline target 5 % is never reached: the best target is the grid's
    tightest (min TARGET_SCALES, x0.25 since 2026-12-08; was x0.5) — an
    unbracketed edge optimum, never auto-applied (bridge bars: picks stop
    x0.5 / target x0.25)."""
    monkeypatch.setattr(sp, "STOP_FRAC", 0.04)
    monkeypatch.setattr(sp, "TARGET_FRAC", 0.05)
    monkeypatch.setattr(sp, "HOLD", 5)
    trades, store, cfg = _planted(7)
    r = es.search(trades, store, cfg, seed=3, n_bootstrap=500)
    assert r["decision"] == "candidate_at_edge" and r["reasons"] == ["grid_edge"]
    assert r["candidate"]["target_scale"] == min(es.TARGET_SCALES)
    assert r["p_improve"] >= es.P_IMPROVE_MIN and r["p_reality"] <= es.P_REALITY_MAX
    assert r["candidate_sharpe"] > r["baseline_sharpe"]


@pytest.mark.parametrize("variant,edge", [
    ((1.0, 1.5), False), ((2.0, 3.0), False), ((0.75, 1.0), False),
    ((0.25, 1.5), True), ((3.0, 1.5), True), ((1.0, 0.25), True), ((1.0, 4.0), True)])
def test_is_edge(variant, edge):
    assert es.is_edge(*variant) is edge


def test_half_scale_is_interior_quarter_scale_is_edge():
    """Grid widened to 0.25× (operator 2026-12-08 21:58Z): 0.5× on either axis
    is now bracketed (interior); 0.25× is the lower edge."""
    assert min(es.STOP_SCALES) == min(es.TARGET_SCALES) == 0.25
    assert es.is_edge(0.5, 1.0) is False and es.is_edge(1.0, 0.5) is False
    assert es.is_edge(0.5, 0.5) is False
    assert es.is_edge(0.25, 1.0) is True and es.is_edge(1.0, 0.25) is True


def test_tie_break_prefers_variant_nearest_baseline():
    plat = np.zeros(len(es.VARIANTS))
    far = es.VARIANTS.index((3.0, 4.0))
    near = es.VARIANTS.index((1.5, 1.0))
    first = es.VARIANTS.index((0.25, 0.25))
    plat[[first, near, far]] = 0.9
    assert es.pick_candidate(plat, es.BASELINE_IDX) == near
    plat[es.BASELINE_IDX] = 0.9
    assert es.pick_candidate(plat, es.BASELINE_IDX) == es.BASELINE_IDX


# ── F1b: White reality check ───────────────────────────────────────────
def _centred_noise(seed, n=600, k=len(es.VARIANTS) - 1):
    X = np.random.default_rng(seed).normal(0.0, 0.01, (n, k))
    return X - X.mean(axis=0)


def test_reality_check_noise_not_significant():
    D = _centred_noise(21)
    D[:7, 4] = np.nan
    c = int(np.nanargmax(es.series_sharpe(D.T, np.zeros(D.T.shape))))
    rc = es.reality_check(D, c, n=400, seed=5)
    assert rc["p_reality"] > es.P_REALITY_MAX and rc["block"] >= 5


def test_reality_check_strong_column_significant():
    D = _centred_noise(22)
    D[:, 9] += 0.003                      # ≈ 4.8 annualised Sharpe on the difference
    rc = es.reality_check(D, 9, n=400, seed=5)
    assert rc["p_reality"] <= es.P_REALITY_MAX


def test_reality_check_noise_roughly_uniform_over_seeds():
    ps = []
    for s in range(12):
        D = _centred_noise(100 + s, n=300, k=10)
        c = int(np.nanargmax(es.series_sharpe(D.T, np.zeros(D.T.shape))))
        ps.append(es.reality_check(D, c, n=200, seed=s)["p_reality"])
    assert sum(p <= es.P_REALITY_MAX for p in ps) <= 2


def test_reality_check_joint_indices():
    from montecarlo.bootstrap import _stationary_indices
    D = _centred_noise(23, k=3)
    D[:, 2] = D[:, 0]
    idx = _stationary_indices(np.random.default_rng(1), 50, D.shape[0], 7)
    S = es._resampled_sharpes(D, idx)
    assert S.shape == (50, 3)
    assert np.array_equal(S[:, 0], S[:, 2]) and not np.array_equal(S[:, 0], S[:, 1])


def test_reality_check_sparse_column_is_minus_inf():
    D = _centred_noise(24, k=2)
    D[10:, 1] = np.nan                    # 10 finite days < REALITY_MIN_DAYS
    idx = np.tile(np.arange(D.shape[0]), (4, 1))
    S = es._resampled_sharpes(D, idx)
    assert np.all(S[:, 1] == -np.inf) and np.all(np.isfinite(S[:, 0]))


def test_reality_check_identity_resample_reproduces_observed_sharpe():
    D = _centred_noise(26, k=3) + 0.0005
    idx = np.arange(D.shape[0])[None, :]
    S = es._resampled_sharpes(D, idx)[0]
    obs = es.series_sharpe(D.T, np.zeros(D.T.shape))
    assert np.allclose(S, obs, rtol=1e-12)


def test_reality_check_sparse_difference_column_cannot_explode():
    """A column equal to the baseline except on 3 days: resamples that drop
    those days must not produce huge statistics (fixed full-sample scale)."""
    rng = np.random.default_rng(27)
    D = _centred_noise(27, k=4)
    D[:, 3] = 0.0
    D[rng.choice(len(D), 3, replace=False), 3] = [-0.005, -0.004, 0.0001]
    from montecarlo.bootstrap import _stationary_indices
    idx = _stationary_indices(np.random.default_rng(3), 300, len(D), 5)
    Dc = D - np.nanmean(D, axis=0)
    assert np.max(es._resampled_sharpes(Dc, idx, es._col_sd(D))[:, 3]) < 10


def test_reality_check_deterministic():
    D = _centred_noise(25)
    D[:, 3] += 0.001
    a = es.reality_check(D, 3, n=300, seed=9)["p_reality"]
    assert a == es.reality_check(D, 3, n=300, seed=9)["p_reality"]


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
