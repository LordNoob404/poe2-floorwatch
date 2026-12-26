"""Exact and empirical roll percentile calculations for PoE2 items."""

from __future__ import annotations

import json
import math
from typing import Any, Literal

import numpy as np
from scipy.stats import chi2

from app.features.corruption import effective_vaal_bounds
from app.schemas import ExtractedItem, ModRollSummary

_MAX_DP_MODS = 8
_MAX_DP_SPAN = 500
_MAX_DP_PMF_LEN = 50000


def _extract_features_dict(listing: dict[str, Any]) -> dict[str, Any]:
    raw_features = listing.get("features")
    if isinstance(raw_features, ExtractedItem):
        return raw_features.model_dump()
    if isinstance(raw_features, dict):
        return raw_features
    fj = listing.get("features_json")
    if isinstance(fj, dict):
        return fj
    if isinstance(fj, str) and fj:
        try:
            parsed = json.loads(fj)
            if isinstance(parsed, dict):
                return parsed
        except (TypeError, ValueError):
            pass
    return listing


def _clip_prob(p: float) -> float:
    if p < 1e-6:
        return 1e-6
    if p > 1.0:
        return 1.0
    return p


def _has_vaal_oob(extracted: ExtractedItem, explicit_hashes: list[str]) -> bool:
    if not extracted.corrupted:
        return False
    for h in explicit_hashes:
        if h not in extracted.mod_values:
            continue
        rb = extracted.mod_bounds.get(h)
        if rb is None or len(rb) != 2:
            continue
        lo, hi = float(rb[0]), float(rb[1])
        if lo > hi:
            lo, hi = hi, lo
        vv = float(extracted.mod_values[h])
        if math.isfinite(vv) and (vv < lo - 1e-9 or vv > hi + 1e-9):
            return True
    return False


def _exact_discrete_tail_pct(
    items: list[tuple[float, float, float, str, float]],
) -> float | None:
    """Compute exact discrete upper-tail probability (%) via 1D NumPy PMF convolution.

    Each tuple is `(v, a, b, polarity, weight)`. Returns `None` when any item is
    non-integer, out of span limits, or the convolved PMF exceeds `_MAX_DP_PMF_LEN`.
    """
    if not (1 <= len(items) <= _MAX_DP_MODS):
        return None

    active: list[tuple[float, int, int, str, float, int]] = []
    sum_max_raw = 0.0
    for v, a, b, polarity, weight in items:
        if abs(a - round(a)) >= 1e-6 or abs(b - round(b)) >= 1e-6:
            return None
        a_i, b_i = int(round(a)), int(round(b))
        if a_i > b_i:
            a_i, b_i = b_i, a_i
        span = b_i - a_i
        if not (1 <= span <= _MAX_DP_SPAN):
            return None
        w = float(weight)
        if not math.isfinite(w) or w <= 0.0:
            continue
        n_vals = span + 1
        active.append((v, a_i, b_i, polarity, w, n_vals))
        sum_max_raw += w * math.log(float(n_vals))

    if not active:
        return None

    score_scale = min(1000.0, max(100.0, (_MAX_DP_PMF_LEN - 200) / max(sum_max_raw, 1e-6)))
    pmf = np.array([1.0], dtype=np.float64)
    cand_score = 0

    for v, a_i, b_i, polarity, w, n_vals in active:
        raw_rank = int(round(v - a_i)) if polarity == "lower" else int(round(b_i - v))
        rank = max(0, min(n_vals - 1, raw_rank))
        ks = np.arange(n_vals, dtype=np.float64)
        scores = np.maximum(np.rint(-score_scale * w * np.log((ks + 1.0) / float(n_vals))).astype(np.int64), 0)
        cand_score += int(scores[rank])
        mod_pmf = np.bincount(scores).astype(np.float64) / float(n_vals)
        if len(pmf) + len(mod_pmf) - 1 > _MAX_DP_PMF_LEN:
            return None
        pmf = np.convolve(pmf, mod_pmf)

    if cand_score >= len(pmf):
        return 0.0
    return float(np.clip(np.sum(pmf[cand_score:]) * 100.0, 0.0, 100.0))


