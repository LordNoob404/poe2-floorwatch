"""Quantile regression clearing-floor model (bucket-centered monotonic dual-quantile q=0.20 & q=0.50)."""

from __future__ import annotations

import json
import math
import pickle
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
from scipy.stats import spearmanr
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.model_selection import KFold, StratifiedKFold

from app.ml.pareto import make_bucket_key
from app.schemas import ExtractedItem, ModelDiagnostics

MIN_DUAL_SAMPLES = 20
MAX_AGE_HOURS = 336.0
DEFAULT_MODELS_DIR = Path(__file__).resolve().parents[2] / "data" / "models"

_DRAWBACK_KEYWORDS: tuple[str, ...] = (
    "reduced",
    "less",
    "slower",
    "damage taken",
    "cost",
    "penalty",
    "minus",
)
_LOCAL_STAT_KEYS: tuple[str, ...] = ("dps", "pdps", "edps", "ar", "ev", "es", "aps", "crit")
_AFFIX_KEYS: tuple[str, ...] = ("open_prefixes", "open_suffixes")
_PSEUDO_KEYS: tuple[str, ...] = ("total_ele_res", "total_all_res", "total_attributes")
_ALL_EXTRA_KEYS: tuple[str, ...] = (
    *_LOCAL_STAT_KEYS,
    *_AFFIX_KEYS,
    *_PSEUDO_KEYS,
    "socketed_rune_count",
)
_POSITIVE_EXTRA_KEYS: frozenset[str] = frozenset((*_LOCAL_STAT_KEYS, *_PSEUDO_KEYS))
_HIER_SHRINK_M = 5.0
_MIN_SIGMA = 0.03
_SOLD_WEIGHT_MULT = 2.5


def _bucket_hierarchy(skill: int, sock: int, corr: bool, primary_enc: str) -> list[str]:
    """Return structural bucket hierarchy from most specific (exact) to `__global__`."""
    exact = make_bucket_key(skill, sock, corr, [primary_enc] if primary_enc != "none" else [])
    return [
        exact,
        f"skill{int(skill)}|sock{int(sock)}|corr*|enc:{primary_enc}",
        f"skill{int(skill)}|sock{int(sock)}|corr*|enc:*",
        f"skill{int(skill)}|sock*",
        "__global__",
    ]


def _extract_extra_value(feats: dict[str, Any], key: str) -> float:
    if key in _LOCAL_STAT_KEYS:
        src = feats.get("local_stats")
        val = src.get(key) if isinstance(src, dict) else 0.0
    elif key in _AFFIX_KEYS:
        src = feats.get("affix_counts")
        val = src.get(key) if isinstance(src, dict) else 0.0
    elif key in _PSEUDO_KEYS:
        src = feats.get("pseudo_stats")
        val = src.get(key) if isinstance(src, dict) else 0.0
    elif key == "socketed_rune_count":
        val = feats.get("socketed_rune_count", 0)
    else:
        return 0.0
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
        return float(val)
    return 0.0


def _extract_account_name(row: dict[str, Any], feats: dict[str, Any]) -> str | None:
    raw = feats.get("account_name")
    if not isinstance(raw, str):
        raw = row.get("account_name")
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned:
            return cleaned
    return None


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


def _extract_age_hours(
    listing: dict[str, Any],
    feats: dict[str, Any],
    now: datetime | None = None,
) -> float:
    indexed = listing.get("indexed_at") or feats.get("indexed_at")
    if isinstance(indexed, str) and indexed.strip():
        text = indexed.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            now_dt = (
                datetime.now(timezone.utc)
                if now is None
                else (now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc))
            )
            delta = (now_dt - dt.astimezone(timezone.utc)).total_seconds()
            return max(0.0, delta / 3600.0)
        except ValueError:
            pass
    age = feats.get("age_hours")
    if isinstance(age, (int, float)) and not isinstance(age, bool):
        return max(0.0, float(age))
    return 0.0


def _pinball_loss(y_true: np.ndarray, y_pred: np.ndarray, quantile: float = 0.20) -> float:
    diff = y_true - y_pred
    loss = np.where(diff >= 0.0, quantile * diff, (quantile - 1.0) * diff)
    return float(np.mean(loss))


