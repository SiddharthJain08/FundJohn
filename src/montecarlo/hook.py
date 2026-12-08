"""Primary-run hook: a single-strategy Monte Carlo verdict after a backtest
run is committed.

Called from unified_backtest.run_backtest's `if commit:` block (every
committed run is INSERTed with primary_window=TRUE and demotes the prior
primary, so a committed run IS the strategy's primary run). Spawns
`scripts/run_mc_validation.py --strategy SID` fully detached:

  * under `systemd-run --scope -p MemoryMax=2G` when transient scopes are
    available (lib.capped_spawn.wrap_capped), always under `nice -n 19`;
  * stdin=/dev/null, stdout+stderr to logs/mc_hook_<sid>.log, close_fds,
    new session — the backtest's own pipes are never inherited, so a caller
    reading the backtest's stdout to EOF is never held open by the child;
  * never awaited, never raises (returns False and logs on any failure).

The child takes a non-blocking flock on logs/.mc_validation.lock and exits 0
when another MC validation holds it (no queueing) — see the CLI.
Kill switch: OPENCLAW_MC_ON_PRIMARY_RUN=0.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ENV = "OPENCLAW_MC_ON_PRIMARY_RUN"
MEMORY_MAX = "2G"
ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "run_mc_validation.py"
LOG_DIR = ROOT / "logs"


def hook_enabled() -> bool:
    return os.environ.get(ENV) != "0"


def build_argv(strategy_id: str, wrap=None) -> list:
    base = ["nice", "-n", "19", sys.executable or "python3", str(SCRIPT),
            "--strategy", str(strategy_id), "--from-hook"]
    if wrap is None:
        from lib.capped_spawn import wrap_capped as wrap
    argv, _cap = wrap(base, memory_max=MEMORY_MAX)
    return list(argv)


def spawn_on_primary_run(strategy_id: str, run_id=None, *, primary: bool = True,
                         popen=None, wrap=None) -> bool:
    """True when a child was spawned. Never raises."""
    try:
        if not primary or not hook_enabled():
            return False
        argv = build_argv(strategy_id, wrap=wrap)
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(strategy_id))[:120]
        with open(LOG_DIR / f"mc_hook_{safe}.log", "ab") as fh:
            (popen or subprocess.Popen)(
                argv, cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=fh,
                stderr=subprocess.STDOUT, close_fds=True, start_new_session=True)
        print(f"[mc.hook] spawned MC verdict for {strategy_id} (run {run_id})",
              file=sys.stderr, flush=True)
        return True
    except Exception as e:  # noqa: BLE001 — must never raise into the backtest
        try:
            print(f"[mc.hook] spawn skipped for {strategy_id}: {type(e).__name__}: {e}",
                  file=sys.stderr, flush=True)
        except Exception:
            pass
        return False