def _mid_p_fisher_pct(
    items: list[tuple[float, float, float, str, float]],
) -> float | None:
    """Mid-p Fisher chi2_2k fallback (with Satterthwaite scaling for non-unit weights)."""
    if not items:
        return None
    ws: list[float] = []
    log_ps: list[float] = []
    for v, a, b, polarity, weight in items:
        w = float(weight)
        if not math.isfinite(w) or w <= 0.0:
            continue
        if a > b:
            a, b = b, a
        if b <= a:
            continue
        raw = (v - a + 0.5) / (b - a + 1.0) if polarity == "lower" else (b - v + 0.5) / (b - a + 1.0)
        p_mid = _clip_prob(raw)
        ws.append(w)
        log_ps.append(math.log(p_mid))
    if not ws:
        return None
    w_sum = sum(ws)
    w_sq_sum = sum(w * w for w in ws)
    if w_sum <= 0.0 or w_sq_sum <= 0.0:
        return None
    scale = w_sq_sum / w_sum
    df = 2.0 * (w_sum * w_sum) / w_sq_sum
    stat = (-2.0 * sum(w * lp for w, lp in zip(ws, log_ps))) / scale
    return float(chi2.sf(stat, df=df) * 100.0)


def compute_weighted_roll_percentile(
    extracted: ExtractedItem,
    mod_weights: dict[str, float] | None,
    polarity_overrides: dict[str, Literal["higher", "lower"]] | None = None,
    negative_mod_hashes: list[str] | set[str] | None = None,
    focus_targets: set[str] | frozenset[str] | None = None,
) -> float | None:
    """Compute value-weighted joint roll upper-tail percentile (%) using Spearman mod weights."""
    if not mod_weights:
        return None
    polarities = polarity_overrides or {}
    neg_set = set(negative_mod_hashes) if negative_mod_hashes else set()
    explicit_hashes = extracted.explicit_stat_hashes or list(extracted.mod_values.keys())
    if focus_targets:
        focused = [h for h in explicit_hashes if h in focus_targets]
        if focused:
            explicit_hashes = focused
    has_vaal_oob = _has_vaal_oob(extracted, explicit_hashes)

    dp_items: list[tuple[float, float, float, str, float]] = []
    for h in explicit_hashes:
        if h not in extracted.mod_values:
            continue
        raw_bounds = extracted.mod_bounds.get(h)
        if raw_bounds is None or len(raw_bounds) != 2:
            continue
        a, b = float(raw_bounds[0]), float(raw_bounds[1])
        if a > b:
            a, b = b, a
        v = float(extracted.mod_values[h])
        if b <= a:
            if not (has_vaal_oob and abs(v - a) > 1e-9):
                continue
            eff_a, eff_b = effective_vaal_bounds(a, b, v)
            if eff_b <= eff_a:
                continue
        else:
            eff_a, eff_b = effective_vaal_bounds(a, b, v) if has_vaal_oob else (a, b)
        polarity = polarities.get(h, "higher")
        if h in neg_set and h not in polarities:
            w = 0.0
        else:
            raw_w = mod_weights.get(h, 0.25)
            w = float(raw_w) if isinstance(raw_w, (int, float)) and not isinstance(raw_w, bool) else 0.25
        dp_items.append((v, eff_a, eff_b, polarity, w))

    if not dp_items:
        return None
    if not any(math.isfinite(it[4]) and it[4] > 0.0 for it in dp_items):
        return None

    exact_pct = _exact_discrete_tail_pct(dp_items)
    if exact_pct is not None:
        return exact_pct
    return _mid_p_fisher_pct(dp_items)


