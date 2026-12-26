"""Pure player-preference (Layer B) scoring without mutating market floors."""

from __future__ import annotations

import json
import math
from typing import Any

from app.features.corruption import classify_corrupted_rolls, effective_vaal_bounds
from app.schemas import ExtractedItem
from app.schemas_v2 import DesiredPref

_DIRECT_NUMERIC_FIELDS: frozenset[str] = frozenset({
    "quality", "ilvl", "socket_count", "empty_socket_count", "filled_socket_count", "granted_skill_level",
})
_DICT_SOURCES: tuple[str, ...] = ("mod_values", "local_stats", "pseudo_stats", "affix_counts")


def _as_finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fv = float(val)
    return fv if math.isfinite(fv) else None


def _load_feats_dict(listing: dict[str, Any]) -> dict[str, Any]:
    raw = listing.get("features")
    if isinstance(raw, ExtractedItem):
        return raw.model_dump()
    if isinstance(raw, dict):
        return raw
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


def resolve_pref_value(feats: dict[str, Any], target: str) -> float | None:
    """Resolve a numeric preference target from an item features dict."""
    if not target:
        return None
    for key in _DICT_SOURCES:
        src = feats.get(key)
        if isinstance(src, dict) and target in src:
            num = _as_finite_float(src[target])
            if num is not None:
                return num
    if target in _DIRECT_NUMERIC_FIELDS:
        return _as_finite_float(feats.get(target))
    return None


def resolve_extracted_value(extracted: ExtractedItem, target: str) -> float | None:
    """Resolve a numeric preference target directly from an ExtractedItem."""
    if not target:
        return None
    for key in _DICT_SOURCES:
        src = getattr(extracted, key, None)
        if isinstance(src, dict) and target in src:
            num = _as_finite_float(src[target])
            if num is not None:
                return num
    if target in _DIRECT_NUMERIC_FIELDS:
        return _as_finite_float(getattr(extracted, target, None))
    return None


def row_matches_desired_target(feats: dict[str, Any], target: str) -> bool:
    """True when a listing row meaningfully carries the desired target for Layer-A sample weighting."""
    if not target:
        return False
    for key in _DICT_SOURCES:
        src = feats.get(key)
        if isinstance(src, dict) and target in src and _as_finite_float(src[target]) is not None:
            return True
    if target in _DIRECT_NUMERIC_FIELDS:
        num = _as_finite_float(feats.get(target))
        return num is not None and num > 0.0
    return False


def _resolve_polarity(pref: DesiredPref, polarity_overrides: dict[str, str] | None) -> str:
    if polarity_overrides and pref.target in polarity_overrides:
        override = polarity_overrides[pref.target]
        if override in ("higher", "lower"):
            return override
    return "lower" if pref.polarity == "lower" else "higher"


def _extract_exact_bounds(extracted: ExtractedItem, target: str) -> tuple[float, float] | None:
    raw = extracted.mod_bounds.get(target)
    if raw is None or len(raw) != 2:
        return None
    lo, hi = _as_finite_float(raw[0]), _as_finite_float(raw[1])
    if lo is None or hi is None:
        return None
    return (lo, hi) if lo <= hi else (hi, lo)


def _meets_min(val: float, min_value: float, polarity: str) -> bool:
    return (val <= min_value) if polarity == "lower" else (val >= min_value)


def _is_over_roll(
    corrupted: bool,
    val: float | None,
    bounds: tuple[float, float] | None,
    polarity: str,
) -> bool:
    if not corrupted or val is None or bounds is None:
        return False
    lo, hi = bounds
    return (val < lo - 1e-9) if polarity == "lower" else (val > hi + 1e-9)


def _score_value(val: float, lo: float, hi: float, polarity: str, min_value: float | None) -> float:
    span = hi - lo
    if span <= 1e-9:
        if min_value is not None and not _meets_min(val, min_value, polarity):
            return 0.0
        return 1.0
    raw = (hi - val) / span if polarity == "lower" else (val - lo) / span
    return max(0.0, min(1.0, raw))


