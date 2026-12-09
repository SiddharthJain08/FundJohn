"""
aux_data loader — builds the per-date `aux_data` dict that HV-series options
strategies consume in their `generate_signals(prices, regime, universe, aux_data)`.

Shape it produces (matches strategy expectations):

    {
        'options': {
            'AAPL': {
                'iv_rank': 62.3, 'iv30': 0.32, 'near_iv': 0.32, 'far_iv': 0.36,
                'iv_spread': 0.04, 'ts_ratio': 1.125, 'skew_20d': 0.058,
                'vrp': 0.08, 'vrp_zscore': 1.2,
                'pc_ratio': 0.33, 'unusual_flow': 0,
                'rv_20': 0.24, 'last_price': 270.23,
                'earnings_dte': 14,     # if available
            }, ...
        },
    }

Event timing (2026-12-09, BACKTEST-ONLY): insider filings, financial statements
and news sentiment dated D are served from the first bar strictly AFTER D. A
bar-D signal fills at D's close; these items carry no release time and are
often published after the 15:00 ET compute or after the close, so the strict
cut is the backtest's conservative stand-in for the unknown release time.
The LIVE engine is NOT lagged: it reads only rows fetched before its 15:00 ET
compute (EOD collect, 14:30 ET tier-1 overlay, trailing-24h sentiment row), so
it may act on a same-day item one bar earlier than this loader allows — a
deliberate backtest-conservative asymmetry (strategies/event_visibility.py).
One kill switch, OPENCLAW_EVENT_SAMEDAY_VISIBLE=1, restores the old same-day
visibility for all three here (reproduces pre-2026-12-09 backtests); it does
not touch strategy code. Macro already uses a strict release-lag cut.

Usage from auto_backtest.py:

    from strategies.aux_data_loader import load_aux_data
    aux = load_aux_data('2024-06-17')   # panel-backed, lazy-cached
    signals = strategy.generate_signals(prices, regime, universe, aux_data=aux)
"""
from __future__ import annotations
import bisect
import logging
import os
import sys
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Optional

import pandas as pd

try:
    from strategies.event_visibility import sameday_visible as _event_sameday_visible
except ImportError:  # imported as src.strategies.aux_data_loader
    from src.strategies.event_visibility import sameday_visible as _event_sameday_visible

ROOT = Path(__file__).resolve().parent.parent.parent
AGG_PATH = ROOT / 'data' / 'master' / 'options_aggregates_enriched.parquet'
EARNINGS_PATH = ROOT / 'data' / 'master' / 'earnings.parquet'
VOL_INDICES_PATH = ROOT / 'data' / 'master' / 'vol_indices.parquet'
MACRO_PATH = ROOT / 'data' / 'master' / 'macro.parquet'
FINANCIALS_PATH = ROOT / 'data' / 'master' / 'financials.parquet'
INSIDER_PATH = ROOT / 'data' / 'master' / 'insider.parquet'
SENTIMENT_PATH = ROOT / 'data' / 'master' / 'sentiment.parquet'
PRICES_30M_PATH = ROOT / 'data' / 'master' / 'prices_30m.parquet'

# Trailing calendar-day window of 30-minute bars served per bar. cohort_base
# only needs today's bars plus the trailing ~10 SPY opening bars.
PRICES_30M_LOOKBACK_DAYS = 30

log = logging.getLogger(__name__)

_AGG_DF: Optional[pd.DataFrame] = None
_EARNINGS_DF: Optional[pd.DataFrame] = None
_VOL_INDICES_DF: Optional[pd.DataFrame] = None
_MACRO_SERIES: Optional[dict] = None
_FIN_DF: Optional[pd.DataFrame] = None
_FIN_AVAIL_DF: Optional[pd.DataFrame] = None
_SENT_DF = None
_P30_DF: Optional[pd.DataFrame] = None

# camelCase aliases MUST mirror engine.py load_aux_data exactly — strategies
# read the FMP-style names (S10_quality_value, S_bankruptcy_risk_anomaly).
_FIN_CAMEL_ALIASES = {
    'returnOnEquity':           'roe',
    'returnOnInvestedCapital':  'roic',
    'grossProfitMargin':        'gross_margin',
    'debtEquityRatio':          'debt_equity_ratio',
    'enterpriseValueMultiple':  'ev_ebitda',
    'priceToFreeCashFlowsRatio': 'p_fcf_ratio',
    'totalAssets':              'total_assets',
    'totalLiabilities':         'total_liabilities',
    'retainedEarnings':         'retained_earnings',
    'workingCapital':           'working_capital',
    'operatingIncome':          'operating_income',
    'marketCap':                'market_cap',
    'netIncome':                'net_income',
}
SENTIMENT_FIELDS = ['news_count_24h', 'news_mean_score', 'news_finbert_pos',
                    'news_finbert_neu', 'news_finbert_neg']
# News sentiment decays fast; do not serve a score older than this (avoids stale-data signals).
SENTIMENT_MAX_AGE_DAYS = 7


def _load_panel() -> pd.DataFrame:
    """Load enriched aggregates once into module-level cache."""
    global _AGG_DF
    if _AGG_DF is not None:
        return _AGG_DF
    if not AGG_PATH.exists():
        log.warning('aux_data_loader: %s missing — returning empty panel', AGG_PATH)
        _AGG_DF = pd.DataFrame()
        return _AGG_DF
    df = pd.read_parquet(AGG_PATH)
    df['date'] = pd.to_datetime(df['date'])
    _AGG_DF = df
    log.info('aux_data_loader: panel loaded rows=%d tickers=%d dates=%d',
             len(df), df['ticker'].nunique(), df['date'].nunique())
    return df


def _load_earnings() -> pd.DataFrame:
    global _EARNINGS_DF
    if _EARNINGS_DF is not None:
        return _EARNINGS_DF
    if not EARNINGS_PATH.exists():
        _EARNINGS_DF = pd.DataFrame()
        return _EARNINGS_DF
    e = pd.read_parquet(EARNINGS_PATH)
    # Expected schema: ticker, date (report date) — may have extras
    for c in ('date', 'report_date', 'earnings_date'):
        if c in e.columns:
            e['date'] = pd.to_datetime(e[c], errors='coerce')
            break
    _EARNINGS_DF = e[['ticker', 'date']].dropna() if 'date' in e.columns else pd.DataFrame()
    return _EARNINGS_DF


