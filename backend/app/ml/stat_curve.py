"""Stat-value price curve computation for item roll & Vaal over-roll analysis."""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from typing import Any, Literal, Mapping

import numpy as np

from app.ml.features_matrix import _load_features
from app.ml.quantile_model import predict_model_details
from app.schemas import ExtractedItem

_MAX_EXACT_VALUES = 30
_MAX_BINS = 16
_EPS = 1e-9


@dataclass(slots=True)
class _CurveRow:
    price: float
    corrupted: bool
    sockets: int
    feats: dict[str, Any]
    mod_values: dict[str, float]


def _finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    return fv if math.isfinite(fv) else None


def _round_opt(val: float | None, digits: int = 2) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    return round(float(val), digits)


def _extract_row_price(row: dict[str, Any], feats: dict[str, Any], use_net_rune_price: bool) -> float | None:
    if use_net_rune_price:
        net = _finite_float(row.get("net_price_exalt"))
        if net is None:
            net = _finite_float(feats.get("net_price_exalt"))
        if net is not None and net > 0.0:
            return net
    px = _finite_float(row.get("price_exalt"))
    return px if (px is not None and px > 0.0) else None


def _parse_bound_pair(raw: Any) -> tuple[float, float] | None:
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        return None
    lo, hi = _finite_float(raw[0]), _finite_float(raw[1])
    if lo is None or hi is None:
        return None
    return (lo, hi) if lo <= hi else (hi, lo)


def _empty_curve(total: int, filtered: int) -> dict[str, Any]:
    return {
        "total_listings": total, "filtered_listings": filtered,
        "available_stats": [], "selected_stat": None,
        "summary": {
            "clean_cost_per_point_exalt": None, "over_roll_cost_per_point_exalt": None,
            "base_max_p20_exalt": None, "over_roll_max_p20_exalt": None, "over_roll_multiplier": None,
        },
        "points": [], "steps": [],
    }


def _filter_rows(
    listings: list[dict[str, Any]],
    corrupted: Literal["all", "clean", "corrupted"],
    sockets: int | None,
    use_net_rune_price: bool,
) -> list[_CurveRow]:
    out: list[_CurveRow] = []
    for row in listings:
        if not isinstance(row, dict) or row.get("fx_status") != "ok":
            continue
        feats = _load_features(row)
        price = _extract_row_price(row, feats, use_net_rune_price)
        if feats.get("identified") is False or price is None:
            continue
        corr = bool(feats.get("corrupted", False))
        if (corrupted == "clean" and corr) or (corrupted == "corrupted" and not corr):
            continue
        raw_sock = _finite_float(feats.get("socket_count"))
        sock = int(raw_sock) if raw_sock is not None else 0
        if sockets is not None and sock != int(sockets):
            continue
        raw_mvals = feats.get("mod_values")
        mvals = {str(h): fv for h, v in raw_mvals.items() if (fv := _finite_float(v)) is not None} if isinstance(raw_mvals, dict) else {}
        out.append(_CurveRow(price=price, corrupted=corr, sockets=sock, feats=feats, mod_values=mvals))
    return out


