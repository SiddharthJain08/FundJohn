#!/usr/bin/env bash
# Offline: syntax + grep checks only; nothing is executed.
set -e
SCRIPT="$(dirname "$0")/../src/maintenance/weekend_saturday.sh"
bash -n "$SCRIPT"
grep -q 'mode comprehensive-review' "$SCRIPT"
# Step 2 = MC exit-search backlog (Stage 2): search + record only, memory-capped.
# It replaced critique / position-recs / backtest-coupling / proposal auto-apply.
grep -q 'run_mc_validation.py --exit-search-backlog --no-apply' "$SCRIPT"
grep -q 'MemoryMax=4500M' "$SCRIPT"
grep -q 'id -u' "$SCRIPT"
if grep -Eq '^[^#]*mode critique' "$SCRIPT"; then echo "FAIL: retired step present"; exit 1; fi
if grep -Eq '^[^#]*mode position-recs' "$SCRIPT"; then echo "FAIL: retired step present"; exit 1; fi
if grep -Eq '^[^#]*execution\.backtest_coupled_recs' "$SCRIPT"; then echo "FAIL: retired step present"; exit 1; fi
if grep -Eq '^[^#]*proposal_manager --auto-apply-batch' "$SCRIPT"; then echo "FAIL: retired step present"; exit 1; fi
grep -q 'weekly_live_sharpe.js' "$SCRIPT"
grep -q 'backtest_panel --rebuild' "$SCRIPT"
# Last step = SP-7 ladder sentinel (replaced legacy universe-recs 2026-06-06).
grep -q 'check_ladder_saturday' "$SCRIPT"
# Eligibility refresh only; the weekly FULL backtest refresh is RETIRED
# (2026-07-14 operator directive). Mentions in comments are fine.
grep -q 'backtest.eligibility_assigner --all' "$SCRIPT"
if grep -Eq '^[^#]*refresh_backtests\.sh' "$SCRIPT"; then echo "FAIL: retired step present"; exit 1; fi
# The exit-search step precedes the eligibility refresh and the weights rebuild.
awk '/--exit-search-backlog/{x=NR} /eligibility_assigner --all/{e=NR} /weekly_live_sharpe.js/{w=NR} END{exit !(x && x<e && e<w)}' "$SCRIPT"
echo "OK test_weekend_saturday_dryrun"