def compute_roll_percentiles(
    extracted: ExtractedItem,
    active_listings: list[dict[str, Any]],
    polarity_overrides: dict[str, Literal["higher", "lower"]] | None = None,
    focus_targets: set[str] | frozenset[str] | None = None,
) -> tuple[float | None, list[ModRollSummary]]:
    """Compute joint roll upper-tail percentile and per-mod summary.

    Prefers exact discrete uniform bounds for variable explicit mods (b > a).
    Falls back to empirical upper-tail percentiles (geometric mean * 100) across
    `active_listings` when exact bounds are unavailable.
    """
    polarities = polarity_overrides or {}

    # Pre-collect empirical values per explicit stat hash only if needed.
    explicit_hashes = extracted.explicit_stat_hashes or list(extracted.mod_values.keys())
    needs_empirical = any(
        (
            h not in extracted.mod_bounds
            or float(extracted.mod_bounds[h][1]) <= float(extracted.mod_bounds[h][0])
        )
        for h in explicit_hashes
        if h in extracted.mod_values
    )

    pool_by_hash: dict[str, list[float]] = {}
    if needs_empirical and active_listings:
        target_set = set(explicit_hashes)
        cand_id = extracted.listing_id
        for row in active_listings:
            feats = _extract_features_dict(row)
            row_id = str(row.get("listing_id") or feats.get("listing_id") or "")
            if cand_id and row_id == cand_id:
                continue
            mvals = feats.get("mod_values")
            if not isinstance(mvals, dict):
                continue
            for h in target_set:
                val = mvals.get(h)
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    pool_by_hash.setdefault(h, []).append(float(val))

    exact_items: list[tuple[float, float, float, str, float]] = []
    emp_ps: list[float] = []
    summaries: list[ModRollSummary] = []

    has_vaal_oob = _has_vaal_oob(extracted, explicit_hashes)
    active_focus: set[str] | None = None
    if focus_targets:
        matched_focus = {h for h in explicit_hashes if h in focus_targets and h in extracted.mod_values}
        if matched_focus:
            active_focus = matched_focus

    for h in explicit_hashes:
        if h not in extracted.mod_values:
            continue
        v = float(extracted.mod_values[h])
        label = extracted.mod_labels.get(h, h)
        polarity = polarities.get(h, "higher")
        raw_bounds = extracted.mod_bounds.get(h)
        in_focus = active_focus is None or h in active_focus

        mod_range: list[float] | None = None
        top_pct: float | None = None

        if raw_bounds is not None and len(raw_bounds) == 2:
            a, b = float(raw_bounds[0]), float(raw_bounds[1])
            if a > b:
                a, b = b, a
            mod_range = [a, b]
            eff_a, eff_b = (a, b)
            include_exact = b > a
            if include_exact:
                eff_a, eff_b = effective_vaal_bounds(a, b, v) if has_vaal_oob else (a, b)
            elif has_vaal_oob and abs(v - a) > 1e-9:
                eff_a, eff_b = effective_vaal_bounds(a, b, v)
                include_exact = eff_b > eff_a
            if include_exact:
                p_i = (v - eff_a + 1.0) / (eff_b - eff_a + 1.0) if polarity == "lower" else (eff_b - v + 1.0) / (eff_b - eff_a + 1.0)
                p_i = _clip_prob(p_i)
                if in_focus:
                    exact_items.append((v, eff_a, eff_b, polarity, 1.0))
                top_pct = round(p_i * 100.0, 2)
        else:
            pool_vals = pool_by_hash.get(h)
            if pool_vals:
                if polarity == "lower":
                    better_or_eq = sum(1 for pv in pool_vals if pv <= v)
                else:
                    better_or_eq = sum(1 for pv in pool_vals if pv >= v)
                p_i = _clip_prob(better_or_eq / len(pool_vals))
                if in_focus:
                    emp_ps.append(p_i)
                top_pct = round(p_i * 100.0, 2)

        summaries.append(
            ModRollSummary(
                label=label,
                value=v,
                range=mod_range,
                top_pct=top_pct,
                stat_hash=h,
            )
        )

    roll_top_pct: float | None
    if exact_items:
        dp_pct = _exact_discrete_tail_pct(exact_items)
        roll_top_pct = dp_pct if dp_pct is not None else _mid_p_fisher_pct(exact_items)
    elif emp_ps:
        log_mean = sum(math.log(p) for p in emp_ps) / len(emp_ps)
        roll_top_pct = math.exp(log_mean) * 100.0
    else:
        roll_top_pct = None

    # Append enchant mods to mod_summary for UI visibility without changing explicit roll_top_pct.
    explicit_set = set(explicit_hashes)
    for eh in extracted.enchant_hashes:
        if eh in explicit_set or eh not in extracted.mod_values:
            continue
        ev = float(extracted.mod_values[eh])
        raw_lbl = extracted.mod_labels.get(eh, eh)
        elbl = raw_lbl if raw_lbl.startswith("[Enchant]") else f"[Enchant] {raw_lbl}"
        epol = polarities.get(eh, "higher")
        raw_eb = extracted.mod_bounds.get(eh)
        e_range: list[float] | None = None
        e_top: float | None = None
        if raw_eb is not None and len(raw_eb) == 2:
            ea, eb = float(raw_eb[0]), float(raw_eb[1])
            if ea > eb:
                ea, eb = eb, ea
            e_range = [ea, eb]
            if eb > ea:
                p_e = (ev - ea + 1.0) / (eb - ea + 1.0) if epol == "lower" else (eb - ev + 1.0) / (eb - ea + 1.0)
                e_top = round(_clip_prob(p_e) * 100.0, 2)
        summaries.append(
            ModRollSummary(
                label=elbl,
                value=ev,
                range=e_range,
                top_pct=e_top,
                stat_hash=eh,
            )
        )

    return roll_top_pct, summaries
