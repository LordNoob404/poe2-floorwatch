"""Per-bucket and per-hit confidence scoring (P1 #13) plus deal-score computation."""

from __future__ import annotations

import math
from typing import Any, Literal

ConfidenceBand = Literal["high", "medium", "low"]


def _clip01(val: float) -> float:
    return 0.0 if val < 0.0 else (1.0 if val > 1.0 else val)


def confidence_band_for_score(score: float) -> ConfidenceBand:
    """Map a 0–100 confidence score to a human-readable reliability band."""
    if score >= 70.0:
        return "high"
    if score >= 45.0:
        return "medium"
    return "low"


def compute_bucket_confidence(
    sample_count: int,
    oof_sigma: float | None,
) -> tuple[float, ConfidenceBand]:
    """Compute a 0–100 reliability score for a single structural bucket."""
    n = max(0, int(sample_count))
    # Sample depth: 0 pts at n=0, ~50% at n=6, ~80% at n=15, 100% at n>=30.
    s_n = _clip01(math.log1p(n) / math.log1p(30.0)) * 55.0

    if isinstance(oof_sigma, (int, float)) and not isinstance(oof_sigma, bool) and math.isfinite(float(oof_sigma)):
        sig = max(0.0, float(oof_sigma))
        # sigma <= 0.25 -> full 45 pts; sigma >= 1.60 -> 0 pts.
        s_sig = (1.0 - _clip01((sig - 0.25) / 1.35)) * 45.0
    else:
        s_sig = 20.0

    score = round(min(100.0, max(0.0, s_n + s_sig)), 1)
    return score, confidence_band_for_score(score)


def _lookup_bucket_n(bundle: dict[str, Any] | None, bucket_key: str) -> int | None:
    if not isinstance(bundle, dict):
        return None
    buckets = bundle.get("buckets")
    if not isinstance(buckets, list):
        return None
    for row in buckets:
        if isinstance(row, dict) and str(row.get("bucket_key") or "") == bucket_key:
            cnt = row.get("sample_count")
            if isinstance(cnt, (int, float)) and not isinstance(cnt, bool):
                return int(cnt)
    return None


def compute_hit_confidence(
    *,
    mode: str,
    bundle: dict[str, Any] | None,
    bucket_key: str,
    bucket_fallback: bool,
    bucket_sigma: float | None,
    pareto_floor: float | None,
    model_floor: float | None,
    comp_count: int,
    pareto_soft: bool,
    new_market_high_roll: bool,
    active_count: int,
    fx_status: str,
    listing_age_hours: float | None,
    identified: bool,
    focus_mode_active: bool = False,
) -> tuple[float, ConfidenceBand, list[str]]:
    """Compute per-hit `(confidence_score, confidence_band, reasons)` in 0–100."""
    reasons: list[str] = []
    if not identified:
        return 10.0, "low", ["Unidentified item (mods hidden)"]
    if fx_status != "ok":
        return 5.0, "low", [f"Currency FX status: {fx_status}"]

    # 1. Sample support & structural bucket depth (0..30 pts)
    bkt_n = _lookup_bucket_n(bundle, bucket_key)
    eff_n = bkt_n if bkt_n is not None else max(comp_count, min(active_count, 20))
    pts_sample = _clip01(math.log1p(max(0, eff_n)) / math.log1p(25.0)) * 24.0
    if mode == "dual":
        pts_sample += 6.0
    else:
        pts_sample += 2.0
        reasons.append("Pareto-only mode (no ML model)")
    if bucket_fallback:
        pts_sample *= 0.65
        reasons.append("Fallback bucket used")
    elif eff_n < 5:
        reasons.append(f"Thin bucket (n={eff_n})")

    # 2. Comparable depth & Pareto/Model anchor agreement (0..25 pts)
    pts_comp = 0.0
    if comp_count >= 3:
        pts_comp += 15.0
    elif comp_count == 2:
        pts_comp += 11.0
    elif comp_count == 1:
        pts_comp += 5.0
        reasons.append("Only 1 comparable listing")
    else:
        reasons.append("No Pareto comparables")

    if pareto_soft:
        pts_comp *= 0.78
        reasons.append("Soft Pareto match")

    if pareto_floor is not None and model_floor is not None and pareto_floor > 0.0 and model_floor > 0.0:
        ratio = max(pareto_floor, model_floor) / min(pareto_floor, model_floor)
        if ratio <= 1.35:
            pts_comp += 10.0
        elif ratio <= 2.0:
            pts_comp += 6.0
        elif ratio <= 3.0:
            pts_comp += 2.0
            reasons.append(f"Pareto/model diverge ({ratio:.1f}x)")
        else:
            reasons.append(f"Large Pareto/model gap ({ratio:.1f}x)")
    elif pareto_floor is not None or model_floor is not None:
        pts_comp += 4.0

    # 3. Dispersion / uncertainty (0..25 pts)
    sig = bucket_sigma
    if sig is None and isinstance(bundle, dict):
        raw_sig = bundle.get("oof_sigma")
        if isinstance(raw_sig, (int, float)) and not isinstance(raw_sig, bool):
            sig = float(raw_sig)
    if sig is not None and math.isfinite(sig) and sig > 0.0:
        pts_disp = (1.0 - _clip01((sig - 0.25) / 1.35)) * 25.0
        if sig >= 1.0:
            reasons.append(f"High bucket spread (σ={sig:.2f})")
    else:
        pts_disp = 12.0

    # 4. Freshness & extrapolation sanity (0..20 pts)
    pts_fresh = 20.0
    if new_market_high_roll and pareto_floor is None:
        pts_fresh -= 8.0
        reasons.append("New market high roll (extrapolated)")
    if isinstance(listing_age_hours, (int, float)) and math.isfinite(listing_age_hours):
        if listing_age_hours > 168.0:
            pts_fresh -= 7.0
            reasons.append("Stale listing (>7d)")
        elif listing_age_hours > 48.0:
            pts_fresh -= 3.0
    if focus_mode_active:
        reasons.append("Focus Mode (pinned stats only)")

    total = round(min(100.0, max(0.0, pts_sample + pts_comp + pts_disp + max(0.0, pts_fresh))), 1)
    band = confidence_band_for_score(total)
    if not reasons:
        reasons.append(f"Strong support ({comp_count} comps, exact bucket)")
    return total, band, reasons[:4]


