"""Hybrid Pareto + Quantile model floor scorer implementing ScorerProtocol."""

from __future__ import annotations

import logging
import math
import pickle
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from app.features.percentiles import compute_roll_percentiles, compute_weighted_roll_percentile
from app.features.preferences import compute_player_fit
from app.ml.attribution import compute_floor_attribution
from app.ml.champion import PromotionDecision, commit_training_candidate
from app.ml.cold_start import apply_cold_start_prior, resolve_market_prior_exalt
from app.ml.confidence import compute_deal_score, compute_hit_confidence, evaluate_tier_gate
from app.ml.pareto import find_pareto_floor, make_bucket_key
from app.ml.quantile_model import (
    DEFAULT_MODELS_DIR,
    model_artifact_path,
    predict_model_details,
    train_quantile_model,
)
from app.schemas import ExtractedItem, ModelDiagnostics, ScoredHit, WatchlistConfig

logger = logging.getLogger(__name__)


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _compute_listing_age_hours(indexed_at: str | None, fallback_age: float | None) -> float | None:
    if isinstance(indexed_at, str) and indexed_at.strip():
        text = indexed_at.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            now_dt = datetime.now(timezone.utc)
            return round(max(0.0, (now_dt - dt.astimezone(timezone.utc)).total_seconds() / 3600.0), 2)
        except ValueError:
            pass
    if isinstance(fallback_age, (int, float)) and not isinstance(fallback_age, bool):
        return round(max(0.0, float(fallback_age)), 2)
    return None


def _resolve_socketed_value(
    rune_valuer: Any, league: str, rune_names: list[str], fallback: float | None
) -> float | None:
    if rune_valuer is None or not rune_names:
        return fallback
    try:
        fn = rune_valuer.value_runes if hasattr(rune_valuer, "value_runes") else rune_valuer
        val = fn(league, rune_names) if callable(fn) else None
    except Exception:
        return fallback
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)) and float(val) >= 0.0:
        return float(val)
    return fallback


def _effective_focus_targets(config: WatchlistConfig) -> frozenset[str] | None:
    if config.focus_only_targets:
        cleaned = frozenset(str(t).strip() for t in config.focus_only_targets if str(t).strip())
        if cleaned:
            return cleaned
    if config.focus_mode == "only_desired" and config.desired_prefs:
        cleaned = frozenset(p.target for p in config.desired_prefs if p.target)
        if cleaned:
            return cleaned
    return None


