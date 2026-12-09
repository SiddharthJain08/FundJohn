-- 176: Monte Carlo Stage 3 — provenance of a tuned parameter row.
-- n_trials: CUMULATIVE number of parameter sets ever tried for the strategy
--   (the Stage 1 verdict multiplies its luck p-values by it: a tuned run is a
--   best-of-N); kept when the row is emptied by a revert.
-- code_sha: sha1 of the strategy file's bytes when the row was set.
-- space_fingerprint: param_search.space_fingerprint of the searched PARAM_SPACE.
-- Additive + idempotent (re-applied at every bot start).
ALTER TABLE strategy_tuned_params
  ADD COLUMN IF NOT EXISTS n_trials INT,
  ADD COLUMN IF NOT EXISTS code_sha TEXT,
  ADD COLUMN IF NOT EXISTS space_fingerprint TEXT;
