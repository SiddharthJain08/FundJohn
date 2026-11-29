-- 172: strategy_backtest_panel.bench_ticker (2026-11-29, operator: crypto strategies
-- carry a backtest-vs-BTC chart). backtest_panel.py now overlays a per-class
-- benchmark on the precomputed equity curve (crypto → BTC-USD buy-and-hold, else SPY
-- total return) and records WHICH bench the curve was built against, so the
-- dashboard labels the chart honestly — a crypto panel built before this change
-- still reads SPY until it is rebuilt. NULL = legacy row built against SPY.
-- Additive only (never-delete-safe).
ALTER TABLE strategy_backtest_panel ADD COLUMN IF NOT EXISTS bench_ticker TEXT;
