"""Same-day event visibility rule for the BACKTEST aux loader
(strategies.aux_data_loader). Backtest-only by operator ruling 2026-12-09.

A signal dated D is filled at the close of D (`fill_model=same_close`; live
computes ~15:00 ET). Dated event data — insider filings, financial statements
(by their report date) and daily news sentiment — carries no release TIME in
the masters, and an item dated D is often published after 15:00 ET or after
the close of D. The backtest cannot tell which items were public in time, so
it uses a conservative stand-in: an item dated D is visible on the first bar
strictly AFTER D (`item_date < bar_date`).

LIVE IS NOT LAGGED, deliberately. The live engine (execution/engine.py
load_aux_data, execution/sentiment_aux.py) reads only rows that were actually
fetched before its 15:00 ET compute — the previous EOD collect, the 14:30 ET
tier-1 overlay, the trailing-24h sentiment row written minutes before the
compute — so everything it sees was public. Live may therefore act on a
same-day item one bar EARLIER than the backtest does. That asymmetry is
intended: the backtest is conservative, never optimistic, relative to live.

Kill switch: OPENCLAW_EVENT_SAMEDAY_VISIBLE=1 restores the pre-2026-12-09
loader behaviour (`item_date <= bar_date`) so old backtest numbers can be
reproduced. Unset / any other value = strict. Read at call time. It covers
the LOADER only — not the S_earnings_sue_pead entry re-code, nor the
point-in-time guards on the dead aux_data['earnings'] branches.
Findings: docs/superpowers/specs/2026-12-09-event-timing-lookahead.md
"""
from __future__ import annotations

import os

ENV_KEY = 'OPENCLAW_EVENT_SAMEDAY_VISIBLE'


def sameday_visible() -> bool:
    """True = legacy (an event dated D is visible on backtest bar D)."""
    return os.environ.get(ENV_KEY, '0') == '1'
