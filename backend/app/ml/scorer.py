"""Hybrid Pareto + Quantile model floor scorer implementing ScorerProtocol."""

from __future__ import annotations

import math
import pickle
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from app.features.percentiles import compute_roll_percentiles
from app.ml.pareto import find_pareto_floor, make_bucket_key
from app.ml.quantile_model import DEFAULT_MODELS_DIR, predict_model_floors, train_quantile_model
from app.schemas import ExtractedItem, ModelDiagnostics, ScoredHit, WatchlistConfig


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class FloorScorer:
    """Scores PoE2 listings via conservative consensus of Pareto and quantile clearing floors."""

    def __init__(self, models_dir: Path | str | None = None) -> None:
        self.models_dir = Path(models_dir) if models_dir is not None else DEFAULT_MODELS_DIR
        self._bundles: dict[str, dict[str, Any] | None] = {}

    def _get_bundle(self, search_id: str) -> dict[str, Any] | None:
        if search_id in self._bundles:
            return self._bundles[search_id]
        artifact = self.models_dir / f"{search_id}.pkl"
        if artifact.is_file():
            try:
                with artifact.open("rb") as fh:
                    bundle = pickle.load(fh)
                if isinstance(bundle, dict) and ("model_q20" in bundle or "model" in bundle):
                    self._bundles[search_id] = bundle
                    return bundle
            except Exception:
                pass
        self._bundles[search_id] = None
        return None

    def train(
        self,
        search_id: str,
        listings: list[dict[str, Any]],
        config: WatchlistConfig,
        instant_buyout_only: bool = True,
    ) -> ModelDiagnostics:
        diagnostics, bundle = train_quantile_model(
            search_id=search_id,
            listings=listings,
            models_dir=self.models_dir,
            instant_buyout_only=instant_buyout_only,
            polarity_overrides=config.polarity_overrides,
        )
        self._bundles[search_id] = bundle
        return diagnostics

    def score(
        self,
        search_id: str,
        extracted: ExtractedItem,
        listed_exalt: float | None,
        listed_raw: str,
        fx_status: str,
        config: WatchlistConfig,
        active_listings: list[dict[str, Any]],
        instant_buyout_only: bool = True,
    ) -> ScoredHit:
        received_at = _now_utc_iso()
        bucket_key = make_bucket_key(
            extracted.granted_skill_level,
            extracted.socket_count,
            extracted.corrupted,
            extracted.enchant_hashes,
        )
        roll_top_pct, mod_summary = compute_roll_percentiles(
            extracted,
            active_listings,
            polarity_overrides=config.polarity_overrides,
        )
        bundle = self._get_bundle(search_id)
        mode: Literal["dual", "pareto_only"] = "dual" if bundle is not None else "pareto_only"

        if fx_status != "ok" or listed_exalt is None:
            return ScoredHit(
                listing_id=extracted.listing_id,
                search_id=search_id,
                item_name=extracted.item_name,
                base_type=extracted.base_type,
                listed_raw=listed_raw,
                listed_exalt=listed_exalt,
                pareto_floor_exalt=None,
                model_floor_exalt=None,
                model_median_exalt=None,
                spread_ratio=None,
                effective_floor_exalt=None,
                discount_pct=None,
                abs_savings_exalt=None,
                roll_top_pct=roll_top_pct,
                tier=0,
                mode=mode,
                bucket_key=bucket_key,
                bucket_fallback=False,
                pareto_soft=False,
                pareto_outlier_trimmed=False,
                snr_sigma=None,
                mod_summary=mod_summary,
                received_at=received_at,
                new_market_high_roll=False,
                comparable_ids=[],
                fx_status=fx_status,
                alert_dispatched=False,
            )

        mod_weights = bundle.get("mod_weights") if bundle is not None else None
        pareto = find_pareto_floor(
            extracted,
            active_listings,
            polarity_overrides=config.polarity_overrides,
            instant_buyout_only=instant_buyout_only,
            mod_weights=mod_weights,
        )
        pareto_floor: float | None = pareto["pareto_floor_exalt"]
        if bundle is not None:
            model_floor, model_median = predict_model_floors(bundle, extracted)
        else:
            model_floor, model_median = None, None

        spread_ratio: float | None = None
        if model_floor is not None and model_median is not None and model_floor > 0.0 and model_median > 0.0:
            spread_ratio = max(0.0, (model_median - model_floor) / model_median)

        if pareto_floor is not None and model_floor is not None:
            effective_floor: float | None = min(pareto_floor, model_floor)
        elif pareto_floor is not None:
            effective_floor = pareto_floor
        elif model_floor is not None:
            effective_floor = model_floor
        else:
            effective_floor = None

        discount_pct: float | None = None
        abs_savings_exalt: float | None = None
        snr_sigma: float | None = None
        tier = 0

        oof_sigma = bundle.get("oof_sigma") if bundle is not None else None
        if (
            effective_floor is not None
            and effective_floor > 0.0
            and listed_exalt > 0.0
            and isinstance(oof_sigma, (int, float))
            and oof_sigma > 0.0
        ):
            snr_sigma = math.log(effective_floor / listed_exalt) / float(oof_sigma)

        if effective_floor is not None and effective_floor > 0.0:
            abs_savings_exalt = effective_floor - listed_exalt
            discount_pct = abs_savings_exalt / effective_floor
            t = config.tiers

            is_t3 = (
                discount_pct >= t.t3_discount_pct and abs_savings_exalt >= t.t3_abs_savings_exalt
            ) or (
                roll_top_pct is not None
                and roll_top_pct <= t.t3_roll_top_pct
                and discount_pct >= t.t3_roll_discount_pct
                and abs_savings_exalt >= t.t3_roll_abs_savings_exalt
            )
            is_t2 = (
                discount_pct >= t.t2_discount_pct and abs_savings_exalt >= t.t2_abs_savings_exalt
            ) or (
                roll_top_pct is not None
                and roll_top_pct <= t.t2_roll_top_pct
                and discount_pct >= t.t2_roll_discount_pct
                and abs_savings_exalt >= t.t2_roll_abs_savings_exalt
            )
            is_t1 = discount_pct >= t.t1_discount_pct and abs_savings_exalt >= t.t1_abs_savings_exalt

            if is_t3:
                tier = 3
            elif is_t2:
                tier = 2
            elif is_t1:
                tier = 1

            # Hard minimum savings gate.
            if abs_savings_exalt < config.min_savings_exalt:
                tier = 0

            # SNR noise guard for model-only (no Pareto anchor) dual-mode alerts.
            if (
                mode == "dual"
                and config.min_snr_sigma > 0.0
                and snr_sigma is not None
                and snr_sigma < config.min_snr_sigma
                and pareto_floor is None
                and tier > 1
            ):
                tier = 1

        return ScoredHit(
            listing_id=extracted.listing_id,
            search_id=search_id,
            item_name=extracted.item_name,
            base_type=extracted.base_type,
            listed_raw=listed_raw,
            listed_exalt=listed_exalt,
            pareto_floor_exalt=pareto_floor,
            model_floor_exalt=model_floor,
            model_median_exalt=model_median,
            spread_ratio=spread_ratio,
            effective_floor_exalt=effective_floor,
            discount_pct=discount_pct,
            abs_savings_exalt=abs_savings_exalt,
            roll_top_pct=roll_top_pct,
            tier=tier,
            mode=mode,
            bucket_key=pareto["bucket_key"],
            bucket_fallback=pareto["bucket_fallback"],
            pareto_soft=bool(pareto.get("pareto_soft", False)),
            pareto_outlier_trimmed=bool(pareto.get("pareto_outlier_trimmed", False)),
            snr_sigma=snr_sigma,
            mod_summary=mod_summary,
            received_at=received_at,
            new_market_high_roll=pareto["new_market_high_roll"],
            comparable_ids=pareto["comparable_ids"],
            fx_status=fx_status,
            alert_dispatched=False,
        )
