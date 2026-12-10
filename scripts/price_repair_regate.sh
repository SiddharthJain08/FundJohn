#!/usr/bin/env bash
# scripts/price_repair_regate.sh — fleet re-gate after the 2026-12-09 price
# repair (partial-day bars) and the backtest event lag. Operator-approved
# 2026-12-10. Two modes, each meant to run as a transient systemd unit:
#
#   start   wait for the Saturday research units, rotate the fleet checkpoint
#           (every strategy becomes outstanding), then run one weekend window
#           of the resumable fleet driver. The nightly resume unit finishes
#           whatever the window leaves.
#   finish  once the fleet is done (≤ RESIDUAL_MAX strategies outstanding and
#           no driver running): universe shrink --adopt --reassign --force →
#           activation + weights → MC verdicts (--all, gating, cells_only) →
#           exit-search backlog (--no-apply). Idempotent: a stamp per step,
#           safe to fire nightly until the done marker exists.
#
# COMPUTE + ACTUATION: `finish` changes regime cells and weights book-wide.
set -u
cd /root/openclaw || exit 1
TAG=price-repair-20261213
CKPT=data/.refresh_backtests.done
ROT="${CKPT}.pre-${TAG}"
STAMP_DIR=data/.regate-${TAG}
LOG=logs/price_repair_regate_20261213.log
RESIDUAL_MAX=${RESIDUAL_MAX:-2}
say() { echo "[regate $(date -u +%FT%TZ)] $*" >> "$LOG"; }
driver_running() { pgrep -a -x node 2>/dev/null | grep -q 'refresh_backtests_resumable\.js'; }

mode="${1:-}"; shift || true
case "$mode" in
start)
  DEADLINE=""
  while [ $# -gt 0 ]; do case "$1" in --deadline) DEADLINE="$2"; shift;; *) echo "unknown arg $1" >&2; exit 2;; esac; shift; done
  [ -n "$DEADLINE" ] || { echo "--deadline required" >&2; exit 2; }
  if [ -e "$ROT" ]; then say "start: checkpoint already rotated ($ROT) — resuming the window only"
  else
    waited=0
    while systemctl is-active --quiet openclaw-sunday-research-code.service \
       || systemctl is-active --quiet openclaw-sunday-code-review.service \
       || systemctl is-active --quiet openclaw-weekend-maintenance-sun.service \
       || driver_running; do
      [ "$waited" -ge 14400 ] && { say "start: WARN research/maintenance still active after ${waited}s — proceeding"; break; }
      [ "$waited" -eq 0 ] && say "start: waiting for research / maintenance / fleet driver to finish"
      sleep 60; waited=$((waited + 60))
    done
    if driver_running; then say "start: a fleet driver is still running — NOT rotating; aborting"; exit 1; fi
    cp -p "$CKPT" "$ROT" && : > "$CKPT" || { say "start: checkpoint rotation FAILED"; exit 1; }
    [ -e "${CKPT}.failed" ] && mv "${CKPT}.failed" "${ROT}.failed"
    date -u +%FT%H:%M > "${ROT}.since"
    say "start: checkpoint rotated → $ROT ($(wc -l < "$ROT") ids); every strategy is outstanding"
  fi
  exec /bin/bash scripts/fleet_weekend_window.sh --deadline "$DEADLINE"
  ;;
finish)
  mkdir -p "$STAMP_DIR"
  [ -e "$STAMP_DIR/done" ] && exit 0
  [ -e "$ROT" ] || { say "finish: checkpoint was never rotated — nothing to finish"; exit 0; }
  if driver_running; then say "finish: fleet driver still running — not yet"; exit 0; fi
  OUT=$(node scripts/refresh_backtests_resumable.js --dry-run --resume 2>/dev/null | grep -oE 'TO RUN=[0-9]+' | head -1 | cut -d= -f2)
  if ! [[ "${OUT:-}" =~ ^[0-9]+$ ]]; then say "finish: could not read the outstanding count — not actuating"; exit 1; fi
  if [ "$OUT" -gt "$RESIDUAL_MAX" ]; then say "finish: $OUT strategies still outstanding (> $RESIDUAL_MAX) — the nightly resume continues"; exit 0; fi
  say "finish: fleet complete (outstanding=$OUT ≤ $RESIDUAL_MAX) — starting the post-fleet sequence"

  # Keep the nightly driver off the box while the sequence runs.
  TIMER=openclaw-fleet-overnight-resume.timer; timer_was=0
  if systemctl is-active --quiet "$TIMER"; then timer_was=1; systemctl stop "$TIMER"; fi
  trap '[ "$timer_was" = 1 ] && systemctl start "$TIMER"' EXIT

  step() { # step <name> <cmd...>
    local name="$1"; shift
    [ -e "$STAMP_DIR/$name" ] && { say "finish: $name already done — skipping"; return 0; }
    say "finish: $name → $*"
    nice -n 19 "$@" >> "$LOG" 2>&1; local rc=$?
    say "finish: $name rc=$rc"
    [ "$rc" -eq 0 ] && date -u +%FT%TZ > "$STAMP_DIR/$name"
    return "$rc"
  }
  export PYTHONPATH=/root/openclaw/src NUMEXPR_MAX_THREADS=1 NUMEXPR_NUM_THREADS=1
  step shrink      python3 scripts/run_universe_shrink.py --adopt --reassign --force || exit 1
  step activation  python3 src/execution/activation_apply.py --force                 || exit 1
  step mc_verdicts python3 scripts/run_mc_validation.py --all                        || exit 1
  step exit_search python3 scripts/run_mc_validation.py --exit-search-backlog --no-apply || exit 1
  date -u +%FT%TZ > "$STAMP_DIR/done"
  say "finish: RE-GATE COMPLETE"
  ;;
*) echo "usage: $0 start --deadline YYYY-MM-DDTHH:MM | finish" >&2; exit 2;;
esac
