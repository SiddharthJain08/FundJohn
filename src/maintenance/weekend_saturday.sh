#!/usr/bin/env bash
#
# Saturday 08:00 ET — Strategy Adjustment pipeline.
# Sequenced: review -> MC exit-search backlog (Stage 2, search + record only;
# replaced critique / position-recs / backtest-coupling / proposal auto-apply)
# -> eligibility refresh -> candidate tuner -> weekly weights -> panel
# rebuild/verify -> universe-ladder sentinel. All steps WARN-and-continue.
# The weekly FULL backtest refresh is RETIRED (operator directive 2026-07-14):
# canonical metrics update when — and only when — an adjustment applies.
set -uo pipefail
cd /root/openclaw
export PYTHONPATH=src
LOG="/var/log/openclaw/weekend_saturday_$(date -u +%Y%m%d_%H%M%S).log"
mkdir -p "$(dirname "$LOG")"
DRY="${1:-}"   # pass --dry-run to skip live writes where supported
# NOTE: $DRY (--dry-run) only skips the MC exit-search step (step 2). The
# review, eligibility refresh, weekly weights, panel rebuild and ladder sentinel
# still run LIVE. Use a no-trading day if you need a fully dry run.

step() { echo "[weekend_saturday] $(date -u +%FT%TZ) >>> $*" | tee -a "$LOG"; }

step "1/6 comprehensive-review"
node src/agent/curators/run_mastermind.js --mode comprehensive-review 2>&1 | tee -a "$LOG" || step "WARN review rc=$?"

step "2/6 mc exit-search backlog (Stage 2 — replaces critique / position-recs / backtest-coupling / proposal auto-apply)"
# Search + record only (--no-apply): applies are operator-run
# (`run_mc_validation.py --exit-search SID`) until the operator enables
# auto-apply. Memory-capped scope (2-core / 8 GB box); plain nice'd command
# when systemd-run is unavailable. Non-fatal: rc is logged and the weekend
# continues. Skipped under --dry-run.
if [ -z "$DRY" ]; then
  # A transient scope needs root (the unit runs as claudebot): probe, else plain.
  if [ "$(id -u)" = 0 ] && systemd-run --scope --quiet -p MemoryMax=64M /bin/true >/dev/null 2>&1; then
    systemd-run --scope --quiet -p MemoryMax=4500M \
      nice -n 19 python3 scripts/run_mc_validation.py --exit-search-backlog --no-apply 2>&1 | tee -a "$LOG"
  else
    nice -n 19 python3 scripts/run_mc_validation.py --exit-search-backlog --no-apply 2>&1 | tee -a "$LOG"
  fi
  MC_RC=${PIPESTATUS[0]}
  [ "$MC_RC" -eq 0 ] || step "WARN mc exit-search backlog rc=$MC_RC — continuing"
else
  step "2/6 skipped (dry-run)"
fi

step "3/6 eligibility refresh (fleet re-backtest RETIRED — operator directive 2026-07-14)"
# The weekly full re-backtest (refresh_backtests.sh, 6h) is retired: canonical
# strategy_backtest_runs rows are now maintained by MC exit-search applies —
# an APPLIED candidate backtest (operator-run `--exit-search SID`) is committed
# as the new primary_window row, so metrics refresh exactly when an adjustment
# is determined helpful and never otherwise. refresh_backtests.sh remains on disk as a manual tool only.
# eligibility_assigner is kept (cheap, DB-only): it re-derives eligible_regimes
# from the newest per-regime rows.
python3 -m backtest.eligibility_assigner --all 2>&1 | tee -a "$LOG" \
  || step "WARN eligibility_assigner rc=$? — continuing on last-known eligibility"

step "3b candidate tuner (Sharpe-seeking auto-apply; operator directive 2026-07-14)"
# Runs the code-review APPLY path on CANDIDATES only (applyAndValidate
# hard-refuses live): Opus proposes a corrected implementation, an ephemeral
# re-backtest measures it, and the fix is kept ONLY if Sharpe does not
# regress (byte-revert otherwise). Runs on last-known backtests. This is
# the alteration half of the 3-weekend candidate lifecycle — Sunday
# investigates + re-offers the gate, the reaper ejects after 3 missed
# weekends. --recent-days 22 covers the full lifecycle; the low-trade union
# pulls in every <30-trade candidate regardless of age. Capped (2-core box).
node src/agent/curators/mastermind_code_review.js \
  --state candidate --recent-days 22 --include-low-trade \
  --apply --limit 12 \
  --out logs/code_review_candidate_tuner_saturday.md 2>&1 | tee -a "$LOG" \
  || step "WARN candidate-tuner rc=$?"

step "4/6 weekly strategy weights"
node src/agent/curators/weekly_live_sharpe.js 2>&1 | tee -a "$LOG" || step "WARN weights rc=$?"

step "5/6 panel rebuild + verify"
python3 -m backtest.backtest_panel --rebuild 2>&1 | tee -a "$LOG" || step "WARN panel rebuild rc=$?"
python3 - <<'PY' 2>&1 | tee -a "$LOG"
import os, psycopg2
c=psycopg2.connect(os.environ['POSTGRES_URI']); cur=c.cursor()
cur.execute("""SELECT COUNT(*) FROM strategy_backtest_panel p
               JOIN (SELECT DISTINCT ON (strategy_id) strategy_id, run_at FROM strategy_backtest_runs
                     WHERE primary_window=TRUE ORDER BY strategy_id, run_at DESC) r
                 ON r.strategy_id=p.strategy_id
              WHERE p.computed_at < r.run_at""")
stale=cur.fetchone()[0]
print(f'[weekend_saturday] panel staleness check: {stale} panels older than their run')
PY

step "6/6 universe-ladder sentinel (SP-7 Phase B — replaced legacy universe-recs 2026-06-06)"
nice -n 19 python3 scripts/check_ladder_saturday.py 2>&1 | tee -a "$LOG" || step "WARN ladder-sentinel rc=$?"

step "DONE log=$LOG"
