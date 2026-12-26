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


def _fit_bucket_baselines(
    bkeys: list[str],
    y: np.ndarray,
    min_count: int = 8,
) -> tuple[float, float, dict[str, float], dict[str, float]]:
    global_q20 = float(np.quantile(y, 0.20))
    global_q50 = float(np.quantile(y, 0.50))
    grouped: dict[str, list[float]] = {}
    for bk, val in zip(bkeys, y):
        grouped.setdefault(bk, []).append(float(val))
    bucket_q20: dict[str, float] = {}
    bucket_q50: dict[str, float] = {}
    for bk, vals in grouped.items():
        if len(vals) >= min_count:
            arr = np.asarray(vals, dtype=np.float64)
            bucket_q20[bk] = float(np.quantile(arr, 0.20))
            bucket_q50[bk] = float(np.quantile(arr, 0.50))
    return global_q20, global_q50, bucket_q20, bucket_q50


def _lookup_baselines(
    bkeys: list[str],
    global_q20: float,
    global_q50: float,
    bucket_q20: dict[str, float],
    bucket_q50: dict[str, float],
) -> tuple[np.ndarray, np.ndarray]:
    b20 = np.asarray([bucket_q20.get(bk, global_q20) for bk in bkeys], dtype=np.float64)
    b50 = np.asarray([bucket_q50.get(bk, global_q50) for bk in bkeys], dtype=np.float64)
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
    vec[other_idx + 1] = math.log1p(round(max(0.0, age_hours), 2))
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
    valid_rows: list[tuple[dict[str, Any], float, float, str]] = []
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

        enc_list = feats.get("enchant_hashes") if isinstance(feats.get("enchant_hashes"), list) else []
        bkey = make_bucket_key(
            int(feats.get("granted_skill_level") or 0),
            int(feats.get("socket_count") or 0),
            bool(feats.get("corrupted", False)),
            [str(e) for e in enc_list],
        )
        valid_rows.append((feats, price_exalt, age_hours, bkey))

    # 2. Robust log-space MAD upper-tail fence (per bucket if size >= 10, else global).
    clean_rows: list[tuple[dict[str, Any], float, float, str]] = []
    if valid_rows:
        global_cutoff = _build_mad_upper_cutoff([math.log(r[1]) for r in valid_rows])
        bucket_log_prices: dict[str, list[float]] = {}
        for _, price, _, bkey in valid_rows:
            bucket_log_prices.setdefault(bkey, []).append(math.log(price))
        bucket_cutoffs: dict[str, float] = {
            bk: _build_mad_upper_cutoff(lps) for bk, lps in bucket_log_prices.items() if len(lps) >= 10
        }
        for feats, price, age_hours, bkey in valid_rows:
            cutoff = bucket_cutoffs.get(bkey, global_cutoff)
            if math.log(price) <= cutoff:
                clean_rows.append((feats, price, age_hours, bkey))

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

    # 3. Feature schema & monotonic constraints.
    stat_hash_set: set[str] = set()
    enc_counter: Counter[str] = Counter()
    for feats, _, _, _ in clean_rows:
        mvals = feats.get("mod_values")
        if isinstance(mvals, dict):
            for h, v in mvals.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    stat_hash_set.add(str(h))
        raw_encs = feats.get("enchant_hashes")
        if isinstance(raw_encs, list):
            for e in set(str(x) for x in raw_encs if x):
                enc_counter[e] += 1

    stat_hashes = sorted(stat_hash_set)
    min_enc_count = max(3, int(0.02 * n_samples))
    frequent_enchants = sorted(h for h, cnt in enc_counter.items() if cnt >= min_enc_count)

    stat_hash_index = {h: i for i, h in enumerate(stat_hashes)}
    enchant_index = {h: i for i, h in enumerate(frequent_enchants)}
    frequent_enchant_set = set(frequent_enchants)

    # stats + skill + sock + corr + quality + ilvl + freq enchants + enc:other + log1p(age)
    n_features = len(stat_hashes) + 5 + len(frequent_enchants) + 2

    monotonic_cst: list[int] = [
        -1 if polarities.get(h) == "lower" else 1 for h in stat_hashes
    ]
    # granted_skill_level, socket_count, corrupted, quality, ilvl
    monotonic_cst.extend([1, 1, 0, 1, 0])
    # enchant one-hots + enc:other
    monotonic_cst.extend([0] * (len(frequent_enchants) + 1))
    # log1p(age_hours)
    monotonic_cst.append(1)

    X = np.empty((n_samples, n_features), dtype=np.float64)
    prices = np.empty(n_samples, dtype=np.float64)
    sample_weights = np.empty(n_samples, dtype=np.float64)
    bkeys: list[str] = []
    decay_k = math.log(2.0) / 48.0

    for i, (feats, price, age_hours, bkey) in enumerate(clean_rows):
        X[i] = _row_to_vector(
            feats,
            stat_hash_index,
            enchant_index,
            frequent_enchant_set,
            n_features,
            age_hours,
        )
        prices[i] = price
        sample_weights[i] = max(0.05, math.exp(-decay_k * age_hours))
        bkeys.append(bkey)
    y = np.log(prices)

    # 4. Stratified 5-fold cross-validation over bucket keys.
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
        tr_bkeys = [bkeys[j] for j in train_idx]
        va_bkeys = [bkeys[j] for j in val_idx]
        g20, g50, bm20, bm50 = _fit_bucket_baselines(tr_bkeys, y[train_idx], min_count=8)
        tr_base20, _ = _lookup_baselines(tr_bkeys, g20, g50, bm20, bm50)
        va_base20, _ = _lookup_baselines(va_bkeys, g20, g50, bm20, bm50)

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
    oof_sigma = max(0.03, 1.4826 * float(np.median(np.abs(y - oof_pred_20))))
    pred_prices = np.exp(oof_pred_20 + cal_shift_log)
    cv_mdape = float(np.median(np.abs(pred_prices - prices) / prices))
    use_gbdt = cv_skill_score >= -0.05

    # 5. Final fit on full clean dataset.
    global_q20, global_q50, bucket_q20, bucket_q50 = _fit_bucket_baselines(bkeys, y, min_count=8)
    final_base_20, final_base_50 = _lookup_baselines(bkeys, global_q20, global_q50, bucket_q20, bucket_q50)

    final_q20 = _make_regressor(n_samples, quantile=0.20, monotonic_cst=monotonic_cst)
    final_q20.fit(X, y - final_base_20, sample_weight=sample_weights)

    final_q50 = _make_regressor(n_samples, quantile=0.50, monotonic_cst=monotonic_cst)
    final_q50.fit(X, y - final_base_50, sample_weight=sample_weights)

    # 6. Spearman mod weights against bucket-centered residuals (y - final_base_50).
    residuals_50 = y - final_base_50
    mod_weights: dict[str, float] = {}
    for h in stat_hashes:
        col = X[:, stat_hash_index[h]]
        valid = np.isfinite(col) & np.isfinite(residuals_50)
        if int(np.sum(valid)) >= 5 and float(np.ptp(col[valid])) > 0.0 and float(np.ptp(residuals_50[valid])) > 0.0:
            corr = float(spearmanr(col[valid], residuals_50[valid]).statistic)
            mod_weights[h] = max(0.1, abs(corr)) if math.isfinite(corr) else 1.0
        else:
            mod_weights[h] = 1.0

    target_dir.mkdir(parents=True, exist_ok=True)
    artifact_path = target_dir / f"{search_id}.pkl"

    feature_schema: dict[str, Any] = {
        "stat_hashes": stat_hashes,
        "frequent_enchants": frequent_enchants,
        "structural": ["granted_skill_level", "socket_count", "corrupted", "quality", "ilvl", "enc:other", "log1p_age_hours"],
        "n_features": n_features,
        "diagnostics_extra": {
            "cv_coverage": cv_coverage,
            "cv_skill_score": cv_skill_score,
            "oof_sigma": oof_sigma,
            "cal_shift_log": cal_shift_log,
            "use_gbdt": use_gbdt,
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
        "cal_shift_log": cal_shift_log,
        "oof_sigma": oof_sigma,
        "cv_coverage": cv_coverage,
        "cv_skill_score": cv_skill_score,
        "mod_weights": mod_weights,
        "stat_hashes": stat_hashes,
        "stat_hash_index": stat_hash_index,
        "frequent_enchants": frequent_enchants,
        "enchant_index": enchant_index,
        "frequent_enchant_set": frequent_enchant_set,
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

    x[0, enc_base + n_enchants] = 1.0 if has_other else 0.0
    # age_hours = 0.0 -> math.log1p(0.0) == 0.0 (already zero).
    return x


def predict_model_floors(bundle: dict[str, Any], candidate: ExtractedItem) -> tuple[float, float]:
    """Predict fresh clearing-floor (q=0.20) and median (q=0.50) prices in Exalted Orbs."""
    x = _candidate_to_vector(bundle, candidate)

    # Graceful fallback for legacy single-model pickle bundles.
    if "model_q20" not in bundle or "bucket_q20" not in bundle:
        pred_log = float(bundle["model"].predict(x)[0])
        val = float(np.exp(pred_log))
        return (val, val)

    bkey = make_bucket_key(
        candidate.granted_skill_level,
        candidate.socket_count,
        candidate.corrupted,
        candidate.enchant_hashes,
    )
    base20 = float(bundle["bucket_q20"].get(bkey, bundle["global_q20"]))
    base50 = float(bundle["bucket_q50"].get(bkey, bundle["global_q50"]))
    if bundle.get("use_gbdt", True):
        pred20_log = base20 + float(bundle["model_q20"].predict(x)[0])
        pred50_log = base50 + float(bundle["model_q50"].predict(x)[0])
    else:
        pred20_log = base20
        pred50_log = base50

    pred20_log += float(bundle.get("cal_shift_log", 0.0))
    floor_q20 = float(np.exp(pred20_log))
    median_q50 = float(np.exp(pred50_log))
    return (floor_q20, max(floor_q20, median_q50))


def predict_model_floor(bundle: dict[str, Any], candidate: ExtractedItem) -> float:
    """Predict fresh clearing-floor price (age_hours=0.0) in Exalted Orbs."""
    return predict_model_floors(bundle, candidate)[0]