def _fit_hierarchical_baselines(
    hier_lists: list[list[str]],
    y: np.ndarray,
    m: float = _HIER_SHRINK_M,
) -> tuple[float, float, dict[str, float], dict[str, float]]:
    """Empirical-Bayes hierarchical shrinkage of q20/q50 log-price baselines."""
    global_q20 = float(np.quantile(y, 0.20))
    global_q50 = float(np.quantile(y, 0.50))

    depth = len(hier_lists[0]) if hier_lists else 5
    grouped_by_level: list[dict[str, list[float]]] = [{} for _ in range(depth)]
    parent_map: dict[str, str] = {}

    for chain, val in zip(hier_lists, y):
        fval = float(val)
        for lvl, node in enumerate(chain):
            grouped_by_level[lvl].setdefault(node, []).append(fval)
            if lvl + 1 < len(chain):
                parent_map[node] = chain[lvl + 1]

    hier_q20: dict[str, float] = {"__global__": global_q20}
    hier_q50: dict[str, float] = {"__global__": global_q50}

    for lvl in range(depth - 2, -1, -1):
        for node, vals in grouped_by_level[lvl].items():
            parent = parent_map.get(node, "__global__")
            parent_20 = hier_q20.get(parent, global_q20)
            parent_50 = hier_q50.get(parent, global_q50)
            n = len(vals)
            w = n / (n + m)
            arr = np.asarray(vals, dtype=np.float64)
            hier_q20[node] = w * float(np.quantile(arr, 0.20)) + (1.0 - w) * parent_20
            hier_q50[node] = w * float(np.quantile(arr, 0.50)) + (1.0 - w) * parent_50

    return global_q20, global_q50, hier_q20, hier_q50


def _fit_hierarchical_sigmas(
    hier_lists: list[list[str]],
    abs_residuals: np.ndarray,
    global_oof_sigma: float,
    m: float = _HIER_SHRINK_M,
) -> dict[str, float]:
    """Empirical-Bayes hierarchical shrinkage of per-bucket robust MAD OOF sigma."""
    depth = len(hier_lists[0]) if hier_lists else 5
    grouped_by_level: list[dict[str, list[float]]] = [{} for _ in range(depth)]
    parent_map: dict[str, str] = {}

    for chain, r in zip(hier_lists, abs_residuals):
        fr = float(r)
        for lvl, node in enumerate(chain):
            grouped_by_level[lvl].setdefault(node, []).append(fr)
            if lvl + 1 < len(chain):
                parent_map[node] = chain[lvl + 1]

    hier_sigma: dict[str, float] = {"__global__": max(_MIN_SIGMA, global_oof_sigma)}
    for lvl in range(depth - 2, -1, -1):
        for node, vals in grouped_by_level[lvl].items():
            parent = parent_map.get(node, "__global__")
            p_sigma = hier_sigma.get(parent, global_oof_sigma)
            n = len(vals)
            w = n / (n + m)
            node_sigma = max(_MIN_SIGMA, 1.4826 * float(np.median(np.asarray(vals, dtype=np.float64))))
            hier_sigma[node] = max(_MIN_SIGMA, w * node_sigma + (1.0 - w) * p_sigma)
    return hier_sigma


def _lookup_hierarchical(
    chain: list[str],
    hier_map: dict[str, float],
    fallback: float,
) -> float:
    for node in chain:
        val = hier_map.get(node)
        if val is not None:
            return float(val)
    return float(fallback)


def _lookup_baselines(
    hier_lists: list[list[str]],
    global_q20: float,
    global_q50: float,
    hier_q20: dict[str, float],
    hier_q50: dict[str, float],
) -> tuple[np.ndarray, np.ndarray]:
    b20 = np.asarray([_lookup_hierarchical(ch, hier_q20, global_q20) for ch in hier_lists], dtype=np.float64)
    b50 = np.asarray([_lookup_hierarchical(ch, hier_q50, global_q50) for ch in hier_lists], dtype=np.float64)
    return b20, b50


