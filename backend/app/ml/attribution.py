"""Fast (<2ms) per-listing floor price attribution via vectorized leave-one-out ablation (P2 #16)."""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from app.features.corruption import classify_corrupted_rolls
from app.ml.features_matrix import _candidate_to_vector
from app.ml.hierarchy import _MIN_SIGMA, _bucket_hierarchy, _lookup_hierarchical
from app.ml.model_ladder import predict_ladder_logs
from app.ml.pareto_parse import canonical_enchant_key
from app.ml.variants import extract_variant_tag
from app.schemas import ExtractedItem
from app.schemas_v2 import FloorAttribution, FloorAttributionEntry


def compute_floor_attribution(
    bundle: dict[str, Any] | None,
    candidate: ExtractedItem,
    model_floor_exalt: float | None,
    socketed_value_exalt: float | None = None,
    max_entries: int = 6,
) -> FloorAttribution | None:
    """Decompose `model_floor_exalt` into bucket baseline + reconciled per-mod Exalt deltas."""
    if not isinstance(bundle, dict) or model_floor_exalt is None or model_floor_exalt <= 0.0:
        return None
    if "model_q20" not in bundle or ("hier_q20" not in bundle and "bucket_q20" not in bundle):
        return None

    primary_enc = canonical_enchant_key(candidate.enchant_hashes)
    _, _, vaal_regime = classify_corrupted_rolls(
        candidate.corrupted,
        candidate.mod_values,
        candidate.mod_bounds,
        candidate.explicit_stat_hashes,
        bundle.get("polarity_overrides"),
    )
    v_tag = extract_variant_tag(candidate, bundle.get("variant_hashes") or [])
    chain = _bucket_hierarchy(
        candidate.granted_skill_level,
        candidate.socket_count,
        candidate.corrupted,
        primary_enc,
        vaal_regime=vaal_regime,
        variant_tag=v_tag,
    )
    global_sigma = float(bundle.get("oof_sigma") or _MIN_SIGMA)
    if "hier_q20" in bundle:
        base20 = _lookup_hierarchical(chain, bundle["hier_q20"], float(bundle["global_q20"]))
    else:
        base20 = float(bundle["bucket_q20"].get(chain[0], bundle["global_q20"]))
    bucket_sigma = (
        _lookup_hierarchical(chain, bundle["hier_sigma"], global_sigma)
        if "hier_sigma" in bundle
        else global_sigma
    )
    eff_sigma = max(_MIN_SIGMA, bucket_sigma)
    if "cqr_z" in bundle:
        shift = float(np.clip(float(bundle["cqr_z"]) * eff_sigma, -0.35, 0.35))
    else:
        shift = float(bundle.get("cal_shift_log", 0.0))

    bucket_base_exalt = round(float(math.exp(base20 + shift)), 2)
    predicted_exalt = round(float(model_floor_exalt), 2)

    if not bundle.get("use_gbdt", True):
        return FloorAttribution(
            bucket_base_exalt=bucket_base_exalt,
            predicted_floor_exalt=predicted_exalt,
            entries=[],
        )

    x_full = _candidate_to_vector(bundle, candidate, socketed_value_exalt=socketed_value_exalt)
    stat_hash_index: dict[str, int] = bundle.get("stat_hash_index") or {}
    active_features: list[tuple[int, str, str, float]] = []

    for h, idx in stat_hash_index.items():
        if idx < x_full.shape[1] and not math.isnan(float(x_full[0, idx])):
            val = float(x_full[0, idx])
            lbl = str(candidate.mod_labels.get(h) or h)
            active_features.append((idx, h, lbl, val))

    if not active_features:
        return FloorAttribution(
            bucket_base_exalt=bucket_base_exalt,
            predicted_floor_exalt=predicted_exalt,
            entries=[],
        )

    # Single vectorized predict call: row 0 = full candidate, rows 1..k = leave-one-out masked to NaN.
    batch = np.repeat(x_full, len(active_features) + 1, axis=0)
    for row_i, (col_idx, _h, _lbl, _val) in enumerate(active_features, start=1):
        batch[row_i, col_idx] = np.nan

    try:
        pred20_logs, _ = predict_ladder_logs(bundle, batch, base20, base20)
        preds = np.asarray(pred20_logs, dtype=np.float64) - base20
    except Exception:
        return FloorAttribution(
            bucket_base_exalt=bucket_base_exalt,
            predicted_floor_exalt=predicted_exalt,
            entries=[],
        )

    full_log_resid = float(preds[0])
    total_exalt_delta = predicted_exalt - bucket_base_exalt

    raw_contribs: list[tuple[str, str, float, float]] = []
    for row_i, (_col_idx, h, lbl, val) in enumerate(active_features, start=1):
        # Marginal contribution of having this mod value vs leaving it at missing/neutral baseline.
        log_diff = full_log_resid - float(preds[row_i])
        if not math.isfinite(log_diff) or abs(log_diff) < 1e-4:
            continue
        raw_ex = float(math.exp(base20 + shift + full_log_resid) - math.exp(base20 + shift + preds[row_i]))
        raw_contribs.append((h, lbl, val, raw_ex))

    if not raw_contribs:
        return FloorAttribution(
            bucket_base_exalt=bucket_base_exalt,
            predicted_floor_exalt=predicted_exalt,
            entries=[],
        )

    # Reconcile marginal Exalt deltas proportionally when they share direction with total_exalt_delta.
    raw_sum = sum(c[3] for c in raw_contribs)
    scale = 1.0
    if abs(raw_sum) > 1e-6 and abs(total_exalt_delta) > 1e-6 and (raw_sum * total_exalt_delta > 0.0):
        cand_scale = total_exalt_delta / raw_sum
        if 0.25 <= cand_scale <= 4.0:
            scale = cand_scale

    entries: list[FloorAttributionEntry] = []
    for h, lbl, val, raw_ex in raw_contribs:
        delta = round(raw_ex * scale, 2)
        if abs(delta) < 0.05:
            continue
        entries.append(
            FloorAttributionEntry(
                label=lbl,
                stat_hash=h,
                value=round(val, 2),
                delta_exalt=delta,
            )
        )

    entries.sort(key=lambda e: abs(e.delta_exalt), reverse=True)
    return FloorAttribution(
        bucket_base_exalt=bucket_base_exalt,
        predicted_floor_exalt=predicted_exalt,
        entries=entries[:max_entries],
    )
