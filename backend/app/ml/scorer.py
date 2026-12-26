"""Hybrid Pareto + Quantile model floor scorer implementing ScorerProtocol."""

from __future__ import annotations

import math
import pickle
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from app.features.percentiles import compute_roll_percentiles, compute_weighted_roll_percentile
from app.ml.pareto import find_pareto_floor, make_bucket_key
from app.ml.quantile_model import DEFAULT_MODELS_DIR, predict_model_details, train_quantile_model
from app.schemas import ExtractedItem, ModelDiagnostics, ScoredHit, WatchlistConfig


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _clip01(val: float) -> float:
    if val < 0.0:
        return 0.0
    if val > 1.0:
        return 1.0
    return val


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

    def evict(self, search_id: str) -> None:
        """Evict cached model bundle for a deleted watchlist."""
        self._bundles.pop(search_id, None)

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
        mod_weights = bundle.get("mod_weights") if bundle is not None else None
        weighted_roll_top_pct = (
            compute_weighted_roll_percentile(
                extracted,
                mod_weights,
                polarity_overrides=config.polarity_overrides,
            )
            if mod_weights
            else None
        )
        fee_gold = extracted.fee_gold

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
                weighted_roll_top_pct=weighted_roll_top_pct,
                fee_gold=fee_gold,
                expected_profit_exalt=None,
                exalt_per_10k_gold=None,
                deal_score=None,
                bucket_sigma=None,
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

        pareto = find_pareto_floor(
            extracted,
            active_listings,
            polarity_overrides=config.polarity_overrides,
            instant_buyout_only=instant_buyout_only,
            mod_weights=mod_weights,
        )
        pareto_floor: float | None = pareto["pareto_floor_exalt"]
        if bundle is not None:
            model_floor, model_median, bucket_sigma = predict_model_details(bundle, extracted)
        else:
            model_floor, model_median, bucket_sigma = None, None, None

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

        sigma_for_snr = bucket_sigma if bucket_sigma is not None else (bundle.get("oof_sigma") if bundle is not None else None)
        if (
            effective_floor is not None
            and effective_floor > 0.0
            and listed_exalt > 0.0
            and isinstance(sigma_for_snr, (int, float))
            and sigma_for_snr > 0.0
        ):
            snr_sigma = math.log(effective_floor / listed_exalt) / float(sigma_for_snr)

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

        expected_profit_exalt = (model_median - listed_exalt) if model_median is not None else None
        exalt_per_10k_gold = (
            (abs_savings_exalt / (fee_gold / 10000.0))
            if abs_savings_exalt is not None and fee_gold is not None and fee_gold > 0
            else None
        )

        deal_score: float | None = None
        if effective_floor is not None and listed_exalt > 0.0:
            s_disc = _clip01((discount_pct or 0.0) / 0.50) * 40.0
            s_snr = _clip01((snr_sigma or 0.0) / 3.0) * 25.0
            s_liq = (1.0 - _clip01(spread_ratio if spread_ratio is not None else 0.2)) * 15.0
            roll_for_score = (
                weighted_roll_top_pct
                if weighted_roll_top_pct is not None
                else (roll_top_pct if roll_top_pct is not None else 50.0)
            )
            s_roll = _clip01(1.0 - (roll_for_score / 100.0)) * 20.0
            deal_score = round(min(100.0, max(0.0, s_disc + s_snr + s_liq + s_roll)), 1)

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
            weighted_roll_top_pct=weighted_roll_top_pct,
            fee_gold=fee_gold,
            expected_profit_exalt=expected_profit_exalt,
            exalt_per_10k_gold=exalt_per_10k_gold,
            deal_score=deal_score,
            bucket_sigma=bucket_sigma,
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