class FloorScorer:
    """Scores PoE2 listings via conservative consensus of Pareto and quantile clearing floors."""

    def __init__(self, models_dir: Path | str | None = None, rune_valuer: Any = None, prior_lookup: Any = None) -> None:
        self.models_dir = Path(models_dir) if models_dir is not None else DEFAULT_MODELS_DIR
        self.rune_valuer = rune_valuer
        self.prior_lookup = prior_lookup
        self._bundles: dict[str, dict[str, Any] | None] = {}
        self._last_promotions: dict[str, PromotionDecision] = {}

    def _get_bundle(self, search_id: str) -> dict[str, Any] | None:
        cached = self._bundles.get(search_id)
        if cached is not None:
            return cached
        artifact = model_artifact_path(self.models_dir, search_id)
        if not artifact.is_file() and len(search_id) <= 180:
            legacy = self.models_dir / f"{search_id}.pkl"
            if legacy.is_file():
                artifact = legacy
        if artifact.is_file():
            try:
                with artifact.open("rb") as fh:
                    bundle = pickle.load(fh)
                if isinstance(bundle, dict) and ("model_q20" in bundle or "model" in bundle):
                    self._bundles[search_id] = bundle
                    return bundle
            except Exception as exc:
                logger.warning("Failed to load model bundle %s: %s", artifact, exc)
        return None

    def evict(self, search_id: str) -> None:
        """Evict cached model bundle for a deleted or rotated watchlist."""
        self._bundles.pop(search_id, None)

    def invalidate_bundle(self, model_key: str) -> None:
        """Alias for `evict` used by model lifecycle endpoints."""
        self._bundles.pop(model_key, None)

    def get_last_promotion(self, model_key: str) -> PromotionDecision | None:
        """Return the latest Champion-vs-Challenger PromotionDecision for `model_key`."""
        return self._last_promotions.get(model_key)

    def train(
        self,
        search_id: str,
        listings: list[dict[str, Any]],
        config: WatchlistConfig,
        instant_buyout_only: bool = True,
        model_key: str | None = None,
        force_promote: bool = False,
    ) -> ModelDiagnostics:
        effective_key = model_key or search_id
        diagnostics, bundle = train_quantile_model(
            search_id=effective_key,
            listings=listings,
            models_dir=self.models_dir,
            instant_buyout_only=instant_buyout_only,
            polarity_overrides=config.polarity_overrides,
            desired_prefs=config.desired_prefs,
            focus_training_on_desired=config.focus_training_on_desired,
            use_net_rune_price=config.use_net_rune_price,
            write_artifact=False,
            focus_only_targets=_effective_focus_targets(config),
        )
        if bundle is not None:
            cand_diag = {
                "sample_count": diagnostics.sample_count,
                "cv_pinball_loss": diagnostics.cv_pinball_loss,
                "cv_mdape": diagnostics.cv_mdape,
                "cv_coverage": diagnostics.cv_coverage,
                "cv_skill_score": diagnostics.cv_skill_score,
                "trained_at": diagnostics.trained_at,
            }
            decision = commit_training_candidate(
                self.models_dir, effective_key, bundle, cand_diag, force=force_promote
            )
            self._last_promotions[effective_key] = decision
            if decision.promoted:
                self._bundles[effective_key] = bundle
            else:
                self._bundles.pop(effective_key, None)
        else:
            self._bundles[effective_key] = None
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
        model_key: str | None = None,
        rune_valuer: Any = None,
        league: str | None = None,
    ) -> ScoredHit:
        effective_key = model_key or search_id
        received_at = _now_utc_iso()
        rv_league = league or (effective_key.split("|", 1)[0] if "|" in effective_key else "")
        sock_val = _resolve_socketed_value(
            rune_valuer if rune_valuer is not None else self.rune_valuer,
            rv_league,
            extracted.socketed_rune_names,
            extracted.socketed_value_exalt,
        )
        net_px = (
            max(0.0, listed_exalt - 0.8 * sock_val)
            if (listed_exalt is not None and sock_val is not None)
            else extracted.net_price_exalt
        )
        fit_score, desired_top_pct, meets_mins = (
            compute_player_fit(extracted, config.desired_prefs, active_listings, config.polarity_overrides)
            if config.desired_prefs
            else (None, None, None)
        )
        v2_fields: dict[str, Any] = {
            "empty_socket_count": extracted.empty_socket_count,
            "filled_socket_count": extracted.filled_socket_count,
            "socketed_rune_names": list(extracted.socketed_rune_names),
            "socketed_gem_details": list(extracted.socketed_gem_details),
            "socketed_value_exalt": sock_val,
            "net_price_exalt": net_px,
            "player_fit_score": fit_score,
            "desired_roll_top_pct": desired_top_pct,
            "meets_desired_mins": meets_mins,
        }
        focus_targets = _effective_focus_targets(config)
        focus_mode_active = bool(focus_targets)
        bucket_key = make_bucket_key(
            extracted.granted_skill_level,
            extracted.socket_count,
            extracted.corrupted,
            extracted.enchant_hashes,
        )
        if extracted.identified:
            roll_top_pct, mod_summary = compute_roll_percentiles(
                extracted,
                active_listings,
                polarity_overrides=config.polarity_overrides,
                focus_targets=focus_targets,
            )
            bundle = self._get_bundle(effective_key)
            mode: Literal["dual", "pareto_only"] = "dual" if bundle is not None else "pareto_only"
            mod_weights = bundle.get("mod_weights") if bundle is not None else None
            weighted_roll_top_pct = (
                compute_weighted_roll_percentile(
                    extracted,
                    mod_weights,
                    polarity_overrides=config.polarity_overrides,
                    negative_mod_hashes=(
                        (bundle.get("drawback_mod_hashes") or bundle.get("negative_mod_warnings"))
                        if bundle is not None
                        else None
                    ),
                    focus_targets=focus_targets,
                )
                if mod_weights
                else None
            )
        else:
            roll_top_pct = None
            mod_summary = []
            bundle = None
            mode = "pareto_only"
            mod_weights = None
            weighted_roll_top_pct = None
        fee_gold = extracted.fee_gold
        listing_age_hours = _compute_listing_age_hours(extracted.indexed_at, extracted.age_hours)

        base_hit: dict[str, Any] = {
            "listing_id": extracted.listing_id, "search_id": search_id,
            "item_name": extracted.item_name, "base_type": extracted.base_type,
            "listed_raw": listed_raw, "listed_exalt": listed_exalt,
            "roll_top_pct": roll_top_pct, "weighted_roll_top_pct": weighted_roll_top_pct,
            "fee_gold": fee_gold, "mode": mode, "mod_summary": mod_summary,
            "received_at": received_at, "fx_status": fx_status, "alert_dispatched": False,
            "indexed_at": extracted.indexed_at, "listing_age_hours": listing_age_hours,
            "identified": extracted.identified, "corrupted": extracted.corrupted,
            "socket_count": extracted.socket_count, "quality": extracted.quality,
            "ilvl": extracted.ilvl, "granted_skill_level": extracted.granted_skill_level,
            "rune_mods": list(extracted.rune_mod_labels), "account_name": extracted.account_name,
            "focus_mode_active": focus_mode_active,
            **v2_fields,
        }
        if fx_status != "ok" or listed_exalt is None:
            conf_s, conf_b, conf_r = compute_hit_confidence(
                mode=mode, bundle=bundle, bucket_key=bucket_key, bucket_fallback=False,
                bucket_sigma=None, pareto_floor=None, model_floor=None, comp_count=0,
                pareto_soft=False, new_market_high_roll=False, active_count=len(active_listings),
                fx_status=fx_status, listing_age_hours=listing_age_hours,
                identified=extracted.identified, focus_mode_active=focus_mode_active,
            )
            return ScoredHit(
                tier=0, bucket_key=bucket_key, confidence_score=conf_s,
                confidence_band=conf_b, confidence_reasons=conf_r, **base_hit,
            )

        use_net = bool(config.use_net_rune_price)
        eval_price = net_px if (use_net and net_px is not None and net_px > 0.0) else listed_exalt
        pareto = find_pareto_floor(
            extracted,
            active_listings,
            polarity_overrides=config.polarity_overrides,
            instant_buyout_only=instant_buyout_only,
            mod_weights=mod_weights,
            use_net_rune_price=use_net,
            focus_targets=focus_targets,
        )
        pareto_floor: float | None = pareto["pareto_floor_exalt"]
        if bundle is not None:
            model_floor, model_median, bucket_sigma = predict_model_details(
                bundle, extracted, socketed_value_exalt=sock_val
            )
        else:
            model_floor, model_median, bucket_sigma = None, None, None

        spread_ratio: float | None = None
        if model_floor is not None and model_median is not None and model_floor > 0.0 and model_median > 0.0:
            spread_ratio = max(0.0, (model_median - model_floor) / model_median)

        effective_floor: float | None = (
            min(pareto_floor, model_floor) if (pareto_floor is not None and model_floor is not None)
            else (pareto_floor if pareto_floor is not None else model_floor)
        )
        if mode == "pareto_only" and self.prior_lookup is not None and effective_floor is not None and len(active_listings) < 15 and not extracted.corrupted:
            prior_ex = resolve_market_prior_exalt(
                self.prior_lookup, rv_league, extracted.item_name, base_type=extracted.base_type
            )
            effective_floor, _ = apply_cold_start_prior(
                effective_floor, mode=mode, n_active=len(active_listings), prior_exalt=prior_ex
            )

        snr_sigma: float | None = None
        sigma_for_snr = bucket_sigma if bucket_sigma is not None else (bundle.get("oof_sigma") if bundle is not None else None)
        if (
            effective_floor is not None
            and effective_floor > 0.0
            and eval_price > 0.0
            and isinstance(sigma_for_snr, (int, float))
            and sigma_for_snr > 0.0
        ):
            snr_sigma = math.log(effective_floor / eval_price) / float(sigma_for_snr)

        conf_score, conf_band, conf_reasons = compute_hit_confidence(
            mode=mode, bundle=bundle, bucket_key=pareto["bucket_key"],
            bucket_fallback=bool(pareto["bucket_fallback"]), bucket_sigma=bucket_sigma,
            pareto_floor=pareto_floor, model_floor=model_floor,
            comp_count=len(pareto["comparable_ids"]),
            pareto_soft=bool(pareto.get("pareto_soft", False)),
            new_market_high_roll=bool(pareto["new_market_high_roll"]),
            active_count=len(active_listings), fx_status=fx_status,
            listing_age_hours=listing_age_hours, identified=extracted.identified,
            focus_mode_active=focus_mode_active,
        )
        raw_savings = (effective_floor - eval_price) if (effective_floor is not None and effective_floor > 0.0) else None
        exalt_per_10k_gold = (
            (raw_savings / (fee_gold / 10000.0))
            if raw_savings is not None and fee_gold is not None and fee_gold > 0
            else None
        )
        tier, discount_pct, abs_savings_exalt = evaluate_tier_gate(
            effective_floor=effective_floor, eval_price=eval_price, roll_top_pct=roll_top_pct,
            config=config, mode=mode, pareto_floor=pareto_floor, model_floor=model_floor,
            pareto_soft=bool(pareto.get("pareto_soft", False)),
            comp_count=len(pareto["comparable_ids"]), bundle=bundle,
            bucket_sigma=bucket_sigma, sigma_for_snr=sigma_for_snr, snr_sigma=snr_sigma,
            fit_score=fit_score, meets_mins=meets_mins,
            exalt_per_10k_gold=exalt_per_10k_gold, confidence_score=conf_score,
        )
        expected_profit_exalt = (model_median - eval_price) if model_median is not None else None
        floor_attr = (
            compute_floor_attribution(bundle, extracted, model_floor, socketed_value_exalt=sock_val)
            if (bundle is not None and model_floor is not None)
            else None
        )
        deal_score = compute_deal_score(
            effective_floor=effective_floor, eval_price=eval_price,
            discount_pct=discount_pct, abs_savings_exalt=abs_savings_exalt,
            snr_sigma=snr_sigma, spread_ratio=spread_ratio,
            weighted_roll_top_pct=weighted_roll_top_pct, roll_top_pct=roll_top_pct,
            listing_age_hours=listing_age_hours,
        )

        # Safety cap: unidentified uniques lack roll info and must never fire deal alerts.
        if not extracted.identified:
            tier = 0
            deal_score = None

        return ScoredHit(
            pareto_floor_exalt=pareto_floor, model_floor_exalt=model_floor,
            model_median_exalt=model_median, spread_ratio=spread_ratio,
            effective_floor_exalt=effective_floor, discount_pct=discount_pct,
            abs_savings_exalt=abs_savings_exalt, expected_profit_exalt=expected_profit_exalt,
            exalt_per_10k_gold=exalt_per_10k_gold, deal_score=deal_score,
            bucket_sigma=bucket_sigma, tier=tier, bucket_key=pareto["bucket_key"],
            bucket_fallback=pareto["bucket_fallback"],
            pareto_soft=bool(pareto.get("pareto_soft", False)),
            pareto_outlier_trimmed=bool(pareto.get("pareto_outlier_trimmed", False)),
            snr_sigma=snr_sigma, new_market_high_roll=pareto["new_market_high_roll"],
            comparable_ids=pareto["comparable_ids"],
            confidence_score=conf_score, confidence_band=conf_band,
            confidence_reasons=conf_reasons, floor_attribution=floor_attr, **base_hit,
        )
