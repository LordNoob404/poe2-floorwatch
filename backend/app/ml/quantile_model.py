"""Quantile regression clearing-floor model (bucket-centered monotonic dual-quantile q=0.20 & q=0.50)."""

from __future__ import annotations

import math
import pickle
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.model_selection import KFold, StratifiedKFold

from app.features.corruption import classify_corrupted_rolls
from app.features.preferences import row_matches_desired_target
from app.ml.features_matrix import (
    _candidate_to_vector, _extract_account_name, _extract_age_hours, _load_features,
    compute_feature_schema_and_weights,
)
from app.ml.hierarchy import (
    _MIN_SIGMA, _bucket_hierarchy, _build_mad_upper_cutoff, _fit_hierarchical_baselines,
    _fit_hierarchical_sigmas, _lookup_baselines, _lookup_hierarchical, canonical_enchant_key,
    estimate_pool_shrinkage, model_artifact_path, weighted_mad_sigma, weighted_median,
    weighted_pinball_loss, weighted_quantile,
)
from app.ml.variants import attach_variant_to_rows, discover_mutually_exclusive_variants, extract_variant_tag
from app.schemas import ExtractedItem, ModelDiagnostics

MIN_DUAL_SAMPLES = 20
MAX_AGE_HOURS = 336.0
DEFAULT_MODELS_DIR = Path(__file__).resolve().parents[2] / "data" / "models"

__all__ = [
    "DEFAULT_MODELS_DIR", "MAX_AGE_HOURS", "MIN_DUAL_SAMPLES", "_extract_age_hours",
    "model_artifact_path", "predict_model_details", "predict_model_floor",
    "predict_model_floors", "train_quantile_model",
]


