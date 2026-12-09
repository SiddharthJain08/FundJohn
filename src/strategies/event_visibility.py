"""Same-day event visibility rule, shared by the backtest aux loader
(strategies.aux_data_loader) and the live engine (execution.engine).

A signal dated D is computed at ~15:00 ET and filled at the close of D
(`fill_model=same_close`). Dated event data — insider filings, financial
statements (by their report date) and daily news sentiment — carries no
release TIME, and an item dated D is typically published after 15:00 ET or
after the close of D. So an item dated D is visible on the first bar strictly
AFTER D: `item_date < bar_date`.

Kill switch: OPENCLAW_EVENT_SAMEDAY_VISIBLE=1 restores the pre-2026-12-09
behaviour (`item_date <= bar_date` in the backtest, no date cut in live) so
old backtest numbers can be reproduced. Unset / any other value = strict.
Read at call time. Findings: docs/superpowers/specs/2026-12-09-event-timing-lookahead.md
"""
from __future__ import annotations

import os

ENV_KEY = 'OPENCLAW_EVENT_SAMEDAY_VISIBLE'


def sameday_visible() -> bool:
    """True = legacy (an event dated D is visible on bar D)."""
    return os.environ.get(ENV_KEY, '0') == '1'