def _score_value_over_roll(
    val: float,
    lo: float,
    hi: float,
    polarity: str,
    min_value: float | None,
    corrupted: bool,
) -> float:
    """Map normal range [lo, hi] to [0, 0.75] and Vaal over-rolls to (0.75, 1.0]."""
    is_over = _is_over_roll(corrupted, val, (lo, hi), polarity)
    if not is_over:
        return 0.75 * _score_value(val, lo, hi, polarity, min_value)
    vlo, vhi = effective_vaal_bounds(lo, hi, val)
    if polarity == "lower":
        over_span = max(lo - vlo, 1e-9)
        over_frac = max(0.0, min(1.0, (lo - val) / over_span))
    else:
        over_span = max(vhi - hi, 1e-9)
        over_frac = max(0.0, min(1.0, (val - hi) / over_span))
    return 0.75 + 0.25 * over_frac


def compute_player_fit(
    extracted: ExtractedItem,
    prefs: list[DesiredPref],
    active_listings: list[dict[str, Any]],
    polarity_overrides: dict[str, str] | None = None,
) -> tuple[float | None, float | None, bool | None]:
    """Compute `(player_fit_score, desired_roll_top_pct, meets_desired_mins)` for Layer B."""
    if not prefs:
        return (None, None, None)

    cand_vals = {p.target: resolve_extracted_value(extracted, p.target) for p in prefs}
    exact_bounds = {p.target: _extract_exact_bounds(extracted, p.target) for p in prefs}
    over_c, under_c, _ = classify_corrupted_rolls(
        extracted.corrupted, extracted.mod_values, extracted.mod_bounds,
        extracted.explicit_stat_hashes, polarity_overrides,
    )
    has_vaal_oob = bool(extracted.corrupted and (over_c + under_c) > 0)
    need_emp = {p.target for p in prefs if exact_bounds.get(p.target) is None}
    emp_bounds: dict[str, tuple[float, float]] = {}
    if need_emp:
        vals_by_t: dict[str, list[float]] = {t: [] for t in need_emp}
        for t in need_emp:
            cv = cand_vals.get(t)
            if cv is not None:
                vals_by_t[t].append(cv)
        cand_id = extracted.listing_id
        for row in active_listings or ():
            if not isinstance(row, dict):
                continue
            feats = _load_feats_dict(row)
            row_id = str(row.get("listing_id") or feats.get("listing_id") or "")
            if cand_id and row_id == cand_id:
                continue
            for t in need_emp:
                rv = resolve_pref_value(feats, t)
                if rv is not None:
                    vals_by_t[t].append(rv)
        for t, vals in vals_by_t.items():
            if vals:
                emp_bounds[t] = (min(vals), max(vals))

    total_w = 0.0
    weighted_sum = 0.0
    has_req_min = False
    all_req_met = True

    for pref in prefs:
        t = pref.target
        w = max(0.0, float(pref.weight))
        pol = _resolve_polarity(pref, polarity_overrides)
        val = cand_vals.get(t)

        if pref.required and pref.min_value is not None:
            has_req_min = True
            if val is None or not _meets_min(val, float(pref.min_value), pol):
                all_req_met = False

        wants_over = bool(pref.prefer_over_roll or pref.require_over_roll)
        base_exact = exact_bounds.get(t)
        if pref.require_over_roll:
            has_req_min = True
            if not _is_over_roll(extracted.corrupted, val, base_exact, pol):
                all_req_met = False

        if val is None:
            score_01 = 0.0
        else:
            bounds = base_exact or emp_bounds.get(t)
            min_v = float(pref.min_value) if pref.min_value is not None else None
            if bounds is None:
                score_01 = 1.0 if (min_v is None or _meets_min(val, min_v, pol)) else 0.0
            elif wants_over and base_exact is not None:
                score_01 = _score_value_over_roll(
                    val, base_exact[0], base_exact[1], pol, min_v, bool(extracted.corrupted)
                )
            else:
                if has_vaal_oob and base_exact is not None:
                    bounds = effective_vaal_bounds(base_exact[0], base_exact[1], val)
                score_01 = _score_value(val, bounds[0], bounds[1], pol, min_v)

        weighted_sum += w * score_01
        total_w += w

    if total_w <= 0.0:
        return (None, None, all_req_met if has_req_min else None)

    player_fit_score = round(max(0.0, min(100.0, (weighted_sum / total_w) * 100.0)), 2)
    desired_roll_top_pct = round(min(100.0, max(0.1, 100.0 - player_fit_score)), 2)
    meets_desired_mins = all_req_met if has_req_min else None
    return (player_fit_score, desired_roll_top_pct, meets_desired_mins)
