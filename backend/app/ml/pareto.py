"""Pareto structural-bucket dominance floor calculator."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.schemas import ExtractedItem

_MIN_BUCKET_COMPARABLES = 3
_MIN_SOFT_BUCKET_COMPARABLES = 5
_RECENCY_HOURS = 72.0
_TOLERANCE_FRAC = 0.02
_SOFT_UTILITY_FRAC = 0.95
_OUTLIER_TRIM_MIN_SELECTED = 5
_OUTLIER_TRIM_RATIO = 0.65


@dataclass(slots=True)
class _ParsedListing:
    listing_id: str
    price_exalt: float
    indexed_ts: float | None
    fallback_age_hours: float
    skill: int
    sock: int
    corr: bool
    primary_enc: str
    mod_values: dict[str, float]
    mod_bounds: dict[str, tuple[float, float]]
    account_name: str | None = None
    socketed_rune_count: int = 0


def make_bucket_key(
    granted_skill_level: int,
    socket_count: int,
    corrupted: bool,
    enchant_hashes: list[str],
) -> str:
    """Build canonical structural bucket key."""
    primary = enchant_hashes[0] if enchant_hashes else "none"
    return f"skill{int(granted_skill_level)}|sock{int(socket_count)}|corr{int(bool(corrupted))}|enc:{primary}"


def _load_features(listing: dict[str, Any]) -> dict[str, Any]:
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


def _parse_indexed_ts(listing: dict[str, Any], feats: dict[str, Any]) -> float | None:
    indexed = listing.get("indexed_at") or feats.get("indexed_at")
    if isinstance(indexed, str) and indexed.strip():
        text = indexed.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).timestamp()
        except ValueError:
            pass
    return None


def _parse_age_hours(
    listing: dict[str, Any],
    feats: dict[str, Any],
    now: datetime | None = None,
) -> float:
    indexed_ts = _parse_indexed_ts(listing, feats)
    if indexed_ts is not None:
        now_dt = (
            datetime.now(timezone.utc)
            if now is None
            else (now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc))
        )
        return max(0.0, (now_dt.timestamp() - indexed_ts) / 3600.0)
    age = feats.get("age_hours")
    if isinstance(age, (int, float)) and not isinstance(age, bool):
        return max(0.0, float(age))
    return 0.0


def _live_age_hours(c: _ParsedListing, now_ts: float) -> float:
    if c.indexed_ts is not None:
        return max(0.0, (now_ts - c.indexed_ts) / 3600.0)
    return c.fallback_age_hours


def parse_listing_for_pareto(row: dict[str, Any]) -> _ParsedListing | None:
    """Parse a listing dict into a reusable `_ParsedListing` with dynamic `indexed_ts`."""
    if not isinstance(row, dict):
        return None
    raw_price = row.get("price_exalt")
    if raw_price is None or isinstance(raw_price, bool):
        return None
    try:
        price_exalt = float(raw_price)
    except (TypeError, ValueError):
        return None
    if price_exalt <= 0.0:
        return None

    feats = _load_features(row)
    row_id = str(row.get("listing_id") or feats.get("listing_id") or "")
    indexed_ts = _parse_indexed_ts(row, feats)
    raw_age = feats.get("age_hours")
    fallback_age_hours = (
        max(0.0, float(raw_age))
        if isinstance(raw_age, (int, float)) and not isinstance(raw_age, bool)
        else 0.0
    )

    skill = int(feats.get("granted_skill_level") or 0)
    sock = int(feats.get("socket_count") or 0)
    corr = bool(feats.get("corrupted", False))

    raw_encs = feats.get("enchant_hashes")
    enc_list = raw_encs if isinstance(raw_encs, list) else []
    primary_enc = str(enc_list[0]) if enc_list else "none"

    raw_mvals = feats.get("mod_values")
    mod_values: dict[str, float] = {}
    if isinstance(raw_mvals, dict):
        for h, v in raw_mvals.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                mod_values[str(h)] = float(v)

    raw_acct = feats.get("account_name")
    if not isinstance(raw_acct, str):
        raw_acct = row.get("account_name")
    account_name = raw_acct.strip() if isinstance(raw_acct, str) and raw_acct.strip() else None

    socketed_rune_count = int(feats.get("socketed_rune_count") or 0)

    return _ParsedListing(
        listing_id=row_id,
        price_exalt=price_exalt,
        indexed_ts=indexed_ts,
        fallback_age_hours=fallback_age_hours,
        skill=skill,
        sock=sock,
        corr=corr,
        primary_enc=primary_enc,
        mod_values=mod_values,
        mod_bounds=_coerce_bounds(feats.get("mod_bounds")),
        account_name=account_name,
        socketed_rune_count=socketed_rune_count,
    )


def _dedup_by_seller(selected: list[_ParsedListing]) -> list[_ParsedListing]:
    """Keep only the lowest-priced listing per seller (`account_name`); keep anonymous listings."""
    seen_sellers: set[str] = set()
    deduped: list[_ParsedListing] = []
    for c in selected:
        if c.account_name:
            key = c.account_name.strip().lower()
            if key:
                if key in seen_sellers:
                    continue
                seen_sellers.add(key)
        deduped.append(c)
    return deduped


def _coerce_bounds(raw: Any) -> dict[str, tuple[float, float]]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, tuple[float, float]] = {}
    for h, pair in raw.items():
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            lo, hi = pair
            if (
                isinstance(lo, (int, float))
                and not isinstance(lo, bool)
                and isinstance(hi, (int, float))
                and not isinstance(hi, bool)
            ):
                flo, fhi = float(lo), float(hi)
                out[str(h)] = (flo, fhi) if flo <= fhi else (fhi, flo)
    return out


def _robust_floor(selected: list[_ParsedListing]) -> tuple[float, bool]:
    """Return 1-outlier-resistant floor price and whether the lowest listing was trimmed."""
    if (
        len(selected) >= _OUTLIER_TRIM_MIN_SELECTED
        and selected[0].price_exalt < _OUTLIER_TRIM_RATIO * selected[1].price_exalt
    ):
        return (float(selected[1].price_exalt), True)
    return (float(selected[0].price_exalt), False)


def _norm_roll(val: float, lo: float, hi: float, polarity: str) -> float:
    span = hi - lo
    if span <= 1e-9:
        return 1.0
    raw = (hi - val) / span if polarity == "lower" else (val - lo) / span
    if raw < 0.0:
        return 0.0
    if raw > 1.2:
        return 1.2
    return raw


def _build_cand_mods(candidate: ExtractedItem) -> list[str]:
    cand_mods: list[str] = []
    seen: set[str] = set()
    for h in candidate.explicit_stat_hashes:
        if h in candidate.mod_values and h not in seen:
            seen.add(h)
            cand_mods.append(h)
    for h in candidate.enchant_hashes:
        if h in seen or h not in candidate.mod_values:
            continue
        bounds = candidate.mod_bounds.get(h)
        if bounds is not None and len(bounds) == 2 and float(bounds[1]) > float(bounds[0]):
            seen.add(h)
            cand_mods.append(h)
    return cand_mods


def find_pareto_floor(
    candidate: ExtractedItem,
    active_listings: list[dict[str, Any]],
    polarity_overrides: dict[str, str] | None = None,
    instant_buyout_only: bool = True,
    mod_weights: dict[str, float] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Find the lowest-priced comparable listing that dominates `candidate` within its structural bucket."""
    polarities = polarity_overrides or {}
    weights = mod_weights or {}

    cand_skill = int(candidate.granted_skill_level)
    cand_sock = int(candidate.socket_count)
    cand_corr = bool(candidate.corrupted)
    cand_enc = candidate.enchant_hashes[0] if candidate.enchant_hashes else "none"
    exact_key = make_bucket_key(cand_skill, cand_sock, cand_corr, candidate.enchant_hashes)

    now_dt = (
        datetime.now(timezone.utc)
        if now is None
        else (now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc))
    )
    now_ts = now_dt.timestamp()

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
        if isinstance(cached, _ParsedListing) and abs(cached.price_exalt - price_exalt) <= 1e-9:
            if candidate.listing_id and cached.listing_id == candidate.listing_id:
                continue
            if cached.skill != cand_skill or cached.sock != cand_sock:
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
        has_fee = row.get("has_buyout_fee")
        if instant_buyout_only and has_fee is not None and not bool(has_fee):
            continue
        if instant_buyout_only and has_fee is None:
            feats = _load_features(row)
            if not bool(feats.get("has_buyout_fee", False)):
                continue

        if parsed.skill != cand_skill or parsed.sock != cand_sock:
            continue

        eligible.append(parsed)

    exact_comps = [
        c
        for c in eligible
        if c.corr == cand_corr and c.primary_enc == cand_enc
    ]
    fb1_comps = [
        c
        for c in eligible
        if c.primary_enc == cand_enc
    ]
    fb2_comps = eligible

    fb1_key = f"skill{cand_skill}|sock{cand_sock}|corr*|enc:{cand_enc}"
    fb2_key = f"skill{cand_skill}|sock{cand_sock}|corr*|enc:*"

    if len(exact_comps) >= _MIN_BUCKET_COMPARABLES:
        bucket_comps = exact_comps
        bucket_key = exact_key
        bucket_fallback = False
    elif len(fb1_comps) >= _MIN_BUCKET_COMPARABLES:
        bucket_comps = fb1_comps
        bucket_key = fb1_key
        bucket_fallback = True
    elif len(fb2_comps) >= _MIN_BUCKET_COMPARABLES:
        bucket_comps = fb2_comps
        bucket_key = fb2_key
        bucket_fallback = True
    elif len(fb1_comps) > len(exact_comps):
        if len(fb2_comps) > len(fb1_comps):
            bucket_comps = fb2_comps
            bucket_key = fb2_key
        else:
            bucket_comps = fb1_comps
            bucket_key = fb1_key
        bucket_fallback = True
    elif len(fb2_comps) > len(exact_comps):
        bucket_comps = fb2_comps
        bucket_key = fb2_key
        bucket_fallback = True
    else:
        bucket_comps = exact_comps
        bucket_key = exact_key
        bucket_fallback = False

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

    cand_mods = _build_cand_mods(candidate)
    if cand_mods:
        if candidate.rarity == "rare" and len(cand_mods) >= 4:
            min_coverage = math.ceil(0.8 * len(cand_mods))
        else:
            min_coverage = len(cand_mods)
    else:
        min_coverage = 0

    # Precompute bounds/spans for candidate mods using known bounds and observed bucket range.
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
            r_lo, r_hi = known_bounds
            b_span = r_hi - r_lo
        else:
            r_lo, r_hi = obs_min, obs_max
            b_span = 0.0
        range_bounds[h] = (r_lo, r_hi)
        spans[h] = max(b_span, obs_max - obs_min, 1e-6)

    dominating: list[_ParsedListing] = []
    coverage_eligible: list[tuple[_ParsedListing, list[str]]] = []
    for comp in bucket_comps:
        shared = [h for h in cand_mods if h in comp.mod_values]
        if len(shared) < min_coverage:
            continue
        coverage_eligible.append((comp, shared))
        is_dom = True
        for h in shared:
            cand_val = float(candidate.mod_values[h])
            comp_val = comp.mod_values[h]
            tol = _TOLERANCE_FRAC * spans[h]
            if polarities.get(h, "higher") == "lower":
                if comp_val > cand_val + tol:
                    is_dom = False
                    break
            else:
                if comp_val < cand_val - tol:
                    is_dom = False
                    break
        if is_dom:
            dominating.append(comp)

    if not dominating:
        # Soft utility-ball fallback when strict Pareto finds no dominating listings.
        if len(bucket_comps) >= _MIN_SOFT_BUCKET_COMPARABLES and cand_mods:
            soft_matches: list[_ParsedListing] = []
            for comp, shared in coverage_eligible:
                if not shared:
                    continue
                total_w = 0.0
                cand_u_num = 0.0
                comp_u_num = 0.0
                for h in shared:
                    raw_w = weights.get(h, 1.0)
                    w = float(raw_w) if isinstance(raw_w, (int, float)) and math.isfinite(raw_w) and raw_w >= 0.0 else 1.0
                    pol = polarities.get(h, "higher")
                    r_lo, r_hi = range_bounds[h]
                    cand_norm = _norm_roll(float(candidate.mod_values[h]), r_lo, r_hi, pol)
                    comp_norm = _norm_roll(comp.mod_values[h], r_lo, r_hi, pol)
                    cand_u_num += w * cand_norm
                    comp_u_num += w * comp_norm
                    total_w += w
                if total_w <= 0.0:
                    continue
                u_cand = cand_u_num / total_w
                u_comp = comp_u_num / total_w
                if u_comp >= _SOFT_UTILITY_FRAC * u_cand:
                    soft_matches.append(comp)

            if soft_matches:
                recent_soft = [c for c in soft_matches if _live_age_hours(c, now_ts) <= _RECENCY_HOURS]
                selected_soft = recent_soft if recent_soft else soft_matches
                selected_soft.sort(key=lambda c: c.price_exalt)
                selected_soft = _dedup_by_seller(selected_soft)
                floor_val, trimmed = _robust_floor(selected_soft)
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

    recent = [c for c in dominating if _live_age_hours(c, now_ts) <= _RECENCY_HOURS]
    selected = recent if recent else dominating
    selected.sort(key=lambda c: c.price_exalt)
    selected = _dedup_by_seller(selected)
    floor_val, trimmed = _robust_floor(selected)

    return {
        "bucket_key": bucket_key,
        "bucket_fallback": bucket_fallback,
        "pareto_floor_exalt": floor_val,
        "comparable_ids": [c.listing_id for c in selected],
        "new_market_high_roll": False,
        "pareto_soft": False,
        "pareto_outlier_trimmed": trimmed,
    }
