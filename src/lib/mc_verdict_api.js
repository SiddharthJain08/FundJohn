'use strict';
// Monte Carlo verdict payload for /api/strategies (Stage 1, Task 10).
// Pure mapping (buildMcPayload) + fail-open loaders. No writes.
const { mcJudgeStrategy } = require('./promotion_service');

const _CELLS_EXCLUDED = 'ALL';
let _warned = false;
function _warnOnce(msg) {
  if (_warned) return;
  _warned = true;
  console.warn(`[mc_verdict_api] ${msg}; strategies answer with mc: null`);
}
const _true = (x) => x === true || x === 'true';
const _enforced = (r) => _true(r.enforced) || !!(r.config && _true(r.config.enforced));
const _num = (x) => (x == null || !Number.isFinite(Number(x)) ? null : Number(x));

// rows: strategy_mc_verdicts_current rows for ONE strategy.
// Returns null when there are none.
function buildMcPayload(rows) {
  if (!rows || !rows.length) return null;
  const all = rows.find(r => r.regime === _CELLS_EXCLUDED) || null;
  const cells = {};
  for (const r of rows) if (r.regime !== _CELLS_EXCLUDED) cells[r.regime] = r.verdict;
  return {
    verdict: mcJudgeStrategy(rows.map(r => r.verdict)),
    q_luck: all ? _num(all.q_luck) : null,
    p_pos: all ? _num(all.p_pos) : null,
    ci05: all ? _num(all.ci05) : null,
    ci95: all ? _num(all.ci95) : null,
    computed_at: all && all.computed_at ? all.computed_at : null,
    // rows of a run that did not gate are visible but not enforced
    enforced: all ? _enforced(all) : rows.some(_enforced),
    cells,
  };
}

// { strategy_id: payload }. Fails open ({}), logging once.
async function loadMcVerdicts(dbQuery) {
  try {
    const r = await dbQuery(
      `SELECT strategy_id, regime, verdict, q_luck, p_pos, ci05, ci95, computed_at,
              (config ->> 'enforced') = 'true' AS enforced
         FROM strategy_mc_verdicts_current`);
    const by = {};
    for (const row of (r && r.rows) || []) (by[row.strategy_id] = by[row.strategy_id] || []).push(row);
    const out = {};
    for (const [sid, rs] of Object.entries(by)) out[sid] = buildMcPayload(rs);
    return out;
  } catch (e) {
    _warnOnce(`verdict query failed (${e.message})`);
    return {};
  }
}

// Set of strategy ids whose latest APPLIED (non dry-run) gate action is 'deprecate'.
async function loadMcDeprecated(dbQuery) {
  try {
    const r = await dbQuery(
      `SELECT DISTINCT ON (strategy_id) strategy_id, action
         FROM strategy_mc_gate_actions
        WHERE dry_run = FALSE
        ORDER BY strategy_id, created_at DESC, id DESC`);
    return mcDeprecatedSet((r && r.rows) || []);
  } catch (e) {
    _warnOnce(`gate-action query failed (${e.message})`);
    return new Set();
  }
}
function mcDeprecatedSet(latestRows) {
  return new Set(latestRows.filter(x => x.action === 'deprecate').map(x => x.strategy_id));
}

module.exports = { buildMcPayload, loadMcVerdicts, loadMcDeprecated, mcDeprecatedSet };
