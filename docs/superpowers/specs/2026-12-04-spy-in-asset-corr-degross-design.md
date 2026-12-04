# SPY in the asset-correlation de-gross (operator ruling 2026-12-04)

## Why
Spec 2026-08-29 D6 removed benchmark tickers from the asset-correlation
cluster cap before clustering ("never consume cluster budget, never cause
alpha releases"). The cluster cap therefore could not see that a run of alpha
longs highly correlated with SPY plus the SPY sleeve is ONE market-beta bet;
the 09-04 `bench_corr_removal` that was meant to cover it is OFF since 10-26.
Operator ruling: include SPY in the de-gross so positions with high SPY
correlation are capped in the same way as any other correlated cluster.

## Design
1. `asset_correlation_filter.cap_correlated_clusters(..., pinned=None,
   pinned_counts=True)` — pinned tickers take part in the clustering (their
   correlations pull alpha names into their cluster) but are NEVER trimmed or
   released (rule C / the beta share already decided their size). With
   `pinned_counts=True` the pinned gross is charged against the cluster cap
   first, so the correlated alpha names share only what is left; pinned gross
   ≥ cap ⇒ every correlated alpha name is released (redundant beta). With
   `pinned_counts=False` the pinned names are anchors only. A pinned singleton
   is never touched. Empty `pinned` is byte-identical to the legacy filter.
2. `regime_blended_sizer._apply_asset_corr_cap(..., pinned=None,
   pinned_counts=True)` passes the set through; the `exclude` path (legacy D6)
   is unchanged. The log line gains `pinned=[…] counted=… corr_n=… pairs>=thr=…`
   so a `clusters>=2=0` cycle can be told apart from an empty correlation read.
3. Mode `pipeline_config.asset_corr_bench_mode` (env fallback
   `OPENCLAW_ASSET_CORR_BENCH_MODE`), read every cycle, never raises:
   `anchor_counted` (DEFAULT — the ruling) | `anchor_only` | `excluded`
   (legacy D6, the kill switch). The equity cadence path picks exclude= vs
   pinned= from it; the set stays `_bench_exempt` (gated on
   `OPENCLAW_BENCH_RELATIVE_SIZING`, B3). The crypto block's own call
   (`exclude=cap_exempt`, a one-ticker book) is untouched.

## Non-goals
No change to the per-ticker conviction cap (SPY still exempt, D6), to the
cap size (`asset_corr_cap_pct` 0.20 · λ · NAV) or threshold
(`asset_corr_cap_thr` 0.50), to `bench_corr_removal` (stays OFF), or to the
crypto block.

## Expected effect
Book of 2026-12-04 (replay on broker market values, thr 0.50, cap $24.8k):
SPY's cluster = {SPY, QQQ, DIA, IWM, EFA, VWO, NXPI, TECK, BHP}, gross $15.8k
⇒ nothing released today. It binds when the sleeve is large (11-30: SPY
$58.5k alone ≥ cap ⇒ every ≥0.5-correlated same-direction alpha name released)
or when the index-ETF cluster grows past the budget.

## Open finding (not fixed here)
Live `asset_corr_cap.apply` lines on 12-03 15:03Z / 20:05Z and 12-04 20:03Z
reported `clusters>=2=0`, while offline replays of the same ticker sets with
the same code, interpreter and data (as_of the prior close) find 15–21
clusters and 200–300 same-direction pairs ≥ 0.5 (LW gamma ≈ 0.25). The new
`corr_n` / `pairs>=thr` tokens are there to settle it at the next cycle.

## Tests
`tests/execution/test_asset_corr_bench_pinned.py` (filter semantics, sizer
wiring + log tokens, mode reader); `test_sizer_benchmark_cap_exemptions.py`
updated for the three modes.