def _make_regressor(n_samples: int, quantile: float = 0.20, monotonic_cst: list[int] | None = None) -> HistGradientBoostingRegressor:
    return HistGradientBoostingRegressor(
        loss="quantile", quantile=quantile, max_depth=4,
        min_samples_leaf=max(5, min(10, n_samples // 15)), learning_rate=0.06,
        max_iter=150, l2_regularization=0.1, monotonic_cst=monotonic_cst, random_state=42,
    )


def _pinball_loss(y_true: np.ndarray, y_pred: np.ndarray, quantile: float = 0.20) -> float:
    diff = y_true - y_pred
    return float(np.mean(np.where(diff >= 0.0, quantile * diff, (quantile - 1.0) * diff)))


def _sold_weight_mult(row: dict[str, Any]) -> float:
    """Compute proportional realized-sale sample-weight multiplier."""
    status = row.get("lifecycle_status")
    if status in ("repriced", "removed_slow"):
        return 1.0
    conf = row.get("sold_confidence")
    if isinstance(conf, (int, float)) and not isinstance(conf, bool) and math.isfinite(float(conf)):
        return min(2.5, 1.0 + 1.5 * max(0.0, float(conf)))
    return 2.5 if row.get("estimated_sold") else 1.0


def _filter_clean_rows_with_weights(
    listings: list[dict[str, Any]],
    instant_buyout_only: bool,
    polarities: dict[str, str],
    now: datetime | None,
    use_net_rune_price: bool = False,
) -> tuple[list[tuple[dict[str, Any], float, float, str, list[str], bool, str | None]], list[float]]:
    valid_rows: list[tuple[dict[str, Any], float, float, str, list[str], bool, str | None]] = []
    valid_mults: list[float] = []
    for row in listings:
        if row.get("lifecycle_status") == "repriced" and row.get("gone_at") is not None:
            continue
        feats = _load_features(row)
        raw_sock_val = row.get("socketed_value_exalt")
        if (
            isinstance(raw_sock_val, (int, float))
            and not isinstance(raw_sock_val, bool)
            and math.isfinite(float(raw_sock_val))
            and float(raw_sock_val) >= 0.0
            and feats.get("socketed_value_exalt") is None
        ):
            feats = {**feats, "socketed_value_exalt": float(raw_sock_val)}
        raw_price = row.get("price_exalt")
        if use_net_rune_price and isinstance(raw_price, (int, float)) and not isinstance(raw_price, bool) and math.isfinite(float(raw_price)) and float(raw_price) > 0.0:
            gross = float(raw_price)
            raw_net = row.get("net_price_exalt") if row.get("net_price_exalt") is not None else feats.get("net_price_exalt")
            eff_sv = feats.get("socketed_value_exalt")
            if isinstance(raw_net, (int, float)) and not isinstance(raw_net, bool) and math.isfinite(float(raw_net)):
                raw_price = max(float(raw_net), 0.25 * gross)
            elif isinstance(eff_sv, (int, float)) and not isinstance(eff_sv, bool) and math.isfinite(float(eff_sv)) and float(eff_sv) >= 0.0:
                raw_price = max(gross - 0.8 * float(eff_sv), 0.25 * gross)
        if row.get("fx_status") != "ok" or raw_price is None or isinstance(raw_price, bool):
            continue
        try:
            price_exalt = float(raw_price)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(price_exalt) or price_exalt <= 0.0:
            continue
        if feats.get("identified") is False:
            continue
        has_fee = row.get("has_buyout_fee")
        if instant_buyout_only and not bool(feats.get("has_buyout_fee", False) if has_fee is None else has_fee):
            continue
        age_hours = _extract_age_hours(row, feats, now=now)
        if age_hours > MAX_AGE_HOURS:
            continue
        skill, sock, corr = int(feats.get("granted_skill_level") or 0), int(feats.get("socket_count") or 0), bool(feats.get("corrupted", False))
        enc_list = feats.get("enchant_hashes") if isinstance(feats.get("enchant_hashes"), list) else []
        primary_enc = canonical_enchant_key(enc_list)
        _, _, vaal_regime = classify_corrupted_rolls(
            corr, feats.get("mod_values") if isinstance(feats.get("mod_values"), dict) else None,
            feats.get("mod_bounds") if isinstance(feats.get("mod_bounds"), dict) else None,
            feats.get("explicit_stat_hashes") if isinstance(feats.get("explicit_stat_hashes"), list) else None, polarities,
        )
        hier_chain = _bucket_hierarchy(skill, sock, corr, primary_enc, vaal_regime=vaal_regime)
        valid_rows.append((feats, price_exalt, age_hours, hier_chain[0], hier_chain, False, _extract_account_name(row, feats)))
        valid_mults.append(_sold_weight_mult(row))

    if not valid_rows:
        return [], []
    global_cutoff = _build_mad_upper_cutoff([math.log(r[1]) for r in valid_rows])
    bucket_lps: dict[str, list[float]] = {}
    exact_lps: dict[str, list[float]] = {}
    for _, price, _, bkey, hier_chain, _, _ in valid_rows:
        lp = math.log(price)
        bucket_lps.setdefault(bkey, []).append(lp)
        exact_lps.setdefault(hier_chain[1] if len(hier_chain) >= 6 else hier_chain[0], []).append(lp)
    b_cut = {bk: _build_mad_upper_cutoff(lps) for bk, lps in bucket_lps.items() if len(lps) >= 10}
    e_cut = {ek: _build_mad_upper_cutoff(lps) for ek, lps in exact_lps.items() if len(lps) >= 10}
    kept_rows: list[tuple[dict[str, Any], float, float, str, list[str], bool, str | None]] = []
    kept_mults: list[float] = []
    for r, mult in zip(valid_rows, valid_mults):
        if math.log(r[1]) <= b_cut.get(r[3], e_cut.get(r[4][1] if len(r[4]) >= 6 else r[4][0], global_cutoff)):
            kept_rows.append(r)
            kept_mults.append(mult)
    return kept_rows, kept_mults


def _filter_clean_rows(
    listings: list[dict[str, Any]], instant_buyout_only: bool, polarities: dict[str, str], now: datetime | None
) -> list[tuple[dict[str, Any], float, float, str, list[str], bool, str | None]]:
    return _filter_clean_rows_with_weights(listings, instant_buyout_only, polarities, now)[0]


def _desired_focus_mults(
    clean_rows: list[tuple[dict[str, Any], float, float, str, list[str], bool, str | None]],
    desired_prefs: list[Any] | None,
    focus_training_on_desired: bool,
) -> np.ndarray:
    mults = np.ones(len(clean_rows), dtype=np.float64)
    if not focus_training_on_desired or not desired_prefs:
        return mults
    targets = [
        str(getattr(p, "target", None) or (p.get("target") if isinstance(p, dict) else "") or "").strip()
        for p in desired_prefs
    ]
    targets = [t for t in targets if t]
    if not targets:
        return mults
    for i, row in enumerate(clean_rows):
        feats = row[0]
        if any(row_matches_desired_target(feats, t) for t in targets):
            mults[i] = 1.5
    return mults


def _build_top_drivers(
    clean_rows: list[tuple[dict[str, Any], float, float, str, list[str], bool, str | None]],
    mod_weights: dict[str, float],
) -> list[dict[str, Any]]:
    labels: dict[str, str] = {}
    for row in clean_rows:
        mlabels = row[0].get("mod_labels")
        if isinstance(mlabels, dict):
            for h, lbl in mlabels.items():
                sh = str(h)
                if sh not in labels and isinstance(lbl, str) and lbl.strip():
                    labels[sh] = lbl.strip()
    ranked = sorted(mod_weights.items(), key=lambda kv: (-float(kv[1]), str(kv[0])))[:5]
    return [{"target": str(h), "label": labels.get(str(h), str(h)), "weight": round(float(w), 4)} for h, w in ranked]


def train_quantile_model(
    search_id: str,
    listings: list[dict[str, Any]],
    models_dir: Path | str | None = None,
    instant_buyout_only: bool = True,
    polarity_overrides: dict[str, str] | None = None,
    now: datetime | None = None,
    desired_prefs: list[Any] | None = None,
    focus_training_on_desired: bool = False,
    use_net_rune_price: bool = False,
    write_artifact: bool = True,
) -> tuple[ModelDiagnostics, dict[str, Any] | None]:
    """Train bucket-centered monotonic dual-quantile (q=0.20 & q=0.50) models and persist pickle bundle."""
    trained_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    target_dir = Path(models_dir) if models_dir is not None else DEFAULT_MODELS_DIR
    polarities = polarity_overrides or {}

    clean_rows, sold_mults = _filter_clean_rows_with_weights(
        listings, instant_buyout_only, polarities, now, use_net_rune_price=use_net_rune_price
    )
    n_samples = len(clean_rows)
    if n_samples < MIN_DUAL_SAMPLES:
        return ModelDiagnostics(sample_count=n_samples, mode="pareto_only", feature_schema={}, artifact_path=None, trained_at=trained_at), None

    variant_hashes, variant_labels = discover_mutually_exclusive_variants(clean_rows)
    if variant_hashes:
        clean_rows = attach_variant_to_rows(clean_rows, variant_hashes)

    prep = compute_feature_schema_and_weights(clean_rows, polarities)
    X, prices, y = prep["X"], prep["prices"], prep["y"]
    focus_mults = _desired_focus_mults(clean_rows, desired_prefs, focus_training_on_desired)
    sample_weights = prep["sample_weights"] * np.asarray(sold_mults, dtype=np.float64) * focus_mults
    bkeys, hier_lists, monotonic_cst = prep["bkeys"], prep["hier_lists"], prep["monotonic_cst"]
    # Recompute hierarchical baselines using full sample_weights (recency * dedup * sold * focus).
    global_q20, global_q50, hier_q20, hier_q50 = _fit_hierarchical_baselines(
        hier_lists, y, sample_weights=sample_weights
    )
    final_base_20, final_base_50 = _lookup_baselines(hier_lists, global_q20, global_q50, hier_q20, hier_q50)

    n_splits = min(5, n_samples)
    bk_counts = Counter(bkeys)
    strata = [bk if bk_counts[bk] >= n_splits else "__rare__" for bk in bkeys]
    sc = Counter(strata)
    if len(sc) >= 2 and min(sc.values()) >= n_splits:
        splits = list(StratifiedKFold(n_splits=n_splits, shuffle=True, random_state=42).split(X, strata))
    else:
        splits = list(KFold(n_splits=n_splits, shuffle=True, random_state=42).split(X))

    oof_base_20 = np.empty(n_samples, dtype=np.float64)
    oof_base_50 = np.empty(n_samples, dtype=np.float64)
    oof_pred_20_obs = np.empty(n_samples, dtype=np.float64)
    oof_pred_20_fresh = np.empty(n_samples, dtype=np.float64)
    oof_pred_50 = np.empty(n_samples, dtype=np.float64)
    for tr_idx, va_idx in splits:
        tr_h, va_h = [hier_lists[j] for j in tr_idx], [hier_lists[j] for j in va_idx]
        tr_sw = sample_weights[tr_idx]
        g20, g50, h20, h50 = _fit_hierarchical_baselines(tr_h, y[tr_idx], sample_weights=tr_sw)
        tr_b20, tr_b50 = _lookup_baselines(tr_h, g20, g50, h20, h50)
        va_b20, va_b50 = _lookup_baselines(va_h, g20, g50, h20, h50)
        fold_q20 = _make_regressor(len(tr_idx), quantile=0.20, monotonic_cst=monotonic_cst)
        fold_q20.fit(X[tr_idx], y[tr_idx] - tr_b20, sample_weight=tr_sw)
        fold_q50 = _make_regressor(len(tr_idx), quantile=0.50, monotonic_cst=monotonic_cst)
        fold_q50.fit(X[tr_idx], y[tr_idx] - tr_b50, sample_weight=tr_sw)
        X_va_fresh = X[va_idx].copy()
        X_va_fresh[:, -1] = 0.0
        oof_base_20[va_idx] = va_b20
        oof_base_50[va_idx] = va_b50
        oof_pred_20_obs[va_idx] = va_b20 + fold_q20.predict(X[va_idx])
        oof_pred_20_fresh[va_idx] = va_b20 + fold_q20.predict(X_va_fresh)
        oof_pred_50[va_idx] = va_b50 + fold_q50.predict(X[va_idx])

    cv_pinball = weighted_pinball_loss(y, oof_pred_20_obs, sample_weights, quantile=0.20)
    base_pinball = weighted_pinball_loss(y, oof_base_20, sample_weights, quantile=0.20)
    cv_skill_score = 1.0 - (cv_pinball / base_pinball) if base_pinball > 1e-9 else 0.0
    use_gbdt = cv_skill_score >= -0.05
    # Estimate dispersion from P50 residuals (not P20) to avoid inflating/collapsing sigma.
    active_oof_50 = oof_pred_50 if use_gbdt else oof_base_50
    abs_oof_50 = np.abs(y - active_oof_50)
    oof_sigma = weighted_mad_sigma(abs_oof_50, sample_weights)
    _, _, pool_m_sigma = estimate_pool_shrinkage(hier_lists, y)
    hier_sigma = _fit_hierarchical_sigmas(
        hier_lists, abs_oof_50, oof_sigma, m=pool_m_sigma, sample_weights=sample_weights
    )
    row_sigmas = np.asarray(
        [_lookup_hierarchical(ch, hier_sigma, oof_sigma) for ch in hier_lists],
        dtype=np.float64,
    )
    # Normalized Conformalized Quantile Regression (CQR) calibrated at fresh inference age (0h).
    active_oof_20_fresh = oof_pred_20_fresh if use_gbdt else oof_base_20
    cqr_z = float(np.clip(weighted_quantile((y - active_oof_20_fresh) / row_sigmas, sample_weights, 0.20), -0.75, 0.75))
    cal_shifts = np.clip(cqr_z * row_sigmas, -0.35, 0.35)
    cal_shift_log = float(np.clip(weighted_quantile(y - active_oof_20_fresh, sample_weights, 0.20), -0.25, 0.25))
    below_mask = (y <= (active_oof_20_fresh + cal_shifts)).astype(np.float64)
    w_sum = float(np.sum(sample_weights))
    cv_coverage = float(np.sum(sample_weights * below_mask) / w_sum) if w_sum > 0.0 else float(np.mean(below_mask))
    pred_prices = np.exp(active_oof_20_fresh + cal_shifts)
    cv_mdape = weighted_median(np.abs(pred_prices - prices) / prices, sample_weights)

    final_q20 = _make_regressor(n_samples, quantile=0.20, monotonic_cst=monotonic_cst)
    final_q20.fit(X, y - final_base_20, sample_weight=sample_weights)
    final_q50 = _make_regressor(n_samples, quantile=0.50, monotonic_cst=monotonic_cst)
    final_q50.fit(X, y - final_base_50, sample_weight=sample_weights)

    buckets: list[dict[str, Any]] = []
    for bk, cnt in sorted(bk_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        if cnt < 3:
            continue
        p20_log = hier_q20.get(bk, global_q20)
        p50_log = max(p20_log, hier_q50.get(bk, global_q50))
        buckets.append({"bucket_key": bk, "sample_count": int(cnt), "p20_exalt": float(math.exp(p20_log)), "p50_exalt": float(math.exp(p50_log)), "oof_sigma": float(hier_sigma.get(bk, oof_sigma))})
        if len(buckets) >= 25:
            break

    target_dir.mkdir(parents=True, exist_ok=True)
    artifact_path = model_artifact_path(target_dir, search_id)
    stat_hashes, frequent_enchants = prep["stat_hashes"], prep["frequent_enchants"]
    extra_keys, neg_warnings = prep["extra_feature_keys"], prep["negative_mod_warnings"]
    drawback_hashes = prep.get("drawback_mod_hashes", list(neg_warnings))
    top_drivers = _build_top_drivers(clean_rows, prep["mod_weights"])

    feature_schema: dict[str, Any] = {
        "stat_hashes": stat_hashes, "frequent_enchants": frequent_enchants, "extra_feature_keys": extra_keys,
        "structural": ["granted_skill_level", "socket_count", "corrupted", "quality", "ilvl", "enc:other", *extra_keys, "log1p_age_hours"],
        "n_features": prep["n_features"],
        "diagnostics_extra": {
            "cv_coverage": cv_coverage, "cv_skill_score": cv_skill_score, "oof_sigma": oof_sigma,
            "cal_shift_log": cal_shift_log, "cqr_z": cqr_z, "use_gbdt": use_gbdt, "buckets": buckets,
            "negative_mod_warnings": neg_warnings, "top_drivers": top_drivers,
            "variant_hashes": variant_hashes, "variant_labels": variant_labels, "pool_m_sigma": pool_m_sigma,
        },
    }
    bundle: dict[str, Any] = {
        "search_id": search_id, "use_gbdt": use_gbdt, "model": final_q20, "model_q20": final_q20, "model_q50": final_q50,
        "variant_hashes": variant_hashes, "variant_labels": variant_labels, "pool_m_sigma": pool_m_sigma,
        "global_q20": global_q20, "global_q50": global_q50,
        "bucket_q20": {bk: hier_q20[bk] for bk in bk_counts if bk in hier_q20},
        "bucket_q50": {bk: hier_q50[bk] for bk in bk_counts if bk in hier_q50},
        "hier_q20": hier_q20, "hier_q50": hier_q50, "hier_sigma": hier_sigma,
        "cal_shift_log": cal_shift_log, "cqr_z": cqr_z, "oof_sigma": oof_sigma, "cv_coverage": cv_coverage, "cv_skill_score": cv_skill_score,
        "mod_weights": prep["mod_weights"], "top_drivers": top_drivers, "negative_mod_warnings": neg_warnings,
        "drawback_mod_hashes": drawback_hashes, "use_net_rune_price": bool(use_net_rune_price),
        "buckets": buckets,
        "stat_hashes": stat_hashes, "stat_hash_index": prep["stat_hash_index"],
        "frequent_enchants": frequent_enchants, "enchant_index": prep["enchant_index"],
        "frequent_enchant_set": prep["frequent_enchant_set"], "extra_feature_keys": extra_keys,
        "polarity_overrides": dict(polarities), "n_stats": len(stat_hashes), "n_enchants": len(frequent_enchants),
        "n_features": prep["n_features"], "sample_count": n_samples,
        "cv_pinball_loss": cv_pinball, "cv_mdape": cv_mdape, "trained_at": trained_at,
    }
    if write_artifact:
        with artifact_path.open("wb") as fh:
            pickle.dump(bundle, fh, protocol=pickle.HIGHEST_PROTOCOL)

    return ModelDiagnostics(
        sample_count=n_samples, mode="dual", cv_pinball_loss=cv_pinball, cv_mdape=cv_mdape,
        cv_coverage=cv_coverage, cv_skill_score=cv_skill_score, oof_sigma=oof_sigma,
        cal_shift_log=cal_shift_log, feature_schema=feature_schema, artifact_path=str(artifact_path), trained_at=trained_at,
    ), bundle


def predict_model_details(
    bundle: dict[str, Any],
    candidate: ExtractedItem,
    socketed_value_exalt: float | None = None,
) -> tuple[float, float, float]:
    """Predict `(floor_q20, median_q50, bucket_sigma)` in Exalted Orbs."""
    x = _candidate_to_vector(bundle, candidate, socketed_value_exalt=socketed_value_exalt)
    global_sigma = float(bundle.get("oof_sigma") or _MIN_SIGMA)
    if "model_q20" not in bundle or ("hier_q20" not in bundle and "bucket_q20" not in bundle):
        val = float(np.exp(float(bundle["model"].predict(x)[0])))
        return (val, val, global_sigma)

    primary_enc = canonical_enchant_key(candidate.enchant_hashes)
    _, _, vaal_regime = classify_corrupted_rolls(
        candidate.corrupted, candidate.mod_values, candidate.mod_bounds,
        candidate.explicit_stat_hashes, bundle.get("polarity_overrides"),
    )
    v_tag = extract_variant_tag(candidate, bundle.get("variant_hashes") or [])
    chain = _bucket_hierarchy(candidate.granted_skill_level, candidate.socket_count, candidate.corrupted, primary_enc, vaal_regime=vaal_regime, variant_tag=v_tag)
    if "hier_q20" in bundle:
        base20 = _lookup_hierarchical(chain, bundle["hier_q20"], float(bundle["global_q20"]))
        base50 = _lookup_hierarchical(chain, bundle["hier_q50"], float(bundle["global_q50"]))
    else:
        base20 = float(bundle["bucket_q20"].get(chain[0], bundle["global_q20"]))
        base50 = float(bundle["bucket_q50"].get(chain[0], bundle["global_q50"]))
    bucket_sigma = _lookup_hierarchical(chain, bundle["hier_sigma"], global_sigma) if "hier_sigma" in bundle else global_sigma
    if bundle.get("use_gbdt", True):
        pred20_log = base20 + float(bundle["model_q20"].predict(x)[0])
        pred50_log = base50 + float(bundle["model_q50"].predict(x)[0])
    else:
        pred20_log, pred50_log = base20, base50
    eff_sigma = max(_MIN_SIGMA, bucket_sigma)
    if "cqr_z" in bundle:
        shift = float(np.clip(float(bundle["cqr_z"]) * eff_sigma, -0.35, 0.35))
    else:
        shift = float(bundle.get("cal_shift_log", 0.0))
    floor_q20 = float(np.exp(pred20_log + shift))
    median_q50 = float(np.exp(pred50_log))
    return (floor_q20, max(floor_q20, median_q50), eff_sigma)


def predict_model_floors(bundle: dict[str, Any], candidate: ExtractedItem) -> tuple[float, float]:
    """Predict fresh clearing-floor (q=0.20) and median (q=0.50) prices in Exalted Orbs."""
    floor_q20, median_q50, _ = predict_model_details(bundle, candidate)
    return (floor_q20, median_q50)


def predict_model_floor(bundle: dict[str, Any], candidate: ExtractedItem) -> float:
    """Predict fresh clearing-floor price (age_hours=0.0) in Exalted Orbs."""
    return predict_model_details(bundle, candidate)[0]