FIELDS = [
    'iv_front', 'iv_back', 'term_slope', 'otm_put_iv', 'otm_call_iv', 'skew',
    'put_call_vol_ratio', 'contracts_liquid', 'spot',
    'rv_20', 'vrp', 'iv_rank', 'vrp_zscore',
    'pc_ratio', 'iv_spread', 'ts_ratio', 'near_iv', 'far_iv', 'iv30',
    'unusual_flow',
    'gamma_atm', 'theta_atm', 'gex',
    'iv_centroid_delta', 'surface_premium',
    'iv_rank_history', 'hv20_history', 'vrp_history', 'pc_ratio_history',
    'volume',
    # options_surface v2 (spec 2026-09-04 A.4/B.2)
    'iv90', 'iv_25d_put_30d', 'iv_25d_call_30d', 'skew_25d_30d', 'rr_25d_30d', 'skew_20d',
    'expiry_date', 'n_expiries_fit', 'n_strikes_30d', 'options_features_version',
    'max_pain', 'pcr_oi', 'oi_session',
    # options_surface v3 (spec 2026-09-06 A.3)
    'mfiv_30d', 'mfiv_90d', 'mf_tail_premium_30d',
    'rn_skew_30d', 'rn_kurt_30d', 'rn_p_dn10_30d', 'rn_p_up10_30d',
    # amendment 2026-09-06 §H: thin-chain fallback
    'iv30_source', 'n_expiries_atm',
]

# Any `earnings_dte` beyond this gets suppressed — the earnings parquet
# is sparse; distant dates are usually stale/placeholder rather than real.
EARNINGS_DTE_MAX = 90


@lru_cache(maxsize=512)
def _day_slice(date_str: str) -> dict[str, dict]:
    """Return {ticker: {field: value, ...}} for a single date. Cached."""
    panel = _load_panel()
    if panel.empty:
        return {}
    ts = pd.to_datetime(date_str)
    day = panel[panel['date'] == ts]
    if day.empty:
        # Fall back to the most recent prior date (stale-but-best-available).
        # 2026-08-07: this fallback made a 3-month aggregates freeze SILENT —
        # every bar after the panel's max date was served the frozen last slice
        # and the backtest scored strategies on a dead options surface. Make
        # staleness loud, and (opt-in) refuse it: with
        # OPENCLAW_BT_OPTIONS_MAX_STALE_DAYS=N set, a slice more than N days
        # older than the requested bar is treated as MISSING (strategies see no
        # options aux and stand down) instead of silently stale.
        prior = panel[panel['date'] <= ts]
        if prior.empty:
            return {}
        last_ts = prior['date'].max()
        stale_days = (ts - last_ts).days
        _max_stale = os.environ.get('OPENCLAW_BT_OPTIONS_MAX_STALE_DAYS')
        if stale_days > 5:
            log.warning('aux_data_loader: options aggregates STALE for %s — '
                        'serving %s (%d days old)%s', date_str,
                        last_ts.date(), stale_days,
                        '' if not _max_stale else f' [max_stale={_max_stale}]')
        if _max_stale:
            try:
                if stale_days > int(_max_stale):
                    return {}
            except ValueError:
                pass
        day = panel[panel['date'] == last_ts]

    earn = _load_earnings()
    earn_map: dict[str, float] = {}
    if not earn.empty:
        future = earn[earn['date'] > ts]
        nearest = (future.sort_values('date').drop_duplicates('ticker'))
        nearest['dte'] = (nearest['date'] - ts).dt.days
        earn_map = dict(zip(nearest['ticker'], nearest['dte']))

    out: dict[str, dict] = {}
    for row in day.itertuples(index=False):
        sid: dict = {}
        for f in FIELDS:
            if hasattr(row, f):
                v = getattr(row, f)
                if v is not None and not (isinstance(v, float) and pd.isna(v)):
                    sid[f] = v
        if hasattr(row, 'spot') and row.spot is not None and not pd.isna(row.spot):
            sid['last_price'] = row.spot
        dte = earn_map.get(row.ticker)
        if dte is not None and dte <= EARNINGS_DTE_MAX:
            sid['earnings_dte'] = int(dte)
        out[row.ticker] = sid
    return out


# How far back to include insider transactions in a backtest slice.
# S12_insider uses lookback_days=20 trading days * 1.5 calendar buffer = 30 days.
# We supply a 45-day window so strategies with larger lookbacks are still covered.
INSIDER_SLICE_DAYS = 45
INSIDER_LONG_DAYS = 450   # 15 months — Stage 2 classifier window for S15

# Module-level caches for insider index structures.
# _INSIDER_DATE_INDEX: sorted list of date strings that have transactions.
# _INSIDER_BY_DATE:    {date_str: {ticker: [txn_dicts]}} — one dict per calendar date.
_INSIDER_DATE_INDEX: Optional[list] = None
_INSIDER_BY_DATE: Optional[dict] = None


