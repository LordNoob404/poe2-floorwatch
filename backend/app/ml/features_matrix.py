"""Feature matrix encoding, schema selection, and safe monotonicity weights."""

from __future__ import annotations

import json
import math
from collections import Counter
from datetime import datetime, timezone
from typing import Any

import numpy as np
from scipy.stats import spearmanr

from app.features.corruption import classify_corrupted_rolls
from app.ml.hierarchy import (
    _MIN_SIGMA,
    _fit_hierarchical_baselines,
    _fit_hierarchical_sigmas,
    _lookup_baselines,
    _lookup_hierarchical,
    canonical_enchant_key,
)
from app.schemas import ExtractedItem

_DRAWBACK_KEYWORDS: tuple[str, ...] = ("reduced", "less", "slower", "damage taken", "cost", "penalty", "minus")
_LOCAL_STAT_KEYS: tuple[str, ...] = ("dps", "pdps", "edps", "ar", "ev", "es", "aps", "crit")
_AFFIX_KEYS: tuple[str, ...] = ("open_prefixes", "open_suffixes")
_PSEUDO_KEYS: tuple[str, ...] = (
    "total_ele_res", "total_all_res", "total_attributes",
    "effective_life_es", "total_life", "move_speed", "defense_total",
)
_SPECIAL_MOD_KEYS: tuple[str, ...] = (
    "sanctified", "twice_corrupted", "mutated",
    "corrupted_implicit", "fractured", "desecrated",
)
_ALL_EXTRA_KEYS: tuple[str, ...] = (
    *_LOCAL_STAT_KEYS, *_AFFIX_KEYS, *_PSEUDO_KEYS,
    "socketed_rune_count", "empty_socket_count", "socketed_value_exalt",
    "corrupted_over_rolls", "corrupted_under_rolls",
    *_SPECIAL_MOD_KEYS,
)
_POSITIVE_EXTRA_KEYS: frozenset[str] = frozenset(
    (*_LOCAL_STAT_KEYS, *_PSEUDO_KEYS, "socketed_value_exalt", "corrupted_over_rolls")
)
_NEGATIVE_EXTRA_KEYS: frozenset[str] = frozenset(("corrupted_under_rolls",))
_SOLD_WEIGHT_MULT = 2.5
_MOD_WEIGHT_PRIOR = 0.25
_MOD_WEIGHT_PSEUDOCOUNT = 20.0


def _extract_extra_value(
    feats: dict[str, Any], key: str, polarity_overrides: dict[str, str] | None = None
) -> float:
    if key in _LOCAL_STAT_KEYS:
        src = feats.get("local_stats")
        val = src.get(key) if isinstance(src, dict) else 0.0
    elif key in _AFFIX_KEYS:
        src = feats.get("affix_counts")
        val = src.get(key) if isinstance(src, dict) else 0.0
    elif key in _PSEUDO_KEYS:
        src = feats.get("pseudo_stats")
        val = src.get(key) if isinstance(src, dict) else 0.0
    elif key in _SPECIAL_MOD_KEYS:
        src = feats.get("special_mod_counts")
        val = src.get(key) if isinstance(src, dict) else 0.0
    elif key == "socketed_rune_count":
        val = feats.get("socketed_rune_count", 0)
    elif key == "empty_socket_count":
        val = feats.get("empty_socket_count", 0)
    elif key == "socketed_value_exalt":
        val = feats.get("socketed_value_exalt")
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)) and float(val) > 0.0:
            return math.log1p(float(val))
        return 0.0
    elif key in ("corrupted_over_rolls", "corrupted_under_rolls"):
        over, under, _ = classify_corrupted_rolls(
            bool(feats.get("corrupted", False)),
            feats.get("mod_values") if isinstance(feats.get("mod_values"), dict) else None,
            feats.get("mod_bounds") if isinstance(feats.get("mod_bounds"), dict) else None,
            feats.get("explicit_stat_hashes") if isinstance(feats.get("explicit_stat_hashes"), list) else None,
            polarity_overrides,
        )
        return float(over if key == "corrupted_over_rolls" else under)
    else:
        return 0.0
    return float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)) else 0.0


def _extract_account_name(row: dict[str, Any], feats: dict[str, Any]) -> str | None:
    raw = feats.get("account_name")
    if not isinstance(raw, str):
        raw = row.get("account_name")
    return raw.strip().lower() if isinstance(raw, str) and raw.strip() else None


def _load_features(listing: dict[str, Any]) -> dict[str, Any]:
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


