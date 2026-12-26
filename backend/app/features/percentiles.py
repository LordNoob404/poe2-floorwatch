"""Exact and empirical roll percentile calculations for PoE2 items."""

from __future__ import annotations

import json
import math
from typing import Any, Literal

from scipy.stats import chi2

from app.schemas import ExtractedItem, ModRollSummary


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


def compute_roll_percentiles(
    extracted: ExtractedItem,
    active_listings: list[dict[str, Any]],
    polarity_overrides: dict[str, Literal["higher", "lower"]] | None = None,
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

    exact_ps: list[float] = []
    emp_ps: list[float] = []
    summaries: list[ModRollSummary] = []

    for h in explicit_hashes:
        if h not in extracted.mod_values:
            continue
        v = float(extracted.mod_values[h])
        label = extracted.mod_labels.get(h, h)
        polarity = polarities.get(h, "higher")
        raw_bounds = extracted.mod_bounds.get(h)

        mod_range: list[float] | None = None
        top_pct: float | None = None

        if raw_bounds is not None and len(raw_bounds) == 2:
            a = float(raw_bounds[0])
            b = float(raw_bounds[1])
            if a > b:
                a, b = b, a
            mod_range = [a, b]
            if b > a:
                if polarity == "lower":
                    p_i = (v - a + 1.0) / (b - a + 1.0)
                else:
                    p_i = (b - v + 1.0) / (b - a + 1.0)
                p_i = _clip_prob(p_i)
                exact_ps.append(p_i)
                top_pct = round(p_i * 100.0, 2)
        else:
            pool_vals = pool_by_hash.get(h)
            if pool_vals:
                if polarity == "lower":
                    better_or_eq = sum(1 for pv in pool_vals if pv <= v)
                else:
                    better_or_eq = sum(1 for pv in pool_vals if pv >= v)
                p_i = _clip_prob(better_or_eq / len(pool_vals))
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
    if exact_ps:
        stat = -2.0 * sum(math.log(p) for p in exact_ps)
        roll_top_pct = float(chi2.sf(stat, df=2 * len(exact_ps)) * 100.0)
    elif emp_ps:
        log_mean = sum(math.log(p) for p in emp_ps) / len(emp_ps)
        roll_top_pct = math.exp(log_mean) * 100.0
    else:
        roll_top_pct = None

    return roll_top_pct, summaries