def _build_insider_index() -> None:
    """Load insider.parquet and build a binary-searchable date index.

    This replaces per-call pandas filtering with a single parse pass +
    O(log n) date lookups. Building takes ~0.3s; a full 3700-bar backtest
    sweep of all slices takes <1s total (vs ~40s with per-bar filtering).
    """
    global _INSIDER_DATE_INDEX, _INSIDER_BY_DATE
    if _INSIDER_DATE_INDEX is not None:
        return
    if not INSIDER_PATH.exists():
        log.warning('aux_data_loader: %s missing — insider_txns will be empty', INSIDER_PATH)
        _INSIDER_DATE_INDEX = []
        _INSIDER_BY_DATE = {}
        return
    try:
        ins = pd.read_parquet(INSIDER_PATH)
        # Use to_dict('records') for vectorized loading — 50x faster than iterrows().
        ins['_dp_str'] = pd.to_datetime(ins['date'], errors='coerce').dt.strftime('%Y-%m-%d')
        ins = ins.dropna(subset=['_dp_str'])
        # Project the parquet columns we surface to strategies. role +
        # shares_owned_after are required by S15's Stage 3 conviction filter
        # (C-suite role check + personal-stake calculation); their absence
        # silently blocks every S15 signal on real data.
        projected_cols = ['ticker', '_dp_str', 'date', 'transaction_type',
                          'insider_name', 'net_value', 'shares']
        for opt_col in ('role', 'shares_owned_after'):
            if opt_col in ins.columns:
                projected_cols.append(opt_col)
        records = ins[projected_cols].to_dict('records')
        # Group by calendar date of transaction for binary-search index.
        by_date: dict = defaultdict(lambda: defaultdict(list))
        for r in records:
            ds = r['_dp_str']
            # Store transactionDate as pd.Timestamp rather than str so downstream
            # strategies that call `pd.to_datetime(txn['transactionDate'])` get a
            # near-zero-cost conversion (Timestamp→Timestamp = 0.3µs vs str = 220µs).
            # This eliminates a major backtest bottleneck when 344 tickers each have
            # ~30 transactions to filter per bar.
            try:
                txn_ts = pd.Timestamp(ds)
            except Exception:
                txn_ts = ds  # fallback to string if parsing fails
            role_raw = r.get('role')
            after_raw = r.get('shares_owned_after')
            txn = {
                'transactionDate': txn_ts,
                'transactionType': str(r.get('transaction_type', '') or ''),
                'reportingName':   str(r.get('insider_name', '') or ''),
                'value':           float(r.get('net_value', 0) or 0),
                'shares':          float(r.get('shares', 0) or 0),
                'role':            str(role_raw) if role_raw is not None and not pd.isna(role_raw) else None,
                'sharesOwnedAfter': float(after_raw) if after_raw is not None and not pd.isna(after_raw) else None,
            }
            by_date[ds][str(r.get('ticker', ''))].append(txn)
        _INSIDER_DATE_INDEX = sorted(by_date.keys())
        _INSIDER_BY_DATE = {d: dict(tickers) for d, tickers in by_date.items()}
        log.info('aux_data_loader: insider index built date_count=%d tickers=%d rows=%d',
                 len(_INSIDER_DATE_INDEX),
                 sum(len(v) for v in _INSIDER_BY_DATE.values()),
                 len(ins))
    except Exception as exc:
        log.warning('aux_data_loader: failed to build insider index: %s', exc)
        _INSIDER_DATE_INDEX = []
        _INSIDER_BY_DATE = {}


def _insider_hi(date_str: str) -> int:
    """Exclusive upper index into _INSIDER_DATE_INDEX for bar `date_str`.
    Strict (default): filings dated < bar (bisect_left) — a filing dated D is
    first served on the bar after D. OPENCLAW_EVENT_SAMEDAY_VISIBLE=1: <= bar.
    NB the callers are lru_cached per date, so the flag is effectively read
    once per process (tests must cache_clear())."""
    if _event_sameday_visible():
        return bisect.bisect_right(_INSIDER_DATE_INDEX, date_str)
    return bisect.bisect_left(_INSIDER_DATE_INDEX, date_str)


@lru_cache(maxsize=None)
def _insider_slice(date_str: str) -> dict:
    """Return insider_txns for the INSIDER_SLICE_DAYS window ending on date_str
    (exclusive of date_str itself unless OPENCLAW_EVENT_SAMEDAY_VISIBLE=1).

    Uses a binary-searchable date index so the entire 3700-bar backtest
    window can be served in <1s total (vs ~40s with per-bar pandas filtering).

    Returns {ticker: [{transactionDate, transactionType, reportingName, value, shares}]}
    matching the shape engine.py's load_aux_data() produces.

    Result is cached indefinitely (maxsize=None) to eliminate redundant
    recomputation across the backtest simulation loop.
    """
    _build_insider_index()
    if not _INSIDER_DATE_INDEX:
        return {}
    ts = pd.to_datetime(date_str)
    cutoff_str = str((ts - pd.Timedelta(days=INSIDER_SLICE_DAYS)).date())
    lo = bisect.bisect_left(_INSIDER_DATE_INDEX, cutoff_str)
    hi = _insider_hi(date_str)
    if lo >= hi:
        return {}
    merged: dict = defaultdict(list)
    for i in range(lo, hi):
        d = _INSIDER_DATE_INDEX[i]
        for ticker, txns in _INSIDER_BY_DATE[d].items():
            merged[ticker].extend(txns)
    return dict(merged)


@lru_cache(maxsize=None)
def _insider_long_slice(date_str: str) -> dict:
    """Return insider history for the INSIDER_LONG_DAYS window ending on date_str.

    Mirrors _insider_slice's structure but with a 15-month window for S15's
    opportunistic-vs-routine classifier. Returns the same per-txn dict shape:
    {ticker: [{transactionDate, transactionType, reportingName, value,
              shares, sharesOwnedAfter, pricePerShare}]}.

    Cached indefinitely (lru_cache maxsize=None) — same pattern as
    _insider_slice. Caller is expected to slice further by sub-window
    (e.g. t-15 to t-3 months) inside the strategy.
    """
    _build_insider_index()
    if not _INSIDER_DATE_INDEX:
        return {}
    ts = pd.to_datetime(date_str)
    cutoff_str = str((ts - pd.Timedelta(days=INSIDER_LONG_DAYS)).date())
    lo = bisect.bisect_left(_INSIDER_DATE_INDEX, cutoff_str)
    hi = _insider_hi(date_str)
    if lo >= hi:
        return {}
    merged: dict = defaultdict(list)
    for d in _INSIDER_DATE_INDEX[lo:hi]:
        for ticker, txns in _INSIDER_BY_DATE.get(d, {}).items():
            merged[ticker].extend(txns)
    return dict(merged)


def _load_vol_indices() -> pd.DataFrame:
    global _VOL_INDICES_DF
    if _VOL_INDICES_DF is not None:
        return _VOL_INDICES_DF
    if not VOL_INDICES_PATH.exists():
        _VOL_INDICES_DF = pd.DataFrame()
        return _VOL_INDICES_DF
    df = pd.read_parquet(VOL_INDICES_PATH)
    df['date'] = pd.to_datetime(df['date'])
    _VOL_INDICES_DF = df.sort_values('date').reset_index(drop=True)
    return _VOL_INDICES_DF


