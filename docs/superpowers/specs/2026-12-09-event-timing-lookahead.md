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

1. **One rule, one switch** — `src/strategies/event_visibility.py`: an item dated D is visible on
   the first bar strictly after D. Kill switch `OPENCLAW_EVENT_SAMEDAY_VISIBLE=1` restores the old
   same-day visibility for insider, financials and sentiment together (reproduces old numbers);
   unset = strict.
2. **Backtest loader** (`src/strategies/aux_data_loader.py`): insider upper bound `bisect_left`
   (`_insider_hi`); `financials_visible()` (`available_at < ts`, or period-end `date < ts` when
   `OPENCLAW_FINANCIALS_PIT` is off); sentiment `date < ts`. `attach_available_at()` factored out
   as a pure function.
3. **Live reader** (`src/execution/engine.py::load_aux_data` — live does NOT use the backtest
   loader): `_event_lag_rows` drops insider rows dated ≥ `as_of`; `_event_lag_financials` calls the
   loader's own `attach_available_at` + `financials_visible`; `sentiment_aux.build_sentiment_aux`
   skips the row dated `as_of`. Under the kill switch live is untouched.
   - Consequence: live financials now honour the availability-date proxy (it previously served
     every row on disk) — backtest side authoritative.
   - Consequence: the 14:30 ET tier-1 insider/financials overlay no longer contributes rows dated
     today to the 15:00 compute (they are served tomorrow from the master). It still contributes
     rows dated earlier that the previous EOD collect missed.
4. **`S_earnings_sue_pead`**: window `[prev_bar, asof)` — the first equity bar strictly after the
   report date, entry at that bar's close. Half-open on the bar calendar ⇒ every event date maps
   to exactly one bar (Friday/weekend/holiday events fire on the next session; none twice, none
   skipped). The trailing SUE distribution also uses `date < asof`. SUE, thresholds, caps and
   brackets unchanged.
   - Missing actual: no `eps_actual` on file at that bar ⇒ the event never fires (not then, not
     later). Same in live and backtest. The backtest cannot know when an actual was stamped
     (`earnings.parquet.last_updated` is a revision date that later revisions overwrite), so it
     assumes every actual now on file was on file by 15:00 ET on D+1. Late stamps are a residual
     backtest-over-live optimism; a late (stale) entry is never taken.
5. **Dead `aux_data['earnings']` branches** (`S_reversal_momentum_transition_earnings`,
   `s_price_earnings_momentum_drift._compute_sue`): strictly-before-bar guard, report-date
   ordering. The key is still supplied by no loader.
6. **Operator hold** (`src/backtest/activation_assigner.py`): `pipeline_config.
   activation_operator_hold` = JSON list of `{"strategy_id", "reason", "until_run_after"}`. While
   the strategy's latest primary run has `run_at <= until_run_after` (or the field is absent) all
   regime cells are forced ineligible, audit rule `operator_hold`; a newer primary run releases
   it. Missing / malformed key ⇒ no hold (logged). Benchmark sleeves exempt. Shown on dry-run.
7. Backtest `config_json.event_sameday_visible` records the mode; a run without the key predates
   the fix.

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

- **Live earnings freshness**: `earnings.parquet` appears to be written by the ~16:15 ET collect only
  (file mtime 12-08 21:28Z when read 12-09 18:30Z — one observation). An
  after-close release whose actual is stamped after that collect is not on file at 15:00 ET on
  D+1, so live will not fire where the backtest does. A pre-15:00 ET earnings refresh closes it.
- `S_ast_earnings_announcements_combined_with_stock_repurchases` reads the **realised** report
  date as if it were the schedule (buys 7–14 days ahead). No point-in-time scheduled-date history
  exists: `earnings_calendar.parquet` is a current snapshot (one `next_earnings_date` per ticker);
  `earnings_calendar_nasdaq.parquet` is keyed `(report_date, ticker)` with replace-on-revision and
  starts 2026-08-24. A clean fix needs an append-only snapshot log (ticker, scheduled date,
  first-seen timestamp). The same realised-date read feeds `earnings_dte` in the options aux.
- Other own readers of `earnings.parquet` use `date <= bar`
  (`S_ast_earnings_announcement_premium`, `S_pe_multiple_threshold_reversion_tv2`).
