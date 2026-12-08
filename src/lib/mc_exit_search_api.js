'use strict';
// Monte Carlo Stage 2 exit-search rows for GET /api/mc/exit-searches.
// Pure mapping (mapExitSearchRow) + fail-open loader. No writes.
let _warned = false;
const _num = (x) => (x == null || !Number.isFinite(Number(x)) ? null : Number(x));
const _obj = (x) => {
  if (x && typeof x === 'object') return x;
  if (typeof x === 'string') { try { const o = JSON.parse(x); return o && typeof o === 'object' ? o : {}; } catch (_) { return {}; } }
  return {};
};

function mapExitSearchRow(r) {
  const c = _obj(r && r.chosen);
  let reasons = r && r.reasons;
  if (typeof reasons === 'string') { try { reasons = JSON.parse(reasons); } catch (_) { reasons = [reasons]; } }
  return {
    strategy_id: r.strategy_id,
    decision: r.decision == null ? null : r.decision,
    applied: r.applied === true || r.applied === 'true',
    pbo: _num(r.pbo),
    stop_scale: _num(c.stop_scale),
    target_scale: _num(c.target_scale),
    baseline_sharpe: _num(c.baseline_sharpe),
    candidate_sharpe: _num(c.candidate_sharpe),
    p_improve: _num(c.p_improve),
    dsr: _num(c.dsr),
    confirm_sharpe: _num(c.confirm_sharpe),
    reasons: Array.isArray(reasons) ? reasons : [],
    computed_at: r.computed_at || null,
  };
}

async function loadExitSearches(dbQuery, days = 30) {
  const d = Math.min(Math.max(parseInt(days, 10) || 30, 1), 365);
  try {
    const r = await dbQuery(
      `SELECT strategy_id, decision, applied, pbo, chosen, reasons, computed_at
         FROM strategy_mc_searches
        WHERE stage = 'exit' AND NOT superseded
          AND computed_at >= now() - ($1::int * interval '1 day')
        ORDER BY computed_at DESC, id DESC`, [d]);
    return ((r && r.rows) || []).map(mapExitSearchRow);
  } catch (e) {
    if (!_warned) { _warned = true; console.warn(`[mc_exit_search_api] query failed (${e.message}); answering []`); }
    return [];
  }
}

module.exports = { mapExitSearchRow, loadExitSearches };