def _vol_indices_slice(date_str: str) -> dict:
    """Return {vix_close, vvix_close, vix9d_close} for a given date.
    Falls back to most recent prior date when the requested date isn't a
    market session (weekends, holidays). Returns {} if the parquet is empty
    or the date is before the earliest available row."""
    df = _load_vol_indices()
    if df.empty:
        return {}
    ts = pd.to_datetime(date_str)
    prior = df[df['date'] <= ts]
    if prior.empty:
        return {}
    row = prior.iloc[-1]
    out = {}
    for col in ('vix_close', 'vvix_close', 'vix9d_close'):
        if col in df.columns:
            v = row.get(col)
            if v is not None and not (isinstance(v, float) and pd.isna(v)):
                out[col] = float(v)
    return out


def _load_prices_30m() -> pd.DataFrame:
    """Load prices_30m.parquet once (columns/dtypes as stored). Adds a parsed
    ``_date`` Timestamp column (from the string ``date``) used only for slicing;
    the frame is sorted by it. Missing/empty file -> cached empty frame."""
    global _P30_DF
    if _P30_DF is not None:
        return _P30_DF
    if not PRICES_30M_PATH.exists():
        _P30_DF = pd.DataFrame()
        return _P30_DF
    df = pd.read_parquet(PRICES_30M_PATH)
    if df.empty or 'date' not in df.columns:
        _P30_DF = pd.DataFrame()
        return _P30_DF
    df['_date'] = pd.to_datetime(df['date'])
    sort_cols = ['_date', 'datetime'] if 'datetime' in df.columns else ['_date']
    _P30_DF = df.sort_values(sort_cols, kind='stable').reset_index(drop=True)
    return _P30_DF


def _prices_30m_slice(date_str: str) -> pd.DataFrame:
    """Point-in-time 30-minute bars: session ``date`` in
    [date_str - PRICES_30M_LOOKBACK_DAYS, date_str], no look-ahead. Returns a
    copy with the stored columns (``_date`` helper dropped); empty if none."""
    df = _load_prices_30m()
    if df.empty:
        return pd.DataFrame()
    hi = pd.to_datetime(date_str)
    lo = hi - pd.Timedelta(days=PRICES_30M_LOOKBACK_DAYS)
    dates = df['_date']
    sub = df[(dates <= hi) & (dates >= lo)]
    if sub.empty:
        return pd.DataFrame()
    return sub.drop(columns=['_date']).reset_index(drop=True)


def _load_macro_series() -> dict:
    """{series_name: pd.Series(DatetimeIndex → value)} — full history, cached.

    Mirrors engine.py's live aux['macro'] construction exactly (macro.parquet
    long format date/series/value → per-series sorted Series). Strategies like
    S_tr_01_vvix_early_warning consume aux_data['macro']['VVIX'] as a SERIES
    (63-day z-window); the scalar vol_indices day-slice above cannot serve
    that — which made every macro-series strategy backtest-blind until
    2026-07-03.
    """
    global _MACRO_SERIES
    if _MACRO_SERIES is not None:
        return _MACRO_SERIES
    if not MACRO_PATH.exists():
        log.warning('aux_data_loader: %s missing — macro series unavailable', MACRO_PATH)
        _MACRO_SERIES = {}
        return _MACRO_SERIES
    try:
        mac = pd.read_parquet(MACRO_PATH)
        if mac.empty or not {'date', 'series', 'value'}.issubset(mac.columns):
            log.warning('aux_data_loader: macro.parquet empty/malformed — unavailable')
            _MACRO_SERIES = {}
            return _MACRO_SERIES
        mac['date'] = pd.to_datetime(mac['date'])
        _MACRO_SERIES = {
            name: grp.set_index('date')['value'].sort_index().dropna()
            for name, grp in mac.groupby('series')
        }
        log.info('aux_data_loader: macro loaded series=%s', sorted(_MACRO_SERIES))
    except Exception as e:  # noqa: BLE001 — aux is best-effort, never fatal
        log.warning('aux_data_loader: macro load failed (%s) — unavailable', e)
        _MACRO_SERIES = {}
    return _MACRO_SERIES


# ── Macro point-in-time availability (six-repo D1b) ──────────────────────────
# macro.parquet's `date` is the OBSERVATION date. Several series are published
# well after it (INDPRO is stamped the 1st of its month, released ~6 weeks
# later), so cutting at the observation date is look-ahead. `available_at =
# date + MACRO_RELEASE_LAG_DAYS[series]` (calendar days). STRICT after_close
# rule (controller ruling, == asof_align same_day='after_close'): a row is
# visible on bar `as_of` iff available_at < as_of, i.e. obs date <= as_of -
# lag - 1 day. Live timing: FRED H.15 for day D posts ~16:00 ET on D+1 and our
# ingest runs 17:45 ET, so the 15:00 ET compute first sees D on the D+2 bar; an
# inclusive (<=) rule would leave a one-day look-ahead. Applies to every
# series, lag 0 included (a same-day close is not visible at the 15:00 compute
# of that day's bar... it first appears the next bar). Served Series keep
# their observation-date index.
# Rationale (coordinator ruling 1, amending the spec's INDPRO 45 / daily FRED 1):
#  - DEXUSEU/DEXJPUS/DTWEXBGS (Fed H.10) come out in a weekly Monday release:
#    a Friday obs is public ~3 d later, a Monday obs ~7 d later; 7 is the
#    conservative bound. DCOILWTICO is the EIA spot series, published weekly.
#  - INDPRO (Fed G.17) is released ~45-47 d after its 1st-of-month obs date;
#    48 is a safe upper bound.
#  - VIX family is 0: same-bar close, the same convention as the price bar.
#  - Unmapped series get MACRO_DEFAULT_LAG_DAYS (0) plus a one-time WARN.
MACRO_RELEASE_LAG_DAYS: dict[str, int] = {
    # CBOE vol-index closes: same-bar close, like the price bar (spec silent)
    'VIX': 0, 'VIX3M': 0, 'VIX9D': 0, 'VVIX': 0,
    # FRED daily (spec: "daily FRED series: 1")
    'DGS1MO': 1, 'DGS3MO': 1, 'DGS6MO': 1, 'DGS1': 1, 'DGS2': 1, 'DGS5': 1,
    'DGS10': 1, 'DGS30': 1, 'DTB3': 1, 'T10Y2Y': 1, 'T10Y3M': 1, 'DFF': 1,
    'SOFR': 1, 'BAMLH0A0HYM2': 1, 'BAMLC0A0CM': 1,
    # Daily observations published WEEKLY (coordinator ruling 1)
    'DEXUSEU': 7, 'DEXJPUS': 7, 'DTWEXBGS': 7,   # Fed H.10: weekly Monday release
    'DCOILWTICO': 7,                              # EIA spot prices: weekly release
    # NY Fed reference rates: published ~08:00 ET next business day
    'NYFED_SOFR': 1, 'NYFED_EFFR': 1, 'NYFED_OBFR': 1, 'NYFED_TGCR': 1, 'NYFED_BGCR': 1,
    # Monthly, observation dated the 1st
    'INDPRO': 48,   # Fed G.17 ~ 45-47 d after the 1st-of-month obs date (ruling 1; spec said 45)
    'CPIAUCSL': 45, 'UNRATE': 40, 'PAYEMS': 40, 'GDP': 90,   # spec values; not ingested today
}
MACRO_DEFAULT_LAG_DAYS = 0

