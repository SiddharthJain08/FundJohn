-- 173: Monte Carlo strategy-validation engine tables (2026-12-08).
-- strategy_mc_verdicts: one row per (strategy, regime, trade_set) verdict.
-- strategy_mc_verdicts_current: latest non-superseded row per (strategy, regime).
-- strategy_mc_gate_actions: audit of gate actions (cell_off / deprecate / resurrect).
-- strategy_mc_searches: Stage 2 grid-search records (unused until Stage 2).
-- Additive + idempotent (re-applied at every johnbot start); never deletes.
CREATE TABLE IF NOT EXISTS strategy_mc_verdicts (
    id            BIGSERIAL PRIMARY KEY,
    strategy_id   TEXT NOT NULL,
    run_id        UUID,
    regime        TEXT NOT NULL,   -- LOW_VOL|TRANSITIONING|HIGH_VOL|CRISIS|ALL
    trade_set     TEXT NOT NULL,   -- 'chosen'|'full'
    n_trades      INTEGER,
    sharpe        DOUBLE PRECISION,
    ci05          DOUBLE PRECISION,
    ci95          DOUBLE PRECISION,
    p_pos         DOUBLE PRECISION,
    p_beat_bench  DOUBLE PRECISION,
    p_timing      DOUBLE PRECISION,
    p_selection   DOUBLE PRECISION,
    p_luck        DOUBLE PRECISION,
    q_luck        DOUBLE PRECISION,
    dsr           DOUBLE PRECISION,
    verdict       TEXT NOT NULL CHECK (verdict IN ('pass','fail','insufficient','unverifiable','unsupported')),
    reasons       JSONB,
    config        JSONB,
    superseded    BOOLEAN NOT NULL DEFAULT FALSE,
    computed_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_strategy_mc_verdicts_sid_regime_ts
    ON strategy_mc_verdicts (strategy_id, regime, computed_at DESC);

CREATE OR REPLACE VIEW strategy_mc_verdicts_current AS
SELECT DISTINCT ON (strategy_id, regime) *
FROM strategy_mc_verdicts
WHERE NOT superseded
ORDER BY strategy_id, regime, computed_at DESC, id DESC;

CREATE TABLE IF NOT EXISTS strategy_mc_gate_actions (
    id          BIGSERIAL PRIMARY KEY,
    strategy_id TEXT NOT NULL,
    regime      TEXT,
    action      TEXT NOT NULL,     -- 'cell_off'|'deprecate'|'resurrect'
    verdict_id  BIGINT,
    detail      JSONB,
    dry_run     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS strategy_mc_searches (
    id          BIGSERIAL PRIMARY KEY,
    strategy_id TEXT NOT NULL,
    stage       TEXT,
    base_run_id UUID,
    grid        JSONB,
    pbo         DOUBLE PRECISION,
    chosen      JSONB,
    decision    TEXT,
    new_run_id  UUID,
    computed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
