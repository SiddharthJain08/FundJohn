# Crypto lane sizes BTC against the last equity deploy; BTC bound to its conviction

**Date:** 2026-12-02 · **Operator ruling (19:0xZ):** "btc should be bound to its
conviction as well even in the crypto redeploy, so equity convictions should be
kept in mind from the previous EOD deploy or an equity redeploy."

## Why

12-01 19:00 ET: the crypto HMM flipped CRISIS→TRANSITIONING and the 24/7
crypto-only redeploy (`scripts/redeploy_crypto.py` → `crypto_redeploy_sizer`)
bought 0.19 BTC ≈ $11.4k (BTC 0.9 % → 14 % NAV). The lane re-ran the whole
pooled sizer (`_sharpe_cadence_path`) and discarded the equity orders, so the
equity term of the pooled normaliser was RE-DERIVED at 19:00 ET: the equity
regime was read from the newest `market_regime` row — LOW_VOL, written 16:15 ET
by the intraday HMM flip whose redeploy had been DEFERRED to the open — and the
active-window loader is regime-scoped, so the equity set the lane sized against
was the handful of signals that port into LOW_VOL, not the TRANSITIONING book
that was actually deployed at 15:00 ET (that cycle had sized BTC at $692 with
`eq_scale_ratio=0.9959`). BTC's 0.228 conviction then took the normaliser.
The next morning crypto moved to HIGH_VOL (bench −0.488, sleeve unsizeable):
both sizers printed `n=0 gross=0` and the crypto block's I1 rule ("no crypto
book ⇒ HOLD crypto") left $12k of BTC with no conviction behind it.

## Design

1. **Equity conviction snapshot** (`regime_blended_sizer`). Every equity lane
   (15:00 ET trade step, equity regime redeploys; `OPENCLAW_INTRADAY_REDEPLOY`
   tags the lane) calls the crypto block through `_crypto_book_from_equity`,
   which first writes `pipeline_config.pooled_equity_conviction_snapshot` =
   `{eq_gross, liq_eq, lam_global, nav, regime_state, n_tickers, lane,
   written_at}` — `eq_gross` is Σ|ticker_w| after every gate, i.e. exactly the
   equity term the pooled normaliser used (0.0 on an equity-empty cycle, as the
   block itself saw it). Fail-open; never raises into equity sizing.
2. **Crypto-only lane** (`crypto_redeploy_sizer._size_crypto_pooled`). Reads the
   snapshot (`_load_equity_conviction_snapshot`; fail-closed: missing, malformed
   or older than `OPENCLAW_CRYPTO_EQUITY_SNAPSHOT_MAX_AGE_H` = 120 h ⇒ crypto
   HELD) and runs `_crypto_book` ALONE with the snapshot's `eq_gross / liq_eq /
   lam_global` and the current NAV, then `_crypto_only_orders` (crypto targets
   netted against the crypto broker book). No equity signal is loaded, no
   equity regime is read, the force-fire key is never reached. The
   `crypto_sizing.apply[…]` line is printed into the lane log
   (`logs/redeploy_crypto_<date>.log`), and the `crypto_redeploy:` line carries
   `eq_gross= liq_eq= snapshot_lane= snapshot_regime= snapshot_at=`.
3. **BTC bound to its conviction** (`_crypto_pooled_block`). When the sleeve's
   BTC LONG signal is live in the window (`sleeve_acting`) but nothing sized BTC
   (no weight row because the in-regime bench ≤ 0, hurdled to zero, or capped
   out) and BTC is HELD, the block flags `zero_conviction={'BTC-USD'}` (line
   token `zero_conviction=['BTC-USD']`). `_crypto_only_orders` then emits the
   close through the one emission tail (orphan pass over a broker book
   restricted to those tickers ⇒ `__close_orphan__`, tier-0, dedup-safe in the
   same-day lane). HOLD remains for data absence (no sleeve signal in the
   window), a failed block (`_crypto_book` → None) and the breaker's hold-flat /
   ticker holds. Applies in every lane (daily, equity redeploy, crypto lane).

## Non-goals
- No change to the crypto block's caps (BTC 25 % NAV, crypto gross 50 %), the
  floor (0 = off) or the beta budget (off).
- No change to the equity lanes' own crypto sizing — they already size BTC next
  to the live equity book; they only gain the snapshot write.
- The hold-flat / breaker semantics are untouched.

## Tests
`tests/execution/test_sizer_pooled_shadow.py` (snapshot writer + fields,
equity-empty ⇒ 0, write failure fail-open, BTC zero-conviction close, HOLD on
data absence / hold-flat / not held, control), `tests/execution/
test_crypto_redeploy_pooled.py` (snapshot loader fresh/stale/malformed/env,
runner uses the snapshot and never runs the equity path, lane HELD without a
snapshot). `tests/execution/conftest.py` pins the writer so no test overwrites
the live snapshot.

## Operational note
Live from the next spawn (scripts read the tree per run). The snapshot row does
not exist until the first equity sizing pass after deploy; until then the
crypto lane HOLDs (fail-closed). With crypto in HIGH_VOL (bench −0.488) the
first 15:00 ET cycle after deploy flags the held BTC as zero-conviction and the
15:50 ET lane closes it.

## Addendum 2026-12-07 — close without today's sleeve row
The sleeve's BTC row is minted once a trading day (15:00 ET signals step). The
24/7 lane therefore found no live sleeve signal after the 12-06 06:00Z
CRISIS→HIGH_VOL flip and HELD BTC ~1.5 days with bench −0.49 (the 12-07 daily
cycle closed it). Rule refined: when the sleeve is REGISTERED but not acting and
BTC is held with no target, the block resolves the regime comparator; bench ≤ 0
⇒ zero conviction ⇒ close from any lane. Positive or unresolvable bench without
the row stays a HOLD (true data absence: the sleeve would size it). Tests in
`test_sizer_pooled_shadow.py` and `test_crypto_redeploy_pooled.py`.