_MACRO_PIT_ANNOUNCED = False
_AVAIL_FRAMES: dict = {}


def _macro_pit_enabled() -> bool:
    """OPENCLAW_MACRO_PIT=1 selects the availability-date macro cut. Unset (or
    any other value) keeps the legacy observation-date cut, byte-identical."""
    return os.environ.get('OPENCLAW_MACRO_PIT', '0') == '1'


def macro_release_lag(series: str) -> int:
    """Release lag in calendar days for a macro series (unmapped => 0)."""
    return MACRO_RELEASE_LAG_DAYS.get(series, MACRO_DEFAULT_LAG_DAYS)


def _reset_macro_caches() -> None:
    """Clear the macro series cache and the derived availability frame
    (test-fixture convenience; they must be busted together)."""
    global _MACRO_SERIES
    _MACRO_SERIES = None
    _AVAIL_FRAMES.pop('macro', None)


def _announce_macro_pit(full: dict) -> None:
    global _MACRO_PIT_ANNOUNCED
    if _MACRO_PIT_ANNOUNCED:
        return
    _MACRO_PIT_ANNOUNCED = True
    unmapped = sorted(n for n in full if n not in MACRO_RELEASE_LAG_DAYS)
    if unmapped:
        print(f"[macro_pit] WARN unmapped={','.join(unmapped)} lag={MACRO_DEFAULT_LAG_DAYS}",
              file=sys.stderr)
    else:
        print(f"[macro_pit] on series={len(full)} mapped={len(full)} unmapped=-",
              file=sys.stderr)


def available_at_frame(kind: str) -> pd.DataFrame:
    """Availability frame for an aux kind, module-cached.

    'macro': long date, series, value, available_at (= date + release lag).
    'financials': ``_financials_with_availability()``.
    'insider': ticker, date, available_at (= filing date = date).
    'options': aggregates panel + available_at (= build date = date).
    The per-ticker dicts strategies receive never carry ``available_at``."""
    if kind not in ('macro', 'financials', 'insider', 'options'):
        raise ValueError(f'unknown available_at kind: {kind!r}')
    if kind == 'financials':
        return _financials_with_availability()
    if kind in _AVAIL_FRAMES:
        return _AVAIL_FRAMES[kind]
    if kind == 'macro':
        parts = []
        for name, ser in _load_macro_series().items():
            f = ser.rename('value').rename_axis('date').reset_index()
            f['series'] = name
            f['available_at'] = f['date'] + pd.Timedelta(days=macro_release_lag(name))
            parts.append(f[['date', 'series', 'value', 'available_at']])
        df = (pd.concat(parts, ignore_index=True) if parts else
              pd.DataFrame({'date': pd.Series(dtype='datetime64[ns]'),
                            'series': pd.Series(dtype=object),
                            'value': pd.Series(dtype=float),
                            'available_at': pd.Series(dtype='datetime64[ns]')}))
    elif kind == 'insider':
        if INSIDER_PATH.exists():
            ins = pd.read_parquet(INSIDER_PATH, columns=['ticker', 'date'])
            ins['date'] = pd.to_datetime(ins['date'], errors='coerce')
            df = ins.dropna(subset=['date']).reset_index(drop=True)
        else:
            df = pd.DataFrame({'ticker': pd.Series(dtype=object),
                               'date': pd.Series(dtype='datetime64[ns]')})
        df['available_at'] = df['date']
    else:  # options
        # NOTE: copies the WHOLE aggregates panel; narrow (columns/date range)
        # before any production caller uses this.
        df = _load_panel().copy()
        if 'date' in df.columns:
            df['available_at'] = df['date']
        else:
            df['available_at'] = pd.Series(dtype='datetime64[ns]')
    _AVAIL_FRAMES[kind] = df
    return df


def _macro_slice(date_str: str) -> dict:
    """Point-in-time macro: each series truncated to rows <= date (no
    look-ahead). Empty dict when macro.parquet is absent (fail-open —
    strategies already guard on missing macro).

    OPENCLAW_MACRO_PIT=1 cuts on the AVAILABILITY date instead: rows with
    observation date <= date - MACRO_RELEASE_LAG_DAYS[series] - 1 day (see the table
    above). The served Series keep their observation-date index."""
    full = _load_macro_series()
    if not full:
        return {}
    ts = pd.to_datetime(date_str)
    out = {}
    if _macro_pit_enabled():
        _announce_macro_pit(full)
        for name, s in full.items():
            cut = s.loc[:ts - pd.Timedelta(days=macro_release_lag(name) + 1)]
            if len(cut):
                out[name] = cut
        return out
    for name, s in full.items():
        cut = s.loc[:ts]
        if len(cut):
            out[name] = cut
    return out


def _load_financials() -> pd.DataFrame:
    global _FIN_DF
    if _FIN_DF is not None:
        return _FIN_DF
    if not FINANCIALS_PATH.exists():
        log.warning('aux_data_loader: %s missing — financials unavailable', FINANCIALS_PATH)
        _FIN_DF = pd.DataFrame()
        return _FIN_DF
    try:
        df = pd.read_parquet(FINANCIALS_PATH)
        df['date'] = pd.to_datetime(df['date'])
        _FIN_DF = df.sort_values('date')
        log.info('aux_data_loader: financials loaded rows=%d tickers=%d',
                 len(df), df['ticker'].nunique())
    except Exception as e:  # noqa: BLE001 — aux is best-effort, never fatal
        log.warning('aux_data_loader: financials load failed (%s)', e)
        _FIN_DF = pd.DataFrame()
    return _FIN_DF


