-- 175: Monte Carlo Stage 3 (signal-parameter search).
-- strategy_tuned_params: one searched parameter dict per strategy, merged over
-- the coded defaults by BOTH unified_backtest.run_backtest and the live loader
-- (strategies.registry.get_approved_strategies via strategies.tuned_params).
-- No row or params = '{}' ⇒ coded/registry parameters (today's behaviour).
-- strategy_tuned_param_changes: append-only audit of every set.
-- Additive + idempotent (re-applied at every bot start).
CREATE TABLE IF NOT EXISTS strategy_tuned_params (
  strategy_id TEXT PRIMARY KEY, params JSONB NOT NULL, base_run_id UUID, run_id UUID,
  set_by TEXT NOT NULL, set_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS strategy_tuned_param_changes (
  id BIGSERIAL PRIMARY KEY, strategy_id TEXT NOT NULL, before_params JSONB, after_params JSONB,
  base_run_id UUID, run_id UUID, actor TEXT NOT NULL, reason TEXT, changed_at TIMESTAMPTZ NOT NULL DEFAULT now());
