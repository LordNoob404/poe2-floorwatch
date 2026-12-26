"""Pareto structural-bucket dominance floor calculator."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from app.ml.hierarchy import _build_mad_upper_cutoff
from app.ml.pareto_parse import (
    _MIN_BUCKET_COMPARABLES,
    _MIN_SOFT_BUCKET_COMPARABLES,
    _RECENCY_HOURS,
    _SOFT_UTILITY_FRAC,
    _TOLERANCE_FRAC,
    _ParsedListing,
    _build_cand_mods,
    _dedup_by_seller,
    _effective_price,
    _live_age_hours,
    _load_features,
    _norm_roll,
    _parse_age_hours,
    _robust_floor,
    canonical_enchant_key,
    make_bucket_key,
    parse_listing_for_pareto,
)
from app.schemas import ExtractedItem

__all__ = [
    "_parse_age_hours",
    "find_pareto_floor",
    "make_bucket_key",
    "parse_listing_for_pareto",
]


def _select_eligible(
    candidate: ExtractedItem,
    active_listings: list[dict[str, Any]],
    instant_buyout_only: bool,
) -> list[_ParsedListing]:
    cand_skill = int(candidate.granted_skill_level)
    cand_sock = int(candidate.socket_count)
    cand_identified = bool(candidate.identified)
    eligible: list[_ParsedListing] = []

    for row in active_listings:
        if row.get("fx_status") != "ok":
            continue
        raw_price = row.get("price_exalt")
        if raw_price is None or isinstance(raw_price, bool):
            continue
        try:
            price_exalt = float(raw_price)
        except (TypeError, ValueError):
            continue
        if price_exalt <= 0.0:
            continue

        cached = row.get("_parsed_pareto") if isinstance(row, dict) else None
        raw_net = row.get("net_price_exalt") if isinstance(row, dict) else None
        raw_sock_val = row.get("socketed_value_exalt") if isinstance(row, dict) else None
        net_changed = False
        if isinstance(cached, _ParsedListing):
            if isinstance(raw_net, (int, float)) and not isinstance(raw_net, bool):
                if cached.net_price_exalt is None or abs(cached.net_price_exalt - float(raw_net)) > 1e-9:
                    net_changed = True
            elif isinstance(raw_sock_val, (int, float)) and not isinstance(raw_sock_val, bool):
                if cached.socketed_value_exalt is None or abs(cached.socketed_value_exalt - float(raw_sock_val)) > 1e-9:
                    net_changed = True
        if isinstance(cached, _ParsedListing) and not net_changed and abs(cached.price_exalt - price_exalt) <= 1e-9:
            if candidate.listing_id and cached.listing_id == candidate.listing_id:
                continue
            if cached.identified != cand_identified or cached.skill != cand_skill or cached.sock != cand_sock:
                continue
            has_fee = row.get("has_buyout_fee")
            if instant_buyout_only and has_fee is not None and not bool(has_fee):
                continue
            eligible.append(cached)
            continue

        parsed = parse_listing_for_pareto(row)
        if parsed is None:
            continue
        if isinstance(row, dict):
            row["_parsed_pareto"] = parsed
        if candidate.listing_id and parsed.listing_id == candidate.listing_id:
            continue
        if parsed.identified != cand_identified:
            continue
        has_fee = row.get("has_buyout_fee")
        if instant_buyout_only and has_fee is not None and not bool(has_fee):
            continue
        if instant_buyout_only and has_fee is None and not bool(_load_features(row).get("has_buyout_fee", False)):
            continue
        if parsed.skill != cand_skill or parsed.sock != cand_sock:
            continue
        eligible.append(parsed)
    return eligible


def _choose_bucket(
    eligible: list[_ParsedListing],
    cand_skill: int,
    cand_sock: int,
    cand_corr: bool,
    cand_enc: str,
    exact_key: str,
) -> tuple[list[_ParsedListing], str, bool]:
    exact_comps = [c for c in eligible if c.corr == cand_corr and c.primary_enc == cand_enc]
    fb1_comps = [c for c in eligible if c.primary_enc == cand_enc]
    fb1_key = f"skill{cand_skill}|sock{cand_sock}|corr*|enc:{cand_enc}"
    fb2_key = f"skill{cand_skill}|sock{cand_sock}|corr*|enc:*"

    if len(exact_comps) >= _MIN_BUCKET_COMPARABLES:
        return exact_comps, exact_key, False
    if len(fb1_comps) >= _MIN_BUCKET_COMPARABLES:
        return fb1_comps, fb1_key, True
    if len(eligible) >= _MIN_BUCKET_COMPARABLES:
        return eligible, fb2_key, True
    if len(fb1_comps) > len(exact_comps):
        if len(eligible) > len(fb1_comps):
            return eligible, fb2_key, True
        return fb1_comps, fb1_key, True
    if len(eligible) > len(exact_comps):
        return eligible, fb2_key, True
    return exact_comps, exact_key, False


def _compute_mod_ranges(
    candidate: ExtractedItem,
    cand_mods: list[str],
    bucket_comps: list[_ParsedListing],
) -> tuple[dict[str, tuple[float, float]], dict[str, float]]:
    spans: dict[str, float] = {}
    range_bounds: dict[str, tuple[float, float]] = {}
    for h in cand_mods:
        cand_val = float(candidate.mod_values[h])
        known_bounds: tuple[float, float] | None = None
        bounds = candidate.mod_bounds.get(h)
        if bounds is not None and len(bounds) == 2:
            flo, fhi = float(bounds[0]), float(bounds[1])
            if flo > fhi:
                flo, fhi = fhi, flo
            if fhi > flo:
                known_bounds = (flo, fhi)
        obs_min = cand_val
        obs_max = cand_val
        for comp in bucket_comps:
            if h in comp.mod_values:
                cv = comp.mod_values[h]
                if cv < obs_min:
                    obs_min = cv
                if cv > obs_max:
                    obs_max = cv
            if known_bounds is None and h in comp.mod_bounds:
                lo, hi = comp.mod_bounds[h]
                if hi > lo:
                    known_bounds = (lo, hi)
        if known_bounds is not None:
            r_lo, r_hi = min(known_bounds[0], obs_min), max(known_bounds[1], obs_max)
            b_span = r_hi - r_lo
        else:
            r_lo, r_hi, b_span = obs_min, obs_max, 0.0
        range_bounds[h] = (r_lo, r_hi)
        spans[h] = max(b_span, obs_max - obs_min, 1e-6)
    return range_bounds, spans


def find_pareto_floor(
    candidate: ExtractedItem,
    active_listings: list[dict[str, Any]],
    polarity_overrides: dict[str, str] | None = None,
    instant_buyout_only: bool = True,
    mod_weights: dict[str, float] | None = None,
    now: datetime | None = None,
    use_net_rune_price: bool = False,
    focus_targets: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Find the lowest-priced comparable listing that dominates `candidate` within its structural bucket."""
    polarities = polarity_overrides or {}
    weights = mod_weights or {}
    has_weights = bool(weights)
    default_w = 0.25 if has_weights else 1.0

    cand_skill = int(candidate.granted_skill_level)
    cand_sock = int(candidate.socket_count)
    cand_corr = bool(candidate.corrupted)
    cand_enc = canonical_enchant_key(candidate.enchant_hashes)
    exact_key = make_bucket_key(cand_skill, cand_sock, cand_corr, candidate.enchant_hashes)

    now_dt = (
        datetime.now(timezone.utc)
        if now is None
        else (now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc))
    )
    now_ts = now_dt.timestamp()

    eligible = _select_eligible(candidate, active_listings, instant_buyout_only)
    cand_empty = int(getattr(candidate, "empty_socket_count", 0) or 0)
    if cand_sock > 0 and cand_empty > 0:
        empty_matches = [c for c in eligible if c.empty_socket_count == cand_empty]
        if len(empty_matches) >= _MIN_BUCKET_COMPARABLES:
            eligible = empty_matches
    bucket_comps, bucket_key, bucket_fallback = _choose_bucket(
        eligible, cand_skill, cand_sock, cand_corr, cand_enc, exact_key
    )
    if candidate.rarity != "rare" and candidate.explicit_stat_hashes and bucket_comps:
        cand_exp = frozenset(str(h) for h in candidate.explicit_stat_hashes)
        same_exp = [c for c in bucket_comps if frozenset(h for h in c.mod_values if h.startswith("explicit.")) == cand_exp]
        if len(same_exp) >= _MIN_BUCKET_COMPARABLES:
            bucket_comps = same_exp
    if not bucket_comps:
        return {
            "bucket_key": bucket_key,
            "bucket_fallback": bucket_fallback,
            "pareto_floor_exalt": None,
            "comparable_ids": [],
            "new_market_high_roll": False,
            "pareto_soft": False,
            "pareto_outlier_trimmed": False,
        }

    # Fence troll-high listings (e.g., 99-divine asks in a ~100 ex bucket) via seller-deduped MAD cutoff.
    dedup_comps = _dedup_by_seller(
        sorted(bucket_comps, key=lambda c: _effective_price(c, use_net_rune_price))
    )
    if len(dedup_comps) >= 10:
        log_prices = [
            math.log(p)
            for c in dedup_comps
            if (p := _effective_price(c, use_net_rune_price)) > 0.0
        ]
        if len(log_prices) >= 10:
            upper_cut = _build_mad_upper_cutoff(log_prices)
            fenced = [
                c
                for c in bucket_comps
                if (p := _effective_price(c, use_net_rune_price)) > 0.0 and math.log(p) <= upper_cut
            ]
            if fenced:
                bucket_comps = fenced

    cand_mods = _build_cand_mods(candidate)
    if focus_targets and cand_mods:
        focused_mods = [h for h in cand_mods if h in focus_targets]
        if focused_mods:
            cand_mods = focused_mods
    if cand_mods:
        min_coverage = math.ceil(0.8 * len(cand_mods)) if (candidate.rarity == "rare" and len(cand_mods) >= 4) else len(cand_mods)
    else:
        min_coverage = 0

    range_bounds, spans = _compute_mod_ranges(candidate, cand_mods, bucket_comps)

    def _find_soft_matches(cov_list: list[tuple[_ParsedListing, list[str]]]) -> list[_ParsedListing]:
        matches: list[_ParsedListing] = []
        for comp, shared in cov_list:
            if not shared:
                continue
            total_w = 0.0
            cand_u_num = 0.0
            comp_u_num = 0.0
            for h in shared:
                raw_w = weights.get(h, default_w)
                w = float(raw_w) if isinstance(raw_w, (int, float)) and not isinstance(raw_w, bool) and math.isfinite(raw_w) and raw_w >= 0.0 else default_w
                pol = polarities.get(h, "higher")
                r_lo, r_hi = range_bounds[h]
                cand_u_num += w * _norm_roll(float(candidate.mod_values[h]), r_lo, r_hi, pol)
                comp_u_num += w * _norm_roll(comp.mod_values[h], r_lo, r_hi, pol)
                total_w += w
            if total_w > 0.0 and (comp_u_num / total_w) >= _SOFT_UTILITY_FRAC * (cand_u_num / total_w):
                matches.append(comp)
        return matches

    dominating: list[_ParsedListing] = []
    coverage_eligible: list[tuple[_ParsedListing, list[str]]] = []
    for comp in bucket_comps:
        shared = [h for h in cand_mods if h in comp.mod_values]
        if len(shared) < min_coverage:
            continue
        coverage_eligible.append((comp, shared))
        is_dom = True
        if has_weights:
            shared_ws = {
                h: (
                    float(raw_w)
                    if isinstance((raw_w := weights.get(h, 0.25)), (int, float))
                    and not isinstance(raw_w, bool)
                    and math.isfinite(raw_w)
                    and raw_w >= 0.0
                    else 0.25
                )
                for h in shared
            }
            has_non_filler = any(wv >= 0.15 for wv in shared_ws.values())
        else:
            shared_ws = {}
            has_non_filler = False

        for h in shared:
            if has_weights:
                w = shared_ws[h]
                if w < 0.15 and has_non_filler:
                    continue
                tol_frac = 0.07 if w < 0.25 else min(0.06, max(_TOLERANCE_FRAC, _TOLERANCE_FRAC / max(w, 0.33)))
            else:
                tol_frac = _TOLERANCE_FRAC
            cand_val = float(candidate.mod_values[h])
            comp_val = comp.mod_values[h]
            tol = tol_frac * spans[h]
            if polarities.get(h, "higher") == "lower":
                if comp_val > cand_val + tol:
                    is_dom = False
                    break
            elif comp_val < cand_val - tol:
                is_dom = False
                break
        if is_dom:
            dominating.append(comp)

    def _select_and_floor(items: list[_ParsedListing]) -> tuple[list[_ParsedListing], float, bool]:
        recent = [c for c in items if _live_age_hours(c, now_ts) <= _RECENCY_HOURS]
        selected = recent if recent else items
        selected.sort(key=lambda c: _effective_price(c, use_net_rune_price))
        selected = _dedup_by_seller(selected)
        floor_val, trimmed = _robust_floor(selected, use_net=use_net_rune_price)
        return selected, floor_val, trimmed

    if not dominating:
        if len(bucket_comps) >= _MIN_SOFT_BUCKET_COMPARABLES and cand_mods:
            soft_matches = _find_soft_matches(coverage_eligible)
            if soft_matches:
                selected_soft, floor_val, trimmed = _select_and_floor(soft_matches)
                if len(selected_soft) >= 2:
                    return {
                        "bucket_key": bucket_key,
                        "bucket_fallback": bucket_fallback,
                        "pareto_floor_exalt": floor_val,
                        "comparable_ids": [c.listing_id for c in selected_soft],
                        "new_market_high_roll": True,
                        "pareto_soft": True,
                        "pareto_outlier_trimmed": trimmed,
                    }
        return {
            "bucket_key": bucket_key,
            "bucket_fallback": bucket_fallback,
            "pareto_floor_exalt": None,
            "comparable_ids": [],
            "new_market_high_roll": True,
            "pareto_soft": False,
            "pareto_outlier_trimmed": False,
        }

    selected, floor_val, trimmed = _select_and_floor(dominating)

    # Guard against lone-listing Pareto mirages (e.g., single 100-div corrupted item).
    if len(selected) == 1 and len(bucket_comps) >= _MIN_SOFT_BUCKET_COMPARABLES and cand_mods:
        soft_matches = _find_soft_matches(coverage_eligible)
        if soft_matches:
            selected_soft, soft_floor, soft_trimmed = _select_and_floor(soft_matches)
            if len(selected_soft) >= 2 and soft_floor < floor_val:
                return {
                    "bucket_key": bucket_key,
                    "bucket_fallback": bucket_fallback,
                    "pareto_floor_exalt": soft_floor,
                    "comparable_ids": [c.listing_id for c in selected_soft],
                    "new_market_high_roll": False,
                    "pareto_soft": True,
                    "pareto_outlier_trimmed": soft_trimmed,
                }

    return {
        "bucket_key": bucket_key,
        "bucket_fallback": bucket_fallback,
        "pareto_floor_exalt": floor_val,
        "comparable_ids": [c.listing_id for c in selected],
        "new_market_high_roll": False,
        "pareto_soft": False,
        "pareto_outlier_trimmed": trimmed,
    }