def _reset_financials_caches() -> None:
    """Clear every module-level cache `_financials_slice` depends on
    (`_FIN_DF`, `_EARNINGS_DF`, `_FIN_AVAIL_DF`). Test-fixture convenience —
    the three must be busted together whenever a test swaps
    `FINANCIALS_PATH`/`EARNINGS_PATH`, since `_FIN_AVAIL_DF` is derived from
    the other two."""
    global _FIN_DF, _EARNINGS_DF, _FIN_AVAIL_DF
    # 'financials' is never stored in _AVAIL_FRAMES (served by
    # _financials_with_availability); this pop is a harmless no-op kept for safety.
    _AVAIL_FRAMES.pop('financials', None)
    _AVAIL_FRAMES.pop('options', None)
    _FIN_DF = None
    _EARNINGS_DF = None
    _FIN_AVAIL_DF = None


# ── Point-in-time fundamentals availability (spec 2026-09-12 §A1) ────────────
# financials.parquet's `date` is the FMP statement PERIOD END, not a filing
# date (src/pipeline/backfillers/fmp.py::build_financial_rows stores no filing
# date), so slicing on it lets a backtest bar read numbers that were not public
# for weeks — look-ahead the live path cannot have. `available_at` is the first
# earnings report date in earnings.parquet STRICTLY AFTER the period end and
# within FINANCIALS_PIT_MAX_LAG_DAYS; with no such row it is period end +
# FINANCIALS_PIT_FALLBACK_DAYS (the SEC 10-Q deadline neighbourhood).
FINANCIALS_PIT_MAX_LAG_DAYS = 120
FINANCIALS_PIT_FALLBACK_DAYS = 60


def _financials_pit_enabled() -> bool:
    """OPENCLAW_FINANCIALS_PIT=1 selects the availability-date slice. Unset (or
    any other value) keeps the legacy period-end slice, byte-identical."""
    return os.environ.get('OPENCLAW_FINANCIALS_PIT', '0') == '1'


def attach_available_at(fin: pd.DataFrame, earn: pd.DataFrame) -> pd.DataFrame:
    """`fin` plus an ``available_at`` datetime64 column (spec 2026-09-12 §A1):
    the first earnings report date STRICTLY AFTER the period end within
    FINANCIALS_PIT_MAX_LAG_DAYS, else period end + FINANCIALS_PIT_FALLBACK_DAYS.
    Pure (no module state); used by _financials_with_availability only."""
    df = fin.copy()
    df['date'] = pd.to_datetime(df['date'])
    if earn is None or earn.empty or 'date' not in earn.columns:
        df['available_at'] = df['date'] + pd.Timedelta(days=FINANCIALS_PIT_FALLBACK_DAYS)
    else:
        # dropna: a null period-end (collector can write one — collector.js
        # store.js) must not reach merge_asof, which raises ValueError on a
        # NaT left key. Legacy silently drops such rows via `date <= ts`;
        # dropping them from `keys` only (not `df`) preserves that — the row
        # gets no `report_date` match, `available_at` falls back to
        # `NaT + 60d` = NaT, and `available_at <= ts` is False, hiding it
        # exactly as legacy does. "aux is best-effort, never fatal."
        keys = (df[['ticker', 'date']].drop_duplicates().dropna(subset=['date'])
                  .sort_values('date', kind='mergesort').reset_index(drop=True))
        right = earn[['ticker', 'date']].dropna().rename(columns={'date': 'report_date'})
        right['report_date'] = pd.to_datetime(right['report_date'])
        right = right.sort_values('report_date', kind='mergesort').reset_index(drop=True)
        matched = pd.merge_asof(
            keys, right, left_on='date', right_on='report_date', by='ticker',
            direction='forward', allow_exact_matches=False,
            tolerance=pd.Timedelta(days=FINANCIALS_PIT_MAX_LAG_DAYS))
        # Merge back onto `df` under a name that cannot already exist on it —
        # financials.parquet may one day gain its own `report_date` (or even
        # `available_at`) column (CLAUDE.md: columns may be added at any
        # time), and merging two same-named columns would otherwise
        # pandas-suffix them (`_x`/`_y`) and silently break the `df['...']`
        # lookup below instead of erroring loudly or, worse, quietly reading
        # the wrong one.
        matched = matched[['ticker', 'date', 'report_date']].rename(
            columns={'report_date': '_pit_report_date'})
        df = df.merge(matched, on=['ticker', 'date'], how='left')
        df['available_at'] = df['_pit_report_date'].fillna(
            df['date'] + pd.Timedelta(days=FINANCIALS_PIT_FALLBACK_DAYS))
        df = df.drop(columns=['_pit_report_date'])
    return df.sort_values('date', kind='mergesort')


def financials_visible(df: pd.DataFrame, ts, *, pit: bool) -> pd.DataFrame:
    """Rows of `df` a bar dated `ts` may see. pit=True cuts on `available_at`
    (the report date), else on the period-end `date`. Strict by default: a
    statement reported on D is first visible on the bar AFTER D (the release
    time is unknown; backtest-only conservatism — live is not lagged);
    OPENCLAW_EVENT_SAMEDAY_VISIBLE=1 restores `<=`."""
    col = df['available_at'] if pit else pd.to_datetime(df['date'])
    ts = pd.Timestamp(ts)
    return df[col <= ts] if _event_sameday_visible() else df[col < ts]


