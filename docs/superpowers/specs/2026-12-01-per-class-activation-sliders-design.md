# Per-class activation sliders (equity / crypto) — design (short)

**Date:** 2026-12-01 · **Operator directive (00:08Z):** "The activation over excess should
now apply to both crypto and equity strategies, we can have 2 separate sliders on the
dashboard as well as 2 separate min trades sliders which we should try to keep in the
same space as is being used now, preview dry-run also does not need a description."

## Intent
Since 11-18 crypto strategies are judged against the `S_beta_btc` bench vector, but the
excess slider and the min-trades slider were single global scalars shared by both
classes. The operator wants each class tuned independently without the Strategy
Activation card growing.

## Decisions
- **Keys.** Equity keeps the original rows (`strategy_activation_excess_sharpe`,
  `strategy_activation_min_trades`) — byte-identical behaviour for every existing reader.
  Crypto gets `strategy_activation_excess_sharpe_crypto` and
  `strategy_activation_min_trades_crypto`.
- **Resolution per class.** crypto row → equity row → class gate (min trades) / 0.0
  (excess). An unset crypto row INHERITS the equity slider, so introducing the keys
  changed nothing on the day they landed. The assigner logs the inheritance as INFO,
  not WARN.
- **Readers updated.** `activation_assigner` (per-sid excess + min_trades by class;
  `--excess-crypto` dry-run override, `--min-trades-crypto`; header line gains
  `excess_crypto= min_trades_crypto=`; `thresholds[crypto]:` uses the crypto excess;
  marker gains `excess_by_class` / `min_trades_by_class` only on a crypto-aware apply),
  `activation_apply.SLIDER_KEYS` (both crypto keys are re-apply triggers),
  `promotion_service._loadBenchVector` (crypto excess with equity fallback),
  `activation_preview` (parses the crypto lines into `crypto`, `cryptoMarkerView`).
- **API.** `GET/PUT /api/config/activation-excess-sharpe` and `…/activation-min-trades`
  take `?class=crypto` (GET) / `body.class` (PUT); default equity. GET reports
  `inherited_from_equity` / `source: inherited_equity`. Dry-run accepts `excess_crypto`.
- **Dashboard.** Same two card slots, each now a two-row card (Equities & ETPs /
  Crypto) with its own slider, value, bench-threshold line and status. One "Save excess
  (both)" button; min-trades rows auto-save per row. Preview bar: description removed.
  Preview output gains one crypto comparator line.

## Non-goals
Per-class hysteresis band; per-class promotion `min_trades` (promotion keeps the
class gate 100); the cross-class "Similar Active Strategies" panel (operator: not needed).