def _extract_age_hours(listing: dict[str, Any], feats: dict[str, Any], now: datetime | None = None) -> float:
    indexed = listing.get("indexed_at") or feats.get("indexed_at")
    if isinstance(indexed, str) and indexed.strip():
        text = indexed.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            now_dt = datetime.now(timezone.utc) if now is None else (now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc))
            return max(0.0, (now_dt - dt.astimezone(timezone.utc)).total_seconds() / 3600.0)
        except ValueError:
            pass
    age = feats.get("age_hours")
    return max(0.0, float(age)) if isinstance(age, (int, float)) and not isinstance(age, bool) else 0.0


def _row_to_vector(
    feats: dict[str, Any],
    stat_hash_index: dict[str, int],
    enchant_index: dict[str, int],
    frequent_enchant_set: set[str],
    extra_feature_keys: list[str],
    n_features: int,
    age_hours: float,
    polarity_overrides: dict[str, str] | None = None,
) -> np.ndarray:
    n_stats = len(stat_hash_index)
    vec = np.zeros(n_features, dtype=np.float64)
    if n_stats > 0:
        vec[:n_stats] = np.nan
    mvals = feats.get("mod_values")
    if isinstance(mvals, dict):
        for h, v in mvals.items():
            idx = stat_hash_index.get(h)
            if idx is not None and isinstance(v, (int, float)) and not isinstance(v, bool):
                vec[idx] = float(v)

    base = n_stats
    vec[base] = float(feats.get("granted_skill_level") or 0)
    vec[base + 1] = float(feats.get("socket_count") or 0)
    vec[base + 2] = 1.0 if bool(feats.get("corrupted", False)) else 0.0
    vec[base + 3] = float(feats.get("quality") or 0)
    vec[base + 4] = float(feats.get("ilvl") or 0)

    enc_base = base + 5
    enc_list = feats.get("enchant_hashes") if isinstance(feats.get("enchant_hashes"), list) else []
    has_other = False
    for enc in enc_list:
        es = str(enc)
        if (e_idx := enchant_index.get(es)) is not None:
            vec[enc_base + e_idx] = 1.0
        elif es not in frequent_enchant_set:
            has_other = True
    if len(enc_list) >= 2 and (ck := canonical_enchant_key(enc_list)) != "none" and (c_idx := enchant_index.get(ck)) is not None:
        vec[enc_base + c_idx] = 1.0
    other_idx = enc_base + len(enchant_index)
    vec[other_idx] = 1.0 if has_other else 0.0

    extra_base = other_idx + 1
    for j, ek in enumerate(extra_feature_keys):
        vec[extra_base + j] = _extract_extra_value(feats, ek, polarity_overrides=polarity_overrides)
    # Keep log1p(age_hours) strictly as the final feature index (-1).
    vec[extra_base + len(extra_feature_keys)] = math.log1p(round(max(0.0, age_hours), 2))
    return vec


def _candidate_to_vector(
    bundle: dict[str, Any],
    candidate: ExtractedItem,
    socketed_value_exalt: float | None = None,
) -> np.ndarray:
    n_stats: int = bundle["n_stats"]
    n_enchants: int = bundle["n_enchants"]
    n_features: int = bundle["n_features"]
    stat_hash_index: dict[str, int] = bundle["stat_hash_index"]
    enchant_index: dict[str, int] = bundle["enchant_index"]
    frequent_enchant_set: set[str] = bundle["frequent_enchant_set"]
    extra_feature_keys: list[str] = bundle.get("extra_feature_keys") or []

    x = np.zeros((1, n_features), dtype=np.float64)
    if n_stats > 0:
        x[0, :n_stats] = np.nan
    for h, v in (candidate.mod_values or {}).items():
        if (idx := stat_hash_index.get(h)) is not None:
            x[0, idx] = float(v)

    base = n_stats
    x[0, base : base + 5] = (
        float(candidate.granted_skill_level), float(candidate.socket_count),
        1.0 if candidate.corrupted else 0.0, float(candidate.quality), float(candidate.ilvl),
    )
    enc_base, has_other = base + 5, False
    for enc in candidate.enchant_hashes:
        if (e_idx := enchant_index.get(enc)) is not None:
            x[0, enc_base + e_idx] = 1.0
        elif enc not in frequent_enchant_set:
            has_other = True
    if len(candidate.enchant_hashes) >= 2 and (ck := canonical_enchant_key(candidate.enchant_hashes)) != "none" and (c_idx := enchant_index.get(ck)) is not None:
        x[0, enc_base + c_idx] = 1.0
    other_idx = enc_base + n_enchants
    x[0, other_idx] = 1.0 if has_other else 0.0

    if extra_feature_keys:
        eff_sock_val = socketed_value_exalt if socketed_value_exalt is not None else candidate.socketed_value_exalt
        feats_dict = {
            "corrupted": candidate.corrupted, "mod_values": candidate.mod_values,
            "mod_bounds": candidate.mod_bounds, "explicit_stat_hashes": candidate.explicit_stat_hashes,
            "local_stats": candidate.local_stats, "affix_counts": candidate.affix_counts,
            "pseudo_stats": candidate.pseudo_stats, "socketed_rune_count": candidate.socketed_rune_count,
            "empty_socket_count": candidate.empty_socket_count,
            "socketed_value_exalt": eff_sock_val,
            "special_mod_counts": candidate.special_mod_counts,
        }
        bundle_pol = bundle.get("polarity_overrides")
        for j, ek in enumerate(extra_feature_keys):
            x[0, other_idx + 1 + j] = _extract_extra_value(feats_dict, ek, polarity_overrides=bundle_pol)
    return x  # age_hours = 0.0 -> log1p(0.0) == 0.0


