"""Per-cluster gross cap on correlated, same-direction assets. Pure.

Clusters same-direction tickers by price-return correlation (average-linkage,
cut at distance 1 - corr_thr), keeps the highest-conviction names until the
cluster's cumulative gross hits cap_pct * lam * NAV (boundary name trimmed to
fill), and RELEASES the rest (target -> 0; never redistributes). Gross is
monotonically non-increasing. Mirrors the SP-6 per-ticker conviction cap
(release, no renorm). The lam factor (operator directive 2026-08-11) scales the
cluster cap with the GLOBAL position-sizing lambda (1.85 as of 2026-08-11):
cap = cap_pct * lam * NAV. Note the caller contract — lam is the global λ, NOT
the regime-dampened effective leverage; the per-regime liquidity_param is a
separate de-leverage control, unrelated to λ, and must not shrink this cap.
"""
from __future__ import annotations


def _cluster_same_direction(tickers, sign, corr, corr_thr):
    """Average-linkage clusters computed separately within each direction.
    Returns list[list[ticker]]; singletons included."""
    import numpy as np
    from scipy.cluster.hierarchy import linkage, fcluster
    from scipy.spatial.distance import squareform
    out = []
    for d in (1, -1):
        grp = sorted([t for t in tickers if sign.get(t) == d])
        n = len(grp)
        if n == 0:
            continue
        if n == 1:
            out.append([grp[0]])
            continue
        dist = np.zeros((n, n))
        for i in range(n):
            for k in range(i + 1, n):
                c = max(-1.0, min(1.0, corr.get(grp[i], {}).get(grp[k], 0.0)))
                dist[i][k] = dist[k][i] = 1.0 - c
        Z = linkage(squareform(dist, checks=False), method='average')
        labels = fcluster(Z, t=1.0 - corr_thr, criterion='distance')
        groups = {}
        for idx, lab in enumerate(labels):
            groups.setdefault(int(lab), []).append(grp[idx])
        out.extend(groups.values())
    return out


def cap_correlated_clusters(target_usd, conviction, corr, nav,
                            cap_pct=0.22, corr_thr=0.70, single_name_cap_pct=None,
                            lam=1.0, pinned=None, pinned_counts=True):
    """Cap each correlated same-direction cluster's gross at cap_pct*lam*nav by
    keeping top-|conviction| names (boundary trimmed to fill) and releasing the
    rest. Pure; gross never increases; no redistribution. Returns (capped, audit).
    lam defaults to 1.0 (legacy flat-NAV cap) so existing callers are unchanged.

    pinned (operator ruling 2026-12-04 — SPY joins the de-gross): tickers that
    TAKE PART in the clustering (their correlations pull alpha names into their
    cluster) but are NEVER trimmed or released themselves — the benchmark
    sleeve, whose size rule C / the beta share already decided. With
    pinned_counts=True (default) a pinned member's gross is charged against
    its cluster's cap FIRST, so the correlated alpha names share only what is
    left (pinned gross >= cap ⇒ every correlated alpha name is released —
    redundant beta); with pinned_counts=False the pinned names are anchors
    only and the cap binds the alpha members alone. A pinned singleton is never
    touched (not even by single_name_cap_pct). pinned empty ⇒ byte-identical
    to the legacy behaviour."""
    gross_in = sum(abs(v) for v in target_usd.values())
    base_audit = {'clusters': [], 'total_gross_before': gross_in,
                  'total_gross_after': gross_in, 'released_usd': 0.0}
    if not target_usd or nav <= 0 or lam <= 0 or not corr:
        return dict(target_usd), base_audit            # INV-5 fail-open
    pinned = {t for t in (pinned or ()) if t in target_usd}
    sign = {t: (1 if v > 0 else -1) for t, v in target_usd.items()}
    cap_usd = cap_pct * lam * nav
    clusters = _cluster_same_direction(list(target_usd), sign, corr, corr_thr)
    out = dict(target_usd)
    audit_clusters = []

    def rank_key(t):
        c = conviction.get(t)
        mag = abs(c) if c is not None else abs(target_usd[t])
        return (mag, abs(target_usd[t]), t)            # deterministic tie-breaks

    for cl in clusters:
        pin = [t for t in cl if t in pinned]
        alpha = [t for t in cl if t not in pinned]
        if len(cl) == 1:
            if single_name_cap_pct is None or pin:
                continue                               # singleton, no cluster cap
            eff_cap = single_name_cap_pct * lam * nav
        else:
            eff_cap = cap_usd
        ordered = sorted(alpha, key=rank_key, reverse=True)
        gross_before = sum(abs(target_usd[t]) for t in cl)
        # pinned names are kept untouched; counted ⇒ they consume the cap first
        kept, trimmed, released = [(t, out[t]) for t in pin], [], []
        cum = sum(abs(target_usd[t]) for t in pin) if pinned_counts else 0.0
        for t in ordered:
            amt = abs(target_usd[t]); s = sign[t]
            if cum + amt <= eff_cap + 1e-9:
                cum += amt; kept.append((t, out[t]))
            elif cum < eff_cap:
                out[t] = s * (eff_cap - cum)           # boundary partial fill
                trimmed.append((t, target_usd[t], out[t])); cum = eff_cap
            else:
                released.append((t, target_usd[t])); out[t] = 0.0
        audit_clusters.append({'members': cl, 'direction': sign[cl[0]],
                               'gross_before': gross_before,
                               'gross_after': sum(abs(out[t]) for t in cl),
                               'kept': kept, 'trimmed': trimmed, 'released': released,
                               'pinned': pin})
    gross_out = sum(abs(v) for v in out.values())
    return out, {'clusters': audit_clusters, 'total_gross_before': gross_in,
                 'total_gross_after': gross_out, 'released_usd': gross_in - gross_out}