def _discover_stats(
    rows: list[_CurveRow],
    weights: Mapping[str, float],
    polarities: Mapping[str, str],
) -> tuple[list[dict[str, Any]], dict[str, list[tuple[_CurveRow, float]]]]:
    entries_by_stat: dict[str, list[tuple[_CurveRow, float]]] = {}
    bounds_by_stat: dict[str, Counter[tuple[float, float]]] = {}
    labels_by_stat: dict[str, Counter[str]] = {}

    for r in rows:
        mbounds = r.feats.get("mod_bounds") if isinstance(r.feats.get("mod_bounds"), dict) else {}
        mlabels = r.feats.get("mod_labels") if isinstance(r.feats.get("mod_labels"), dict) else {}
        for h, v in r.mod_values.items():
            entries_by_stat.setdefault(h, []).append((r, v))
            bp = _parse_bound_pair(mbounds.get(h))
            if bp is not None:
                bounds_by_stat.setdefault(h, Counter())[bp] += 1
            lbl = mlabels.get(h)
            if isinstance(lbl, str) and lbl.strip():
                labels_by_stat.setdefault(h, Counter())[lbl.strip()] += 1

    available: list[dict[str, Any]] = []
    for h, pairs in entries_by_stat.items():
        distinct = {round(v, 6) for _, v in pairs}
        if len(distinct) < 2:
            continue
        b_counter = bounds_by_stat.get(h)
        base_bounds: list[float] | None = None
        if b_counter:
            lo, hi = b_counter.most_common(1)[0][0]
            base_bounds = [float(lo), float(hi)]
        polarity = "lower" if polarities.get(h) == "lower" else "higher"
        has_over_rolls = False
        if base_bounds is not None:
            lo, hi = base_bounds
            if polarity == "lower":
                has_over_rolls = any(v < lo - _EPS for _, v in pairs)
            else:
                has_over_rolls = any(v > hi + _EPS for _, v in pairs)
        l_counter = labels_by_stat.get(h)
        label = l_counter.most_common(1)[0][0] if l_counter else h
        w_raw = _finite_float(weights.get(h))
        weight = round(w_raw, 4) if w_raw is not None else 0.0
        available.append({
            "stat_hash": h, "label": label, "weight": weight,
            "n": len(pairs), "base_bounds": base_bounds, "has_over_rolls": has_over_rolls,
        })

    available.sort(key=lambda s: (-float(s["weight"]), not bool(s["has_over_rolls"]), -int(s["n"]), str(s["label"]).lower()))
    return available, entries_by_stat


def _group_stat_entries(entries: list[tuple[_CurveRow, float]]) -> list[tuple[float, list[_CurveRow]]]:
    distinct_rounded = sorted({round(v, 2) for _, v in entries})
    buckets: dict[float, list[_CurveRow]] = {}
    if len(distinct_rounded) <= _MAX_EXACT_VALUES:
        for r, v in entries:
            buckets.setdefault(round(v, 2), []).append(r)
    else:
        vmin, vmax = min(v for _, v in entries), max(v for _, v in entries)
        edges = np.linspace(vmin, vmax, _MAX_BINS + 1)
        mids = [round(float((edges[i] + edges[i + 1]) * 0.5), 2) for i in range(_MAX_BINS)]
        for r, v in entries:
            idx = int(np.searchsorted(edges, v, side="right")) - 1
            idx = max(0, min(_MAX_BINS - 1, idx))
            buckets.setdefault(mids[idx], []).append(r)
    return sorted(buckets.items(), key=lambda kv: kv[0])