def compute_feature_schema_and_weights(
    clean_rows: list[tuple[dict[str, Any], float, float, str, list[str], bool, str | None]],
    polarities: dict[str, str],
    focus_only_targets: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Build design matrix `X`, sample weights, hierarchical baselines, and safe `monotonic_cst`."""
    n_samples = len(clean_rows)
    stat_hash_counts: Counter[str] = Counter()
    rare_count = 0
    mod_labels_map: dict[str, str] = {}
    enc_counter: Counter[str] = Counter()
    active_extra_set: set[str] = set()
    seller_bucket_counts: Counter[tuple[str, str]] = Counter()

    for feats, _, _, bkey, _, _, account_name in clean_rows:
        if str(feats.get("rarity") or "").lower() == "rare":
            rare_count += 1
        if isinstance((mvals := feats.get("mod_values")), dict):
            stat_hash_counts.update(
                str(h) for h, v in mvals.items() if isinstance(v, (int, float)) and not isinstance(v, bool)
            )
        if isinstance((mlabels := feats.get("mod_labels")), dict):
            for h, lbl in mlabels.items():
                sh = str(h)
                if sh not in mod_labels_map and isinstance(lbl, str) and lbl.strip():
                    mod_labels_map[sh] = lbl.strip()
        if isinstance((raw_encs := feats.get("enchant_hashes")), list):
            enc_tokens = {str(x) for x in raw_encs if x}
            if len(enc_tokens) >= 2 and "+" in (ck := canonical_enchant_key(raw_encs)):
                enc_tokens.add(ck)
            enc_counter.update(enc_tokens)
        for ek in _ALL_EXTRA_KEYS:
            if ek not in active_extra_set and _extract_extra_value(feats, ek, polarity_overrides=polarities) != 0.0:
                active_extra_set.add(ek)
        if account_name:
            seller_bucket_counts[(bkey, account_name)] += 1

    if focus_only_targets and any(t in stat_hash_counts for t in focus_only_targets):
        # Drop unselected default explicit.* stats while keeping Vaal enchants/implicits/runes.
        stat_hash_counts = Counter({
            h: cnt for h, cnt in stat_hash_counts.items()
            if (not h.startswith("explicit.")) or (h in focus_only_targets)
        })
    if rare_count >= max(1, n_samples // 2) and len(stat_hash_counts) > 12:
        min_rare_support = max(3, int(0.05 * n_samples))
        pruned = sorted(h for h, cnt in stat_hash_counts.items() if cnt >= min_rare_support)
        stat_hashes = pruned if pruned else sorted(stat_hash_counts)
    else:
        stat_hashes = sorted(stat_hash_counts)
    min_enc_count = max(3, int(0.02 * n_samples))
    frequent_enchants = sorted(h for h, cnt in enc_counter.items() if cnt >= min_enc_count)
    extra_feature_keys = [k for k in _ALL_EXTRA_KEYS if k in active_extra_set]
    stat_hash_index = {h: i for i, h in enumerate(stat_hashes)}
    enchant_index = {h: i for i, h in enumerate(frequent_enchants)}
    frequent_enchant_set = set(frequent_enchants)
    n_features = len(stat_hashes) + 5 + len(frequent_enchants) + 1 + len(extra_feature_keys) + 1

    X = np.empty((n_samples, n_features), dtype=np.float64)
    prices = np.empty(n_samples, dtype=np.float64)
    sample_weights = np.empty(n_samples, dtype=np.float64)
    bkeys: list[str] = []
    hier_lists: list[list[str]] = []
    median_age = float(np.median([r[2] for r in clean_rows])) if clean_rows else 48.0
    half_life = min(168.0, max(48.0, median_age))
    decay_k = math.log(2.0) / half_life

    for i, (feats, price, age_hours, bkey, hier_chain, estimated_sold, account_name) in enumerate(clean_rows):
        X[i] = _row_to_vector(
            feats, stat_hash_index, enchant_index, frequent_enchant_set,
            extra_feature_keys, n_features, age_hours, polarity_overrides=polarities,
        )
        prices[i] = price
        w = max(0.05, math.exp(-decay_k * age_hours)) * (_SOLD_WEIGHT_MULT if estimated_sold else 1.0)
        if account_name and (cnt := seller_bucket_counts.get((bkey, account_name), 1)) > 1:
            w /= float(cnt)
        sample_weights[i] = w
        bkeys.append(bkey)
        hier_lists.append(hier_chain)
    y = np.log(prices)

    global_q20, global_q50, hier_q20, hier_q50 = _fit_hierarchical_baselines(
        hier_lists, y, sample_weights=sample_weights
    )
    final_base_20, final_base_50 = _lookup_baselines(hier_lists, global_q20, global_q50, hier_q20, hier_q50)
    raw_res = y - final_base_50
    global_res_sigma = max(_MIN_SIGMA, 1.4826 * float(np.median(np.abs(raw_res)))) if raw_res.size else _MIN_SIGMA
    hier_res_sigma = _fit_hierarchical_sigmas(
        hier_lists, np.abs(raw_res), global_res_sigma, sample_weights=sample_weights
    )
    std_residuals_50 = np.asarray(
        [raw_res[i] / max(_MIN_SIGMA, _lookup_hierarchical(hier_lists[i], hier_res_sigma, global_res_sigma)) for i in range(n_samples)],
        dtype=np.float64,
    )

    mod_weights: dict[str, float] = {}
    negative_mod_warnings: list[str] = []
    drawback_mod_hashes: set[str] = set()
    stat_monotone: list[int] = []
    for h in stat_hashes:
        col = X[:, stat_hash_index[h]]
        valid = np.isfinite(col) & np.isfinite(std_residuals_50)
        n_valid = int(np.sum(valid))
        corr: float | None = None
        if n_valid >= 5 and float(np.ptp(col[valid])) > 0.0 and float(np.ptp(std_residuals_50[valid])) > 0.0:
            raw_corr = float(spearmanr(col[valid], std_residuals_50[valid]).statistic)
            corr = raw_corr if math.isfinite(raw_corr) else None
        if corr is not None:
            shrunk_w = (n_valid / (n_valid + _MOD_WEIGHT_PSEUDOCOUNT)) * abs(corr) + (
                _MOD_WEIGHT_PSEUDOCOUNT / (n_valid + _MOD_WEIGHT_PSEUDOCOUNT)
            ) * _MOD_WEIGHT_PRIOR
            mod_weights[h] = max(0.05, shrunk_w)
        else:
            mod_weights[h] = _MOD_WEIGHT_PRIOR
        override = polarities.get(h)
        is_drawback = any(kw in mod_labels_map.get(h, "").lower() for kw in _DRAWBACK_KEYWORDS)
        if override == "lower":
            stat_monotone.append(-1)
        elif override == "higher":
            stat_monotone.append(1)
        elif is_drawback:
            drawback_mod_hashes.add(h)
            stat_monotone.append(-1 if (corr is None or corr <= 0.05) else 0)
        elif n_valid >= 10 and corr is not None and corr < -0.25:
            stat_monotone.append(0)
            negative_mod_warnings.append(h)
            drawback_mod_hashes.add(h)
        else:
            stat_monotone.append(1)

    monotonic_cst = [*stat_monotone, 1, 1, 0, 1, 0, *([0] * (len(frequent_enchants) + 1))]
    monotonic_cst.extend(1 if ek in _POSITIVE_EXTRA_KEYS else (-1 if ek in _NEGATIVE_EXTRA_KEYS else 0) for ek in extra_feature_keys)
    monotonic_cst.append(1)  # log1p(age_hours)

    return {
        "stat_hashes": stat_hashes, "stat_hash_index": stat_hash_index,
        "frequent_enchants": frequent_enchants, "enchant_index": enchant_index,
        "frequent_enchant_set": frequent_enchant_set, "extra_feature_keys": extra_feature_keys,
        "n_features": n_features, "X": X, "prices": prices, "y": y,
        "sample_weights": sample_weights, "bkeys": bkeys, "hier_lists": hier_lists,
        "global_q20": global_q20, "global_q50": global_q50,
        "hier_q20": hier_q20, "hier_q50": hier_q50,
        "final_base_20": final_base_20, "final_base_50": final_base_50,
        "mod_weights": mod_weights, "negative_mod_warnings": negative_mod_warnings,
        "drawback_mod_hashes": sorted(drawback_mod_hashes),
        "monotonic_cst": monotonic_cst,
    }
