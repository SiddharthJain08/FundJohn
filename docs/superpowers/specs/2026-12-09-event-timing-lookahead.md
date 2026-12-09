# Event-timing look-ahead — findings and fix (2026-12-09)

## Defect

The backtest fills a signal dated D at the close of D (`fill_model=same_close`); live computes
at 15:00 ET and executes at 15:50 ET. Several data paths exposed an item **dated D** to the
strategy **on bar D**, although the item is typically published after ~15:00 ET or after the
close of D. No release time is collected for any of them.

| Path | Old rule | Why it leaks |
|---|---|---|
| `S_earnings_sue_pead` (own read of `earnings.parquet`) | report date in `(prev_bar, asof]`, entry at the bar-`asof` close | 54 % of sampled releases are after the close of D |
| Insider filings (`aux_data_loader._insider_slice` / `_insider_long_slice`) | filings dated `<=` bar (`bisect_right`) | parquet `date` = filing date on 95.7 % of rows; Form 4s post through the day and evening |
| Financial statements (`_financials_slice`) | `available_at <= ts` (report date itself) | statement visible on its report date |
| News sentiment (`_sentiment_day_slice`) | `date <= ts` | rows bucket articles by **UTC** publish day (`scripts/backfill_news_sentiment.py`), i.e. up to 19:00/20:00 ET on D |

Already correct, unchanged: macro series (strict cut with release lags) and
`asof_align(..., same_day='after_close')` in `src/strategies/asof.py`.

## Evidence (measured before this change)

- PEAD: the first overnight gap after entry is **105 %** of the strategy's P&L; entering at D+1
  gives Sharpe ≈ **−0.2** vs **3.62** on the run of record
  (`1dbcecda-da53-4eb4-8300-f2f63fdbe124`, 2026-10-25).
- The three insider consumers (`S_insider_drawdown_confirmation`,
  `S_microcap_insider_purchase_momentum`, `s12_insider`) show the same next-open gap signature
  on filing-day entries.
- Live never matched the backtest: at 15:00 ET on D the actual of an after-close release is
  absent, and on D+1 the old window had moved past D — live fired only on events whose actual
  was stamped a day late.

## What changed

1. **Backtest-only rule, one switch** — `src/strategies/event_visibility.py`: in the BACKTEST an
   item dated D is visible on the first bar strictly after D. This is a conservative stand-in for
   release times the masters do not carry. Kill switch `OPENCLAW_EVENT_SAMEDAY_VISIBLE=1` restores
   the old same-day visibility for insider, financials and sentiment together (reproduces old
   numbers); unset = strict. **The kill switch covers the loader only** — not the PEAD re-code
   (item 4) nor the dead-branch guards (item 5).
2. **Backtest loader** (`src/strategies/aux_data_loader.py`): insider upper bound `bisect_left`
   (`_insider_hi`); `financials_visible()` (`available_at < ts`, or period-end `date < ts` when
   `OPENCLAW_FINANCIALS_PIT` is off); sentiment `date < ts`. `attach_available_at()` factored out
   as a pure function.
3. **Live is NOT lagged (operator ruling 2026-12-09)** — `src/execution/engine.py` and
   `src/execution/sentiment_aux.py` are unchanged. Live reads only rows fetched before its
   15:00 ET compute: the previous EOD collect, the 14:30 ET tier-1 insider/financials overlay
   (provably public before the compute), and the `ticker_sentiment_daily` row for D, which is a
   trailing-24h row written ~15:02 ET on D and already point-in-time. Lagging live would have
   discarded information that is genuinely available, and would have hidden statements behind
   the +60-day availability fallback. Consequence: live may act on a same-day item one bar
   earlier than the backtest allows — a deliberate **backtest-conservative asymmetry**; the
   backtest never sees more than live does.
4. **`S_earnings_sue_pead`**: window `[prev_bar, asof)` — the first equity bar strictly after the
   report date, entry at that bar's close. Half-open on the bar calendar ⇒ every event date maps
   to exactly one bar (Friday/weekend/holiday events fire on the next session; none twice, none
   skipped). The trailing SUE distribution also uses `date < asof`. SUE, thresholds, caps and
   brackets unchanged.
   - Missing actual: no `eps_actual` on file at that bar ⇒ the event never fires (not then, not
     later). Same code in live and backtest. The backtest cannot know when an actual was stamped
     (`earnings.parquet.last_updated` is a revision date that later revisions overwrite), so it
     assumes every actual now on file was on file by 15:00 ET on D+1. Late stamps are a residual
     backtest-over-live optimism; a late (stale) entry is never taken.
5. **Dead `aux_data['earnings']` branches** (`S_reversal_momentum_transition_earnings`,
   `s_price_earnings_momentum_drift._compute_sue`): strictly-before-bar guard, report-date
   ordering. The key is still supplied by no loader.