def _predict_bucket_model_p20(
    bundle: dict[str, Any],
    bucket_rows: list[_CurveRow],
    stat_hash: str,
    value: float,
    is_over_roll: bool,
) -> float | None:
    try:
        tpl = bucket_rows[0].feats
        mod_keys = {k for r in bucket_rows for k in r.mod_values}
        med_mods = {k: float(np.median([r.mod_values[k] for r in bucket_rows if k in r.mod_values])) for k in mod_keys}
        med_mods[stat_hash] = float(value)
        enc_counter: Counter[tuple[str, ...]] = Counter()
        for r in bucket_rows:
            if isinstance((raw_enc := r.feats.get("enchant_hashes")), list):
                enc_counter[tuple(str(x) for x in raw_enc if x)] += 1
        rep_enc = list(enc_counter.most_common(1)[0][0]) if enc_counter else []
        corr_flag = True if is_over_roll else (sum(1 for r in bucket_rows if r.corrupted) * 2 > len(bucket_rows))
        raw_bounds = tpl.get("mod_bounds") if isinstance(tpl.get("mod_bounds"), dict) else {}
        rep_bounds = {str(k): bp for k, v in raw_bounds.items() if (bp := _parse_bound_pair(v)) is not None}
        med = lambda fn: int(round(float(np.median([fn(r) for r in bucket_rows]))))
        rep = ExtractedItem(
            listing_id="stat_curve_rep", item_name=str(tpl.get("item_name") or ""),
            base_type=str(tpl.get("base_type") or ""), rarity=str(tpl.get("rarity") or "unique"),
            indexed_at=str(tpl.get("indexed_at") or ""), age_hours=0.0, identified=True, corrupted=corr_flag,
            socket_count=med(lambda r: r.sockets),
            quality=med(lambda r: _finite_float(r.feats.get("quality")) or 0.0),
            ilvl=med(lambda r: _finite_float(r.feats.get("ilvl")) or 0.0),
            granted_skill_level=med(lambda r: _finite_float(r.feats.get("granted_skill_level")) or 0.0),
            enchant_hashes=rep_enc, mod_values=med_mods, mod_bounds=rep_bounds,
            explicit_stat_hashes=list(tpl.get("explicit_stat_hashes")) if isinstance(tpl.get("explicit_stat_hashes"), list) else list(med_mods.keys()),
        )
        pred = float(predict_model_details(bundle, rep)[0])
        return round(pred, 2) if math.isfinite(pred) else None
    except Exception:
        return None