def compute_deal_score(
    *,
    effective_floor: float | None,
    eval_price: float,
    discount_pct: float | None,
    abs_savings_exalt: float | None,
    snr_sigma: float | None,
    spread_ratio: float | None,
    weighted_roll_top_pct: float | None,
    roll_top_pct: float | None,
    listing_age_hours: float | None,
) -> float | None:
    """Compute 0–100 composite deal score with freshness decay."""
    if effective_floor is None or eval_price <= 0.0:
        return None
    disc = discount_pct or 0.0
    if disc <= 0.0 or (abs_savings_exalt is not None and abs_savings_exalt <= 0.0):
        return 0.0
    s_disc = _clip01(disc / 0.50) * 40.0
    s_snr = _clip01((snr_sigma or 0.0) / 3.0) * 25.0
    s_liq = (1.0 - _clip01(spread_ratio if spread_ratio is not None else 0.2)) * 15.0
    roll_for_score = weighted_roll_top_pct if weighted_roll_top_pct is not None else roll_top_pct
    s_roll = _clip01(1.0 - (roll_for_score / 100.0)) * 20.0 if roll_for_score is not None else 0.0
    deal_score = round(min(100.0, max(0.0, s_disc + s_snr + s_liq + s_roll)), 1)
    if listing_age_hours is not None and listing_age_hours > 24.0 and deal_score > 0.0:
        freshness = max(0.35, 1.0 - 0.15 * math.log2(listing_age_hours / 24.0))
        deal_score = round(deal_score * freshness, 1)
    return deal_score


def evaluate_tier_gate(
    *,
    effective_floor: float | None,
    eval_price: float,
    roll_top_pct: float | None,
    config: Any,
    mode: str,
    pareto_floor: float | None,
    model_floor: float | None,
    pareto_soft: bool,
    comp_count: int,
    bundle: dict[str, Any] | None,
    bucket_sigma: float | None,
    sigma_for_snr: float | None,
    snr_sigma: float | None,
    fit_score: float | None,
    meets_mins: bool | None,
    exalt_per_10k_gold: float | None,
    confidence_score: float,
) -> tuple[int, float | None, float | None]:
    """Compute `(tier, discount_pct, abs_savings_exalt)` with all SNR, fit, gold, and confidence gates."""
    if effective_floor is None or effective_floor <= 0.0:
        return 0, None, None
    abs_savings = effective_floor - eval_price
    discount_pct = abs_savings / effective_floor
    t = config.tiers

    is_t3 = (discount_pct >= t.t3_discount_pct and abs_savings >= t.t3_abs_savings_exalt) or (
        roll_top_pct is not None and roll_top_pct <= t.t3_roll_top_pct
        and discount_pct >= t.t3_roll_discount_pct and abs_savings >= t.t3_roll_abs_savings_exalt
    )
    is_t2 = (discount_pct >= t.t2_discount_pct and abs_savings >= t.t2_abs_savings_exalt) or (
        roll_top_pct is not None and roll_top_pct <= t.t2_roll_top_pct
        and discount_pct >= t.t2_roll_discount_pct and abs_savings >= t.t2_roll_abs_savings_exalt
    )
    is_t1 = discount_pct >= t.t1_discount_pct and abs_savings >= t.t1_abs_savings_exalt
    tier = 3 if is_t3 else (2 if is_t2 else (1 if is_t1 else 0))

    if abs_savings < config.min_savings_exalt:
        tier = 0

    pareto_anchored = (
        pareto_floor is not None and not pareto_soft and comp_count >= 2
        and (model_floor is None or pareto_floor <= model_floor * 1.5)
    )
    if mode == "dual" and config.min_snr_sigma > 0.0 and snr_sigma is not None and snr_sigma < config.min_snr_sigma and not pareto_anchored:
        if bucket_sigma is not None and bucket_sigma >= 1.5 and snr_sigma < 1.0:
            tier = 0
        elif tier > 1:
            tier = 1
    if (
        mode == "dual" and not pareto_anchored and bundle is not None and not bundle.get("use_gbdt", True)
        and sigma_for_snr is not None and float(sigma_for_snr) >= 1.0
        and (snr_sigma is None or snr_sigma < max(2.5, config.min_snr_sigma)) and tier > 1
    ):
        tier = 1
    if mode == "pareto_only" and comp_count < 2 and tier > 1:
        tier = 1
    if config.alert_gate_mode == "require_desired_mins" and meets_mins is False:
        tier = 0
    elif config.alert_gate_mode == "fit_and_deal" and (
        meets_mins is False or (fit_score is not None and fit_score < config.min_fit_score)
    ):
        tier = 0
    if config.min_exalt_per_10k_gold > 0.0 and exalt_per_10k_gold is not None and exalt_per_10k_gold < config.min_exalt_per_10k_gold:
        tier = 0
    if config.min_confidence_score > 0.0 and confidence_score < config.min_confidence_score:
        tier = 0
    return tier, discount_pct, abs_savings