6. **Operator hold** (`src/backtest/activation_assigner.py`): `pipeline_config.
   activation_operator_hold` = JSON list of `{"strategy_id", "reason", "until_run_after",
   "require_config"}`. While the strategy's latest primary run has `run_at <= until_run_after`
   (or the field is absent) all regime cells are forced ineligible, audit rule `operator_hold`.
   A newer primary run releases it — and, when `require_config` is given, only if that run's
   `config_json` carries every listed key with exactly that value (key absent = no release), e.g.
   `{"event_sameday_visible": false}` so a run on pre-fix code or under the kill switch cannot
   release a look-ahead hold. A held strategy with no primary run still has its eligible cells
   switched off. Missing / malformed key ⇒ no hold (logged). Benchmark sleeves exempt. Shown on
   dry-run. `src/execution/activation_apply.py` watches the key, so an edit makes the daily
   activation step pending.
7. Backtest `config_json.event_sameday_visible` records the mode; a run without the key predates
   the fix.
   `scripts/measure_tracker_parity.py` replays it (no key ⇒ kill switch set for the replay).

## Stale backtests — re-run before trusting

- `S_earnings_sue_pead` (entry rule changed).
- Insider: `S_insider_drawdown_confirmation`, `S_microcap_insider_purchase_momentum`,
  `S12_insider`.
- Sentiment: `S_news_sentiment_long_short`.
- Financials — the 23 strategies whose `requirements.json` lists `financials`:
  `S22_quality_momentum`, `S_3d_pca_characteristic_factors`,
  `S_ast_earnings_announcement_premium`,
  `S_ast_earnings_announcements_combined_with_stock_repurchases`,
  `S_ast_rd_expenditures_and_stock_returns`, `S_ast_residual_momentum_factor`,
  `S_ast_roa_effect_within_stocks`, `S_bppp_bayesian_parametric_weights`,
  `S_br_quality_value_sma_crossover`, `S_characteristics_lasso_pricing`,
  `S_fama_french_anomaly_dissection`, `S_graham_number_value_screen` (+ `_tv2`),
  `S_long_term_price_reversal`, `S_micro_alpha_elastic_net`,
  `S_microcap_insider_purchase_momentum`, `S_pe_multiple_threshold_reversion`,
  `S_prism_vq_cross_section_factor`, `S_ptree_panel_tangency`, `S_sparse_basis_pursuit_sdf`,
  `S_value_momentum_everywhere`, `s_idiosyncratic_vol_puzzle`, `s_price_earnings_momentum_drift`;
  and four files that mention financials in code without declaring it (check before re-running):
  `S_ecf_bias_corrected_liquidity_premium` (+ `_tv2`), `S_effective_rank_diversification_collapse`,
  `S_robust_min_variance_hedge`. The statement moves by one bar per quarter, so the expected
  effect is small next to the event strategies.
- Their Monte Carlo verdicts and exit-search rows derive from those runs and are stale with them.

## Open items (not changed here)

- **PEAD live/backtest gap (known, NOT fixed)**: `earnings.parquet` is refreshed only by the
  16:15 ET collect. Live at 15:00 ET on D+1 therefore holds what D's collect saw and lacks every
  actual stamped after it — up to **37 %** of events by `last_updated` (an upper bound: the stamp
  is a date, not a time) — while the backtest fires on all of them. Those events never fire in
  live (the window does not revisit them). The fix is a pre-15:00 ET earnings refresh; it is not
  built. A `last_updated` filter in the strategy was rejected: backfilled history carries
  backfill-date stamps.
- **PEAD re-fire on a missing bar (known, NOT fixed)**: the window `[prev_bar, asof)` is defined on
  the price panel's own bars. If the master lacks the previous session's bar, `prev_bar` falls
  back to D-2 and a D-2 event that already fired can fire again.
- **Manual writers bypass the hold until the next assigner run (known, NOT fixed)**: the dashboard
  route in `src/channels/api/server.js` and `src/strategies/eligibility_manager.py` can still
  switch a held cell ON by hand; the hold is re-imposed at the next `activation_assigner` run.
- `S_ast_earnings_announcements_combined_with_stock_repurchases` reads the **realised** report
  date as if it were the schedule (buys 7–14 days ahead). No point-in-time scheduled-date history
  exists: `earnings_calendar.parquet` is a current snapshot (one `next_earnings_date` per ticker);
  `earnings_calendar_nasdaq.parquet` is keyed `(report_date, ticker)` with replace-on-revision and
  starts 2026-08-24. A clean fix needs an append-only snapshot log (ticker, scheduled date,
  first-seen timestamp). The same realised-date read feeds `earnings_dte` in the options aux.
- Other own readers of `earnings.parquet` use `date <= bar`
  (`S_ast_earnings_announcement_premium`, `S_pe_multiple_threshold_reversion_tv2`).
