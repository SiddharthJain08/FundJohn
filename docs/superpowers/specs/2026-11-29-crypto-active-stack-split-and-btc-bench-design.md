# Crypto split in the Active Stack + BTC benchmark curve — design (short)

**Date:** 2026-11-29 · **Operator directive (11-29 01:25Z):** "make sure that crypto
strategies and equity strategies are separated in the active stack and that crypto
strategies carry a backtest vs BTC chart instead."

## Intent
The Strategies page Active Stack lists every live/monitoring strategy in one table
and every expansion panel charts "Backtest equity vs SPY (total return)". Since
11-18 crypto strategies are gated and judged against the crypto regime and the
`S_beta_btc` sleeve (per-class bench), so a SPY comparator and an equity-regime
shading on a BTC strategy's chart are the wrong frame. Six manifest entries carry
`instrument_class: 'crypto'` today (4 live, 2 candidates).

## Goals
1. Active Stack renders two groups: **Equities & ETPs** and **Crypto** (crypto group
   only when present), same columns, shared sort state, one regime filter.
2. Crypto strategies' precomputed backtest panel curve overlays **BTC-USD buy-and-hold**
   (not SPY) and shades the **crypto regime** (the same tier table the backtest's
   `entry_regime` uses) — the panel persists which bench it was built against.
3. The dashboard labels the chart from the persisted bench, never from a guess, so a
   stale SPY-built crypto panel still says SPY until it is rebuilt.

## Non-goals
Candidates / Inactive tables (unchanged, single list). The Strategy Activation card
copy ("excess over S_beta_spy") — separate. Sizing, gates, backtests themselves.

## Approaches considered
- **A (chosen): per-class bench inside `backtest_panel.py` + persisted `bench_ticker`
  + a class-aware renderer.** One extra ticker in the filtered price read (BTC-USD),
  one additive column (mig 172), a `bench_ticker` field on the curve API, and the
  Active Stack split in the renderer. Honest: the label comes from what was built.
- B: compute the BTC overlay in the API at request time from prices.parquet. Rejected —
  the :3000 server never touches the parquet today, and the panel is the precomputed
  source of record for the chart.
- C: label by manifest class only, no persistence. Rejected — mislabels every panel
  built before the change (all 6 crypto panels today are SPY-built).

## Decisions (mine, stated)
- Bench by class: `crypto → BTC-USD`; everything else (`equity|etp|option`) → `SPY`.
  BTC-USD is price-only (no dividends) so its legend reads "buy & hold", SPY keeps
  "total return".
- Regime shading by class: crypto → `strategies.crypto_historical_regimes.regime_series`;
  else `strategies.historical_regimes.regime_series`.
- Class source: manifest top-level `instrument_class` (same precedence as
  `unified_backtest._resolve_instrument_class`), default `equity`.
- The single-strategy rebuild reads trade tickers ∪ {SPY, BTC-USD} (one more symbol,
  a few hundred KB). If the class bench is absent from the read, fall back to SPY and
  persist `bench_ticker='SPY'` (honest).
- Collapse-to-top-N applies to the equity group only; the crypto group (≤ 6 rows) is
  always fully shown.
- Legacy panel rows (`bench_ticker NULL`) are reported as `SPY` — that is what they were
  built with. The 6 crypto panels are rebuilt right after the code lands.

## Rollout
mig 172 applied by hand (idempotent; johnbot also applies it at start) → rebuild the 6
crypto panels (`python3 -m backtest.backtest_panel --rebuild --strategy-id <sid>`,
nice 19, serial) → commit → user-scope johnbot restart (the :3000 dashboard lives in it)
→ verify `/api/strategies/<sid>/backtest-curve` returns `bench_ticker: 'BTC-USD'` and
the page shows two groups.