def compute_stat_price_curve(
    listings: list[dict[str, Any]],
    *,
    stat_hash: str | None = None,
    corrupted: Literal["all", "clean", "corrupted"] = "all",
    sockets: int | None = None,
    mod_weights: Mapping[str, float] | None = None,
    polarity_overrides: Mapping[str, str] | None = None,
    use_net_rune_price: bool = False,
    bundle: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute quantile price curve, step costs, and Vaal over-roll multipliers for a stat."""
    total_listings = len(listings)
    filtered = _filter_rows(listings, corrupted, sockets, use_net_rune_price)
    if not filtered:
        return _empty_curve(total_listings, 0)

    eff_weights: Mapping[str, float] = (
        mod_weights if mod_weights is not None
        else (bundle.get("mod_weights") if isinstance(bundle, dict) and isinstance(bundle.get("mod_weights"), Mapping) else {})
    )
    eff_pol: Mapping[str, str] = polarity_overrides or {}
    available_stats, entries_by_stat = _discover_stats(filtered, eff_weights, eff_pol)
    if not available_stats:
        return _empty_curve(total_listings, len(filtered))

    selected_meta = next((s for s in available_stats if s["stat_hash"] == stat_hash), None) or available_stats[0]
    sel_hash = str(selected_meta["stat_hash"])
    base_bounds: list[float] | None = selected_meta["base_bounds"]
    polarity: Literal["higher", "lower"] = "lower" if eff_pol.get(sel_hash) == "lower" else "higher"

    raw_points: list[dict[str, Any]] = []
    for val, bucket_rows in _group_stat_entries(entries_by_stat[sel_hash]):
        prices = np.asarray([r.price for r in bucket_rows], dtype=np.float64)
        n = len(bucket_rows)
        clean_n = sum(1 for r in bucket_rows if not r.corrupted)
        is_over = is_under = False
        if base_bounds is not None:
            lo, hi = base_bounds
            if polarity == "lower":
                is_over, is_under = val < lo - _EPS, val > hi + _EPS
            else:
                is_over, is_under = val > hi + _EPS, val < lo - _EPS
        p20_raw = float(np.quantile(prices, 0.20))
        model_p20 = _predict_bucket_model_p20(bundle, bucket_rows, sel_hash, val, is_over) if bundle is not None else None
        raw_points.append({
            "value": float(val), "n": n, "clean_n": clean_n, "corrupted_n": n - clean_n,
            "is_over_roll": is_over, "is_under_roll": is_under,
            "min_exalt": round(float(np.min(prices)), 2),
            "p20_raw": p20_raw, "p20_exalt": round(p20_raw, 2),
            "p50_exalt": round(float(np.quantile(prices, 0.50)), 2),
            "p80_exalt": round(float(np.quantile(prices, 0.80)), 2),
            "model_p20_exalt": model_p20,
        })

    non_over = [p for p in raw_points if not p["is_over_roll"]]
    base_max_raw: float | None = None
    if non_over:
        if base_bounds is not None:
            target = base_bounds[0] if polarity == "lower" else base_bounds[1]
            anchor = min(non_over, key=lambda p: (abs(p["value"] - target), -p["value"] if polarity == "higher" else p["value"]))
            base_max_raw = float(anchor["p20_raw"])
        else:
            anchor = non_over[0] if polarity == "lower" else non_over[-1]
            base_max_raw = float(anchor["p20_raw"])

    points: list[dict[str, Any]] = []
    steps: list[dict[str, Any]] = []
    clean_cpp: list[float] = []
    over_cpp: list[float] = []
    for i, rp in enumerate(raw_points):
        mult_base = _round_opt(rp["p20_raw"] / base_max_raw) if (base_max_raw and base_max_raw > 0.0) else None
        delta_p20: float | None = None
        delta_cpp: float | None = None
        mult_prev: float | None = None
        if i > 0:
            prev = raw_points[i - 1]
            diff_p20 = rp["p20_raw"] - prev["p20_raw"]
            diff_val = rp["value"] - prev["value"]
            raw_cpp = (diff_p20 / diff_val) if abs(diff_val) > _EPS else None
            delta_p20 = round(diff_p20, 2)
            delta_cpp = _round_opt(raw_cpp)
            mult_prev = _round_opt(rp["p20_raw"] / prev["p20_raw"]) if prev["p20_raw"] > 0.0 else None
            is_corr_step = bool(prev["is_over_roll"] or rp["is_over_roll"]) if polarity == "lower" else bool(rp["is_over_roll"])
            if raw_cpp is not None:
                (over_cpp if is_corr_step else clean_cpp).append(raw_cpp)
            steps.append({
                "from_val": prev["value"], "to_val": rp["value"], "is_corruption_step": is_corr_step,
                "from_p20_exalt": prev["p20_exalt"], "to_p20_exalt": rp["p20_exalt"],
                "delta_exalt": delta_p20, "cost_per_point_exalt": delta_cpp,
                "multiplier": mult_prev, "to_n": rp["n"],
            })
        points.append({k: v for k, v in rp.items() if k != "p20_raw"} | {
            "delta_p20_exalt": delta_p20, "delta_p20_per_point": delta_cpp,
            "mult_vs_prev": mult_prev, "mult_vs_base_max": mult_base,
        })

    over_pts = [p["p20_raw"] for p in raw_points if p["is_over_roll"]]
    over_max_raw = max(over_pts) if over_pts else None
    over_mult = (
        over_max_raw / base_max_raw
        if (over_max_raw is not None and base_max_raw is not None and over_max_raw > 0.0 and base_max_raw > 0.0)
        else None
    )
    return {
        "total_listings": total_listings, "filtered_listings": len(filtered),
        "available_stats": available_stats,
        "selected_stat": {"stat_hash": sel_hash, "label": selected_meta["label"], "base_bounds": base_bounds, "polarity": polarity},
        "summary": {
            "clean_cost_per_point_exalt": _round_opt(float(np.mean(clean_cpp))) if clean_cpp else None,
            "over_roll_cost_per_point_exalt": _round_opt(float(np.mean(over_cpp))) if over_cpp else None,
            "base_max_p20_exalt": _round_opt(base_max_raw),
            "over_roll_max_p20_exalt": _round_opt(over_max_raw),
            "over_roll_multiplier": _round_opt(over_mult),
        },
        "points": points, "steps": steps,
    }