def _financials_with_availability() -> pd.DataFrame:
    """``_load_financials()`` plus an ``available_at`` datetime64 column.

    Module-cached: ``_financials_slice`` is uncached and called once per
    backtest bar, so an un-memoised merge_asof here would cost the fleet a
    merge per bar per strategy over a ~53 h serial epoch.
    """
    global _FIN_AVAIL_DF
    if _FIN_AVAIL_DF is not None:
        return _FIN_AVAIL_DF
    fin = _load_financials()
    if fin.empty:
        _FIN_AVAIL_DF = fin
        return _FIN_AVAIL_DF
    _FIN_AVAIL_DF = attach_available_at(fin, _load_earnings())
    log.info('aux_data_loader: financials availability built rows=%d (pit lag<=%dd, fallback %dd)',
             len(_FIN_AVAIL_DF), FINANCIALS_PIT_MAX_LAG_DAYS, FINANCIALS_PIT_FALLBACK_DAYS)
    return _FIN_AVAIL_DF


def _financials_slice(date_str: str) -> dict:
    """Point-in-time financials: latest reported row per ticker visible
    strictly before the as-of bar (financials_visible), shaped {ticker: {field: value, ...camelCase
    aliases}} exactly like engine.py's live aux['financials'].

    Coverage note: financials.parquet holds a rolling ~4-6 quarters
    (collector limit=4/quarterly), so deep-history backtest bars simply see
    no financials (strategies already guard) — recent-window bars get the
    real as-of snapshot. Added 2026-07-03 so financials strategies (S10,
    S_bankruptcy) are no longer structurally backtest-blind.
    """
    _pit = _financials_pit_enabled()
    df = _financials_with_availability() if _pit else _load_financials()
    if df.empty:
        return {}
    ts = pd.to_datetime(date_str)
    # PIT (spec §A1): a row is visible once it was FILED. Legacy: visible at
    # its period end. The prior-year / prior-quarter transforms below stay on
    # `date` either way — "≥3 quarters older" is a statement about periods.
    # Either way strict since 2026-12-09 (visible on the bar AFTER the cut date;
    # OPENCLAW_EVENT_SAMEDAY_VISIBLE=1 = old `<=`) — see financials_visible.
    asof = financials_visible(df, ts, pit=_pit)
    if asof.empty:
        return {}
    latest = asof.groupby('ticker').last()
    # Prior-period rows, SELF-relative to each ticker's latest as-of filing
    # (not to the as-of date — a stale ticker whose only row is old must not
    # serve that same row as both "current" and "prior", fabricating 0%
    # growth). 250d ≈ ≥3 quarters older ⇒ the .last() row is the ~1-year-back
    # filing; 60d ⇒ the prior quarter. Absent history ⇒ key present, value
    # None — consumers (S_ast_asset_growth_effect, S_ast_roa_effect_within_
    # stocks, S_accrual_anomaly) skip the ticker. Mirrors engine.py
    # load_aux_data exactly (the live twin).
    _latest_date = asof.groupby('ticker')['date'].transform('max')
    # Tolerate a frame missing total_assets/working_capital (synthetic test
    # fixtures, or a coverage gap) — groupby[[...]] raises KeyError eagerly on
    # an absent column even when the row-filter above would leave it unused.
    _py_cols = [c for c in ('total_assets', 'working_capital') if c in asof.columns]
    _py = (asof[asof['date'] <= _latest_date - pd.Timedelta(days=250)]
           .groupby('ticker')[_py_cols].last().to_dict('index')) if _py_cols else {}
    _pq_cols = [c for c in ('total_assets',) if c in asof.columns]
    _pq = (asof[asof['date'] <= _latest_date - pd.Timedelta(days=60)]
           .groupby('ticker')[_pq_cols].last().to_dict('index')) if _pq_cols else {}
    out: dict = {}
    for ticker, row in latest.iterrows():
        d = {
            k: (float(v) if pd.notna(v) else None)
            for k, v in row.items()
            if k not in ('date', 'period', 'available_at') and not isinstance(v, str)
        }
        for camel, snake in _FIN_CAMEL_ALIASES.items():
            d[camel] = d.get(snake)
        py, pq = _py.get(ticker), _pq.get(ticker)
        _py_ta = py.get('total_assets') if py is not None else None
        _py_wc = py.get('working_capital') if py is not None else None
        _pq_ta = pq.get('total_assets') if pq is not None else None
        d['totalAssetsPriorYear'] = float(_py_ta) if pd.notna(_py_ta) else None
        d['workingCapitalPriorYear'] = float(_py_wc) if pd.notna(_py_wc) else None
        d['totalAssetsPriorQuarter'] = float(_pq_ta) if pd.notna(_pq_ta) else None
        out[ticker] = d
    return out


def _load_sentiment_panel():
    global _SENT_DF
    if _SENT_DF is not None:
        return _SENT_DF
    if not SENTIMENT_PATH.exists():
        _SENT_DF = pd.DataFrame(); return _SENT_DF
    df = pd.read_parquet(SENTIMENT_PATH)
    df['date'] = pd.to_datetime(df['date'])
    _SENT_DF = df
    return df


def _sentiment_day_slice(date_str):
    panel = _load_sentiment_panel()
    if panel.empty:
        return {}
    ts = pd.to_datetime(date_str)
    # Point-in-time. sentiment.parquet buckets articles by UTC publish day
    # (scripts/backfill_news_sentiment.py), so the row dated D holds news up to
    # 19:00/20:00 ET on D — after the 15:00 ET compute AND the close. Strict:
    # bar D reads rows dated < D (OPENCLAW_EVENT_SAMEDAY_VISIBLE=1 = old `<=`).
    day = panel[panel['date'] <= ts] if _event_sameday_visible() else panel[panel['date'] < ts]
    if day.empty:
        return {}
    latest = day.sort_values('date').drop_duplicates('ticker', keep='last')
    # Staleness cap: news sentiment decays fast — a score older than SENTIMENT_MAX_AGE_DAYS
    # is noise, not signal. Without this, a ticker that stops making news would drive a
    # live LONG/SHORT off a months-old score indefinitely (silent-stale-data failure mode).
    latest = latest[(ts - latest['date']).dt.days <= SENTIMENT_MAX_AGE_DAYS]
    if latest.empty:
        return {}
    out = {}
    for row in latest.itertuples(index=False):
        d = {f: getattr(row, f) for f in SENTIMENT_FIELDS
             if hasattr(row, f) and getattr(row, f) is not None
             and not (isinstance(getattr(row, f), float) and pd.isna(getattr(row, f)))}
        if d:
            out[row.ticker] = d
    return out