def _make_regressor(
    n_samples: int,
    quantile: float = 0.20,
    monotonic_cst: list[int] | None = None,
) -> HistGradientBoostingRegressor:
    min_samples_leaf = max(5, min(15, n_samples // 15))
    return HistGradientBoostingRegressor(
        loss="quantile",
        quantile=quantile,
        max_depth=4,
        min_samples_leaf=min_samples_leaf,
        learning_rate=0.06,
        max_iter=150,
        l2_regularization=0.1,
        monotonic_cst=monotonic_cst,
        random_state=42,
    )


def _row_to_vector(
    feats: dict[str, Any],
    stat_hash_index: dict[str, int],
    enchant_index: dict[str, int],
    frequent_enchant_set: set[str],
    extra_feature_keys: list[str],
    n_features: int,
    age_hours: float,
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
    raw_encs = feats.get("enchant_hashes")
    enc_list = raw_encs if isinstance(raw_encs, list) else []
    has_other = False
    for enc in enc_list:
        enc_str = str(enc)
        e_idx = enchant_index.get(enc_str)
        if e_idx is not None:
            vec[enc_base + e_idx] = 1.0
        elif enc_str not in frequent_enchant_set:
            has_other = True

    other_idx = enc_base + len(enchant_index)
    vec[other_idx] = 1.0 if has_other else 0.0

    extra_base = other_idx + 1
    for j, ek in enumerate(extra_feature_keys):
        vec[extra_base + j] = _extract_extra_value(feats, ek)

    # Keep log1p(age_hours) strictly as the final feature index (-1).
    vec[extra_base + len(extra_feature_keys)] = math.log1p(round(max(0.0, age_hours), 2))
    return vec


def _build_mad_upper_cutoff(log_ps: list[float]) -> float:
    arr = np.asarray(log_ps, dtype=np.float64)
    med = float(np.median(arr))
    mad = float(np.median(np.abs(arr - med)))
    return med + 3.5 * max(1.4826 * mad, 0.15)


def train_quantile_model(
    search_id: str,
    listings: list[dict[str, Any]],
    models_dir: Path | str | None = None,
    instant_buyout_only: bool = True,
    polarity_overrides: dict[str, str] | None = None,
    now: datetime | None = None,
) -> tuple[ModelDiagnostics, dict[str, Any] | None]:
    """Train bucket-centered monotonic dual-quantile (q=0.20 & q=0.50) models and persist pickle bundle."""
    trained_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    target_dir = Path(models_dir) if models_dir is not None else DEFAULT_MODELS_DIR
    polarities = polarity_overrides or {}

    # 1. Training hygiene filter.
    # Tuple: (feats, price_exalt, age_hours, bkey, hier_chain, estimated_sold, account_name)
    valid_rows: list[tuple[dict[str, Any], float, float, str, list[str], bool, str | None]] = []
    for row in listings:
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

        feats = _load_features(row)
        has_fee = row.get("has_buyout_fee")
        if has_fee is None:
            has_fee = feats.get("has_buyout_fee", False)
        if instant_buyout_only and not bool(has_fee):
            continue

        age_hours = _extract_age_hours(row, feats, now=now)
        if age_hours > MAX_AGE_HOURS:
            continue

        skill = int(feats.get("granted_skill_level") or 0)
        sock = int(feats.get("socket_count") or 0)
        corr = bool(feats.get("corrupted", False))
        enc_list = feats.get("enchant_hashes") if isinstance(feats.get("enchant_hashes"), list) else []
        primary_enc = str(enc_list[0]) if enc_list else "none"
        hier_chain = _bucket_hierarchy(skill, sock, corr, primary_enc)
        bkey = hier_chain[0]
        estimated_sold = bool(row.get("estimated_sold"))
        account_name = _extract_account_name(row, feats)
        valid_rows.append((feats, price_exalt, age_hours, bkey, hier_chain, estimated_sold, account_name))

    # 2. Robust log-space MAD upper-tail fence (per bucket if size >= 10, else global).
    clean_rows: list[tuple[dict[str, Any], float, float, str, list[str], bool, str | None]] = []
    if valid_rows:
        global_cutoff = _build_mad_upper_cutoff([math.log(r[1]) for r in valid_rows])
        bucket_log_prices: dict[str, list[float]] = {}
        for _, price, _, bkey, _, _, _ in valid_rows:
            bucket_log_prices.setdefault(bkey, []).append(math.log(price))
        bucket_cutoffs: dict[str, float] = {
            bk: _build_mad_upper_cutoff(lps) for bk, lps in bucket_log_prices.items() if len(lps) >= 10
        }
        for rec in valid_rows:
            _, price, _, bkey, _, _, _ = rec
            cutoff = bucket_cutoffs.get(bkey, global_cutoff)
            if math.log(price) <= cutoff:
                clean_rows.append(rec)

    n_samples = len(clean_rows)
    if n_samples < MIN_DUAL_SAMPLES:
        return (
            ModelDiagnostics(
                sample_count=n_samples,
                mode="pareto_only",
                cv_pinball_loss=None,
                cv_mdape=None,
                cv_coverage=None,
                cv_skill_score=None,
                oof_sigma=None,
                cal_shift_log=None,
                feature_schema={},
                artifact_path=None,
                trained_at=trained_at,
            ),
            None,
        )

    # 3. Feature schema, labels & rare gear extra features.
    stat_hash_set: set[str] = set()
    mod_labels_map: dict[str, str] = {}
    enc_counter: Counter[str] = Counter()
    active_extra_set: set[str] = set()
    seller_bucket_counts: Counter[tuple[str, str]] = Counter()

    for feats, _, _, bkey, _, _, account_name in clean_rows:
        mvals = feats.get("mod_values")
        if isinstance(mvals, dict):
            for h, v in mvals.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    stat_hash_set.add(str(h))
        mlabels = feats.get("mod_labels")
        if isinstance(mlabels, dict):
            for h, lbl in mlabels.items():
                sh = str(h)
                if sh not in mod_labels_map and isinstance(lbl, str) and lbl.strip():
                    mod_labels_map[sh] = lbl.strip()
        raw_encs = feats.get("enchant_hashes")
        if isinstance(raw_encs, list):
            for e in set(str(x) for x in raw_encs if x):
                enc_counter[e] += 1
        for ek in _ALL_EXTRA_KEYS:
            if ek not in active_extra_set and _extract_extra_value(feats, ek) != 0.0:
                active_extra_set.add(ek)
        if account_name:
            seller_bucket_counts[(bkey, account_name)] += 1

    stat_hashes = sorted(stat_hash_set)
    min_enc_count = max(3, int(0.02 * n_samples))
    frequent_enchants = sorted(h for h, cnt in enc_counter.items() if cnt >= min_enc_count)
    extra_feature_keys = [k for k in _ALL_EXTRA_KEYS if k in active_extra_set]

    stat_hash_index = {h: i for i, h in enumerate(stat_hashes)}
    enchant_index = {h: i for i, h in enumerate(frequent_enchants)}
    frequent_enchant_set = set(frequent_enchants)

    # stats + skill + sock + corr + quality + ilvl + freq enchants + enc:other + extras + log1p(age)
    n_features = len(stat_hashes) + 5 + len(frequent_enchants) + 1 + len(extra_feature_keys) + 1

    X = np.empty((n_samples, n_features), dtype=np.float64)
    prices = np.empty(n_samples, dtype=np.float64)
    sample_weights = np.empty(n_samples, dtype=np.float64)
    bkeys: list[str] = []
    hier_lists: list[list[str]] = []
    decay_k = math.log(2.0) / 48.0

    for i, (feats, price, age_hours, bkey, hier_chain, estimated_sold, account_name) in enumerate(clean_rows):
        X[i] = _row_to_vector(
            feats,
            stat_hash_index,
            enchant_index,
            frequent_enchant_set,
            extra_feature_keys,
            n_features,
            age_hours,
        )
        prices[i] = price
        w = max(0.05, math.exp(-decay_k * age_hours))
        if estimated_sold:
            w *= _SOLD_WEIGHT_MULT
        if account_name:
            cnt = seller_bucket_counts.get((bkey, account_name), 1)
            if cnt > 1:
                w /= float(cnt)
        sample_weights[i] = w
        bkeys.append(bkey)
        hier_lists.append(hier_chain)
    y = np.log(prices)

    # 3b. Fit full hierarchical baselines FIRST so we can compute bucket-centered Spearman
    #     correlations before setting safe monotonic_cst (Bug #5).
    global_q20, global_q50, hier_q20, hier_q50 = _fit_hierarchical_baselines(hier_lists, y, m=_HIER_SHRINK_M)
    final_base_20, final_base_50 = _lookup_baselines(hier_lists, global_q20, global_q50, hier_q20, hier_q50)
    residuals_50 = y - final_base_50

    mod_weights: dict[str, float] = {}
    negative_mod_warnings: list[str] = []
    stat_monotone: list[int] = []

    for h in stat_hashes:
        col = X[:, stat_hash_index[h]]
        valid = np.isfinite(col) & np.isfinite(residuals_50)
        n_valid = int(np.sum(valid))
        corr: float | None = None
        if n_valid >= 5 and float(np.ptp(col[valid])) > 0.0 and float(np.ptp(residuals_50[valid])) > 0.0:
            raw_corr = float(spearmanr(col[valid], residuals_50[valid]).statistic)
            if math.isfinite(raw_corr):
                corr = raw_corr
        mod_weights[h] = max(0.1, abs(corr)) if corr is not None else 1.0

        override = polarities.get(h)
        label_low = mod_labels_map.get(h, "").lower()
        is_drawback = any(kw in label_low for kw in _DRAWBACK_KEYWORDS)

        if override == "lower":
            stat_monotone.append(-1)
        elif override == "higher":
            stat_monotone.append(1)
        elif is_drawback:
            stat_monotone.append(-1 if (corr is None or corr <= 0.05) else 0)
        elif n_valid >= 10 and corr is not None and corr < -0.25:
            stat_monotone.append(0)
            negative_mod_warnings.append(h)
        else:
            stat_monotone.append(1)

    monotonic_cst: list[int] = list(stat_monotone)
    # granted_skill_level, socket_count, corrupted, quality, ilvl
    monotonic_cst.extend([1, 1, 0, 1, 0])
    # enchant one-hots + enc:other
    monotonic_cst.extend([0] * (len(frequent_enchants) + 1))
    # rare gear extra features
    for ek in extra_feature_keys:
        monotonic_cst.append(1 if ek in _POSITIVE_EXTRA_KEYS else 0)
    # log1p(age_hours)
    monotonic_cst.append(1)

    # 4. Stratified 5-fold cross-validation over bucket keys with hierarchical baselines.
    n_splits = min(5, n_samples)
    bk_counts = Counter(bkeys)
    strata = [bk if bk_counts[bk] >= n_splits else "__rare__" for bk in bkeys]
    strata_counts = Counter(strata)
    if len(strata_counts) >= 2 and min(strata_counts.values()) >= n_splits:
        splitter = StratifiedKFold(n_splits=n_splits, shuffle=True, random_state=42)
        splits = list(splitter.split(X, strata))
    else:
        splitter = KFold(n_splits=n_splits, shuffle=True, random_state=42)
        splits = list(splitter.split(X))

    oof_base_20 = np.empty(n_samples, dtype=np.float64)
    oof_pred_20 = np.empty(n_samples, dtype=np.float64)
    for train_idx, val_idx in splits:
        tr_hiers = [hier_lists[j] for j in train_idx]
        va_hiers = [hier_lists[j] for j in val_idx]
        g20, g50, h20, h50 = _fit_hierarchical_baselines(tr_hiers, y[train_idx], m=_HIER_SHRINK_M)
        tr_base20, _ = _lookup_baselines(tr_hiers, g20, g50, h20, h50)
        va_base20, _ = _lookup_baselines(va_hiers, g20, g50, h20, h50)

        fold_model = _make_regressor(len(train_idx), quantile=0.20, monotonic_cst=monotonic_cst)
        fold_model.fit(
            X[train_idx],
            y[train_idx] - tr_base20,
            sample_weight=sample_weights[train_idx],
        )
        oof_base_20[val_idx] = va_base20
        oof_pred_20[val_idx] = va_base20 + fold_model.predict(X[val_idx])

    cv_pinball = _pinball_loss(y, oof_pred_20, quantile=0.20)
    baseline_pinball = _pinball_loss(y, oof_base_20, quantile=0.20)
    cv_skill_score = 1.0 - (cv_pinball / baseline_pinball) if baseline_pinball > 1e-9 else 0.0
    cal_shift_log = float(np.clip(np.quantile(y - oof_pred_20, 0.20), -0.25, 0.25))
    cv_coverage = float(np.mean(y <= (oof_pred_20 + cal_shift_log)))
    abs_oof_res = np.abs(y - oof_pred_20)
    oof_sigma = max(_MIN_SIGMA, 1.4826 * float(np.median(abs_oof_res)))
    hier_sigma = _fit_hierarchical_sigmas(hier_lists, abs_oof_res, oof_sigma, m=_HIER_SHRINK_M)
    pred_prices = np.exp(oof_pred_20 + cal_shift_log)
    cv_mdape = float(np.median(np.abs(pred_prices - prices) / prices))
    use_gbdt = cv_skill_score >= -0.05

    # 5. Final fit on full clean dataset.
    final_q20 = _make_regressor(n_samples, quantile=0.20, monotonic_cst=monotonic_cst)
    final_q20.fit(X, y - final_base_20, sample_weight=sample_weights)

    final_q50 = _make_regressor(n_samples, quantile=0.50, monotonic_cst=monotonic_cst)
    final_q50.fit(X, y - final_base_50, sample_weight=sample_weights)

    # Compatibility flat dicts for exact buckets.
    bucket_q20 = {bk: hier_q20[bk] for bk in bk_counts if bk in hier_q20}
    bucket_q50 = {bk: hier_q50[bk] for bk in bk_counts if bk in hier_q50}

    # Top 25 exact buckets with sample_count >= 3, sorted by sample_count DESC.
    buckets: list[dict[str, Any]] = []
    for bk, cnt in sorted(bk_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        if cnt < 3:
            continue
        p20_log = hier_q20.get(bk, global_q20)
        p50_log = max(p20_log, hier_q50.get(bk, global_q50))
        buckets.append(
            {
                "bucket_key": bk,
                "sample_count": int(cnt),
                "p20_exalt": float(math.exp(p20_log)),
                "p50_exalt": float(math.exp(p50_log)),
                "oof_sigma": float(hier_sigma.get(bk, oof_sigma)),
            }
        )
        if len(buckets) >= 25:
            break

    target_dir.mkdir(parents=True, exist_ok=True)
    artifact_path = target_dir / f"{search_id}.pkl"

    feature_schema: dict[str, Any] = {
        "stat_hashes": stat_hashes,
        "frequent_enchants": frequent_enchants,
        "extra_feature_keys": extra_feature_keys,
        "structural": [
            "granted_skill_level",
            "socket_count",
            "corrupted",
            "quality",
            "ilvl",
            "enc:other",
            *extra_feature_keys,
            "log1p_age_hours",
        ],
        "n_features": n_features,
        "diagnostics_extra": {
            "cv_coverage": cv_coverage,
            "cv_skill_score": cv_skill_score,
            "oof_sigma": oof_sigma,
            "cal_shift_log": cal_shift_log,
            "use_gbdt": use_gbdt,
            "buckets": buckets,
            "negative_mod_warnings": negative_mod_warnings,
        },
    }

    bundle: dict[str, Any] = {
        "search_id": search_id,
        "use_gbdt": use_gbdt,
        "model": final_q20,
        "model_q20": final_q20,
        "model_q50": final_q50,
        "global_q20": global_q20,
        "global_q50": global_q50,
        "bucket_q20": bucket_q20,
        "bucket_q50": bucket_q50,
        "hier_q20": hier_q20,
        "hier_q50": hier_q50,
        "hier_sigma": hier_sigma,
        "cal_shift_log": cal_shift_log,
        "oof_sigma": oof_sigma,
        "cv_coverage": cv_coverage,
        "cv_skill_score": cv_skill_score,
        "mod_weights": mod_weights,
        "negative_mod_warnings": negative_mod_warnings,
        "buckets": buckets,
        "stat_hashes": stat_hashes,
        "stat_hash_index": stat_hash_index,
        "frequent_enchants": frequent_enchants,
        "enchant_index": enchant_index,
        "frequent_enchant_set": frequent_enchant_set,
        "extra_feature_keys": extra_feature_keys,
        "n_stats": len(stat_hashes),
        "n_enchants": len(frequent_enchants),
        "n_features": n_features,
        "sample_count": n_samples,
        "cv_pinball_loss": cv_pinball,
        "cv_mdape": cv_mdape,
        "trained_at": trained_at,
    }

    with artifact_path.open("wb") as fh:
        pickle.dump(bundle, fh, protocol=pickle.HIGHEST_PROTOCOL)

    diagnostics = ModelDiagnostics(
        sample_count=n_samples,
        mode="dual",
        cv_pinball_loss=cv_pinball,
        cv_mdape=cv_mdape,
        cv_coverage=cv_coverage,
        cv_skill_score=cv_skill_score,
        oof_sigma=oof_sigma,
        cal_shift_log=cal_shift_log,
        feature_schema=feature_schema,
        artifact_path=str(artifact_path),
        trained_at=trained_at,
    )
    return diagnostics, bundle


def _candidate_to_vector(bundle: dict[str, Any], candidate: ExtractedItem) -> np.ndarray:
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

    mvals = candidate.mod_values
    if mvals:
        for h, v in mvals.items():
            idx = stat_hash_index.get(h)
            if idx is not None:
                x[0, idx] = float(v)

    base = n_stats
    x[0, base] = float(candidate.granted_skill_level)
    x[0, base + 1] = float(candidate.socket_count)
    x[0, base + 2] = 1.0 if candidate.corrupted else 0.0
    x[0, base + 3] = float(candidate.quality)
    x[0, base + 4] = float(candidate.ilvl)

    enc_base = base + 5
    has_other = False
    for enc in candidate.enchant_hashes:
        e_idx = enchant_index.get(enc)
        if e_idx is not None:
            x[0, enc_base + e_idx] = 1.0
        elif enc not in frequent_enchant_set:
            has_other = True

    other_idx = enc_base + n_enchants
    x[0, other_idx] = 1.0 if has_other else 0.0

    if extra_feature_keys:
        feats_dict = {
            "local_stats": candidate.local_stats,
            "affix_counts": candidate.affix_counts,
            "pseudo_stats": candidate.pseudo_stats,
            "socketed_rune_count": candidate.socketed_rune_count,
        }
        extra_base = other_idx + 1
        for j, ek in enumerate(extra_feature_keys):
            x[0, extra_base + j] = _extract_extra_value(feats_dict, ek)

    # age_hours = 0.0 -> math.log1p(0.0) == 0.0 (already zero).
    return x


def predict_model_details(bundle: dict[str, Any], candidate: ExtractedItem) -> tuple[float, float, float]:
    """Predict `(floor_q20, median_q50, bucket_sigma)` in Exalted Orbs."""
    x = _candidate_to_vector(bundle, candidate)
    global_sigma = float(bundle.get("oof_sigma") or _MIN_SIGMA)

    # Graceful fallback for legacy single-model pickle bundles.
    if "model_q20" not in bundle or ("hier_q20" not in bundle and "bucket_q20" not in bundle):
        pred_log = float(bundle["model"].predict(x)[0])
        val = float(np.exp(pred_log))
        return (val, val, global_sigma)

    primary_enc = candidate.enchant_hashes[0] if candidate.enchant_hashes else "none"
    chain = _bucket_hierarchy(
        candidate.granted_skill_level,
        candidate.socket_count,
        candidate.corrupted,
        primary_enc,
    )
    if "hier_q20" in bundle:
        base20 = _lookup_hierarchical(chain, bundle["hier_q20"], float(bundle["global_q20"]))
        base50 = _lookup_hierarchical(chain, bundle["hier_q50"], float(bundle["global_q50"]))
    else:
        bkey = chain[0]
        base20 = float(bundle["bucket_q20"].get(bkey, bundle["global_q20"]))
        base50 = float(bundle["bucket_q50"].get(bkey, bundle["global_q50"]))

    if "hier_sigma" in bundle:
        bucket_sigma = _lookup_hierarchical(chain, bundle["hier_sigma"], global_sigma)
    else:
        bucket_sigma = global_sigma

    if bundle.get("use_gbdt", True):
        pred20_log = base20 + float(bundle["model_q20"].predict(x)[0])
        pred50_log = base50 + float(bundle["model_q50"].predict(x)[0])
    else:
        pred20_log = base20
        pred50_log = base50

    pred20_log += float(bundle.get("cal_shift_log", 0.0))
    floor_q20 = float(np.exp(pred20_log))
    median_q50 = float(np.exp(pred50_log))
    return (floor_q20, max(floor_q20, median_q50), max(_MIN_SIGMA, bucket_sigma))


def predict_model_floors(bundle: dict[str, Any], candidate: ExtractedItem) -> tuple[float, float]:
    """Predict fresh clearing-floor (q=0.20) and median (q=0.50) prices in Exalted Orbs."""
    floor_q20, median_q50, _ = predict_model_details(bundle, candidate)
    return (floor_q20, median_q50)


def predict_model_floor(bundle: dict[str, Any], candidate: ExtractedItem) -> float:
    """Predict fresh clearing-floor price (age_hours=0.0) in Exalted Orbs."""
    return predict_model_details(bundle, candidate)[0]
