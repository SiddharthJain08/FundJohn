-- 174: Monte Carlo Stage 2 (exit search).
-- strategy_regime_params: multiplicative stop/target scales beside the absolute
-- stop_pct/target_pct overrides (NULL ⇒ ×1; read behind OPENCLAW_BACKTEST_COUPLED_RECS
-- by execution/regime_param_override.py). strategy_mc_searches: search bookkeeping.
-- Additive + idempotent (re-applied at every bot start).
ALTER TABLE strategy_regime_params ADD COLUMN IF NOT EXISTS stop_scale DOUBLE PRECISION;
ALTER TABLE strategy_regime_params ADD COLUMN IF NOT EXISTS target_scale DOUBLE PRECISION;
ALTER TABLE strategy_mc_searches ADD COLUMN IF NOT EXISTS reasons JSONB;
ALTER TABLE strategy_mc_searches ADD COLUMN IF NOT EXISTS superseded BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE strategy_mc_searches ADD COLUMN IF NOT EXISTS applied BOOLEAN NOT NULL DEFAULT FALSE;
CREATE INDEX IF NOT EXISTS strategy_mc_searches_sid_idx ON strategy_mc_searches (strategy_id, computed_at DESC);