# Cooldown lookback for recent stop-outs (calendar days). The strategy's
# `cooldown_after_stop_days` is in trading days (~10), so use a generous
# calendar buffer to cover weekends/holidays. This is the OUTER envelope —
# the strategy's own ``cooldown_after_stop_days`` is the binding comparison.
RECENT_STOP_OUTS_LOOKBACK_DAYS = 21


def _recent_stop_outs(
    date_str: str,
    strategy_id: str | None = None,
    run_stop_history: dict | None = None,
) -> dict:
    """Return per-ticker last-stop-out date scoped to the CURRENT backtest run.

    The previous implementation queried ``strategy_backtest_trades`` directly,
    which read PRIOR runs' trades and suppressed the same ticker in the next
    run (cross-run contamination — breaks reproducibility). Per-bar trades
    from the current run are not in the DB during simulation (run_backtest
    writes the run atomically at the end), so the DB path could never have
    given correct semantics either.

    The fix: the simulation loop owns ``run_stop_history`` (built up bar-by-bar
    from ``simulate_trade``'s exit_info) and passes it in. This function
    becomes a pure filter, with no DB or hidden state.

    When ``run_stop_history`` is not provided, returns ``{}`` — the cooldown
    is a no-op, which matches live trading where stop history flows through
    a different path (engine.load_aux_data, not this loader).
    """
    if not run_stop_history:
        return {}
    try:
        as_of = pd.to_datetime(date_str)
    except Exception:
        return {}
    cutoff = as_of - pd.Timedelta(days=RECENT_STOP_OUTS_LOOKBACK_DAYS)
    out: dict = {}
    for ticker, dt in run_stop_history.items():
        try:
            dt_ts = pd.to_datetime(dt)
        except Exception:
            continue
        # Strictly past (no look-ahead) and within the outer envelope.
        if dt_ts >= as_of:
            continue
        if dt_ts < cutoff:
            continue
        prev = out.get(ticker)
        if prev is None or dt_ts > prev:
            out[ticker] = dt_ts
    return out


def load_aux_data(
    date: str | pd.Timestamp,
    strategy_id: str | None = None,
    run_stop_history: dict | None = None,
) -> dict:
    """Return aux_data dict for a given trading date.

    date: 'YYYY-MM-DD' or pandas Timestamp.
    strategy_id: optional — used to gate inclusion of recent_stop_outs. When
        present, recent_stop_outs is computed from ``run_stop_history`` (if
        provided by the caller — typically the backtest simulation loop).
    run_stop_history: optional dict {ticker: pd.Timestamp} representing
        within-run stop-out exits. Filtered to the lookback envelope and
        strictly-past dates relative to ``date`` before being injected into
        aux_data['recent_stop_outs'].

    Returns: {
        'options':              {ticker: {...fields...}},
        'vol_indices':          {vix_close, vvix_close, vix9d_close},
        'macro':                {series_name: pd.Series(date → value)},
                                # point-in-time on observation date; on
                                # availability date under OPENCLAW_MACRO_PIT=1;
                                # mirrors the live engine.py aux['macro'] format exactly
                                # (VIX / VIX3M / VIX9D / VVIX from macro.parquet)
        'financials':           {ticker: {field: value, +camelCase aliases}},
                                # point-in-time latest report per ticker
                                # (cut date strictly < as-of); mirrors engine.py's
                                # live aux['financials'] incl. aliases
        'insider_txns':         {ticker: [{transactionDate, transactionType,
                                           reportingName, value, shares}]},
        'insider_history_long': {ticker: [{transactionDate, transactionType,
                                           reportingName, value, shares}]},
                                # 15-month (INSIDER_LONG_DAYS=450d) rolling window
                                # for S15_insider_opportunistic_short Stage 2
                                # classifier (t-15 to t-3 month pattern check).
                                # Caller slices further by sub-window as needed.
        'prices_30m':           pd.DataFrame,  # ONLY when non-empty (absent before
                                # 2024-04-18 coverage); raw stored columns
                                # (date, datetime[UTC], ticker, OHLCV, vwap,
                                # transactions), session date in
                                # [date-PRICES_30M_LOOKBACK_DAYS, date] — point-in-
                                # time; mirrors engine.py live aux['prices_30m'].
        'recent_stop_outs': {ticker: pd.Timestamp},  # when strategy_id given
    }
    insider_txns is filtered to a INSIDER_SLICE_DAYS-day rolling window ending
    the day BEFORE `date` (filings dated `date` itself are served from the next
    bar; OPENCLAW_EVENT_SAMEDAY_VISIBLE=1 = old inclusive window) so per-bar calls in backtest simulation don't carry the full history.
    insider_history_long uses a INSIDER_LONG_DAYS-day (15-month) window for S15's
    opportunistic-vs-routine classifier; it is purely additive and does not alter
    insider_txns. Both match the effective content engine.py serves in live trading
    (same-day data fetch naturally contains only recent filings). Strategies still
    apply their own lookback window filter as they do in production.
    """
    date_str = str(date)[:10]
    out = {
        'options':              _day_slice(date_str),
        'vol_indices':          _vol_indices_slice(date_str),
        'macro':                _macro_slice(date_str),
        'financials':           _financials_slice(date_str),
        'insider_txns':         _insider_slice(date_str),
        'insider_history_long': _insider_long_slice(date_str),
        'sentiment':            _sentiment_day_slice(date_str),
    }
    p30 = _prices_30m_slice(date_str)
    if not p30.empty:
        out['prices_30m'] = p30
    if strategy_id:
        out['recent_stop_outs'] = _recent_stop_outs(
            date_str, strategy_id, run_stop_history=run_stop_history
        )
    return out


def available_dates() -> list[str]:
    panel = _load_panel()
    if panel.empty:
        return []
    return sorted(str(d.date()) for d in panel['date'].unique())


if __name__ == '__main__':
    import sys
    date = sys.argv[1] if len(sys.argv) > 1 else None
    dates = available_dates()
    print(f'Available dates: {len(dates)}  first={dates[0] if dates else "?"}  last={dates[-1] if dates else "?"}')
    if date is None and dates:
        date = dates[-1]
    if date:
        aux = load_aux_data(date)
        opts = aux.get('options', {})
        print(f'{date}: {len(opts)} tickers')
        for t in list(opts.keys())[:3]:
            print(f'  {t}: {opts[t]}')
