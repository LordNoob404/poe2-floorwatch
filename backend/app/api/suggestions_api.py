"""Watchlist suggestion listing, manual generation, apply, and dismiss endpoints."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request

from app.api.common import _watchlist_not_found_exc
from app.features.corruption import is_shared_item_group, pool_model_key
from app.ml.stat_curve import compute_stat_price_curve
from app.schemas import ModelDiagnostics, WatchlistConfigPatch
from app.schemas_v2 import SuggestionActionResponse, WatchlistSuggestion

logger = logging.getLogger(__name__)
router = APIRouter()

_ALLOWED_TIER_KEYS = ("t1_discount_pct", "t2_discount_pct", "t3_discount_pct")
_CANONICAL_KW = ("search_id", "league", "item_group", "item_name", "listings", "config", "min_samples")


def auto_suggestions_min_samples(override: int | None = None) -> int:
    """Resolve effective min_samples threshold from override or AUTO_WATCHLIST_MIN_SAMPLES."""
    if override is not None:
        return max(1, int(override))
    try:
        return max(1, int(os.environ.get("AUTO_WATCHLIST_MIN_SAMPLES", "200")))
    except (TypeError, ValueError):
        return 200


def _invoke_auto_watchlist(wl: Any, listings: list[dict[str, Any]], min_samples: int, diagnostics: Any = None) -> list[WatchlistSuggestion]:
    try:
        from app.ml.auto_watchlist import generate_suggestions
    except ImportError:
        return []
    candidates: dict[str, Any] = {
        "search_id": wl.search_id, "source_search_id": wl.search_id,
        "league": wl.league, "item_group": wl.item_group or f"search:{wl.search_id}",
        "item_name": wl.item_name or wl.label, "listings": listings,
        "training_listings": listings, "pool_rows": listings,
        "config": wl.config, "current_config": wl.config, "diagnostics": diagnostics,
        "search_url": wl.search_url, "trade_url": wl.search_url, "min_samples": min_samples,
    }
    params = inspect.signature(generate_suggestions).parameters
    var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs = {k: candidates[k] for k in _CANONICAL_KW} if var_kw else {k: v for k, v in candidates.items() if k in params}
    raw_out = generate_suggestions(**kwargs)
    if not raw_out:
        return []
    return [x if isinstance(x, WatchlistSuggestion) else WatchlistSuggestion.model_validate(x) for x in raw_out]


def _load_latest_diagnostics(repo: Any, search_id: str) -> ModelDiagnostics | None:
    if not hasattr(repo, "get_latest_model_snapshot"):
        return None
    snap = repo.get_latest_model_snapshot(search_id)
    if not isinstance(snap, dict):
        return None
    fs = snap.get("feature_schema") if isinstance(snap.get("feature_schema"), dict) else {}
    extra = fs.get("diagnostics_extra") if isinstance(fs.get("diagnostics_extra"), dict) else {}
    return ModelDiagnostics(
        sample_count=int(snap.get("sample_count") or 0),
        mode=snap.get("mode") if snap.get("mode") in ("dual", "pareto_only") else "pareto_only",
        cv_pinball_loss=snap.get("cv_pinball_loss"),
        cv_mdape=snap.get("cv_mdape"),
        cv_coverage=extra.get("cv_coverage"),
        cv_skill_score=extra.get("cv_skill_score"),
        oof_sigma=extra.get("oof_sigma"),
        cal_shift_log=extra.get("cal_shift_log"),
        feature_schema=fs,
        artifact_path=snap.get("artifact_path"),
        trained_at=str(snap.get("trained_at") or ""),
    )


async def generate_and_persist_suggestions(
    repo: Any, wl: Any, listings: list[dict[str, Any]], *, min_samples: int | None = None, diagnostics: Any = None,
) -> list[WatchlistSuggestion]:
    """Generate suggestions off the event loop and persist via repository."""
    eff_min = auto_suggestions_min_samples(min_samples)
    if len(listings) < eff_min:
        return []
    eff_diag = diagnostics if diagnostics is not None else _load_latest_diagnostics(repo, wl.search_id)
    generated = await asyncio.to_thread(_invoke_auto_watchlist, wl, listings, eff_min, eff_diag)
    if not generated:
        return []
    repo.upsert_watchlist_suggestions(generated)
    persisted: list[WatchlistSuggestion] = []
    seen: set[str] = set()
    for item in generated:
        if item.suggestion_key not in seen:
            seen.add(item.suggestion_key)
            saved = repo.get_watchlist_suggestion(item.suggestion_key)
            persisted.append(saved if saved is not None else item)
    return persisted


def _load_wl_training_listings(repo: Any, wl: Any) -> list[dict[str, Any]]:
    if is_shared_item_group(wl.item_group) and wl.item_group and hasattr(repo, "get_pool_training_listings"):
        return repo.get_pool_training_listings(wl.league, wl.item_group, instant_buyout_only=wl.instant_buyout_only, include_raw=False)
    return repo.get_training_listings(wl.search_id, instant_buyout_only=wl.instant_buyout_only, include_raw=False)


def _resolve_stat_curve_watchlist(
    repo: Any,
    search_id: str | None,
    item_group: str | None,
    league: str | None,
) -> Any:
    cleaned_sid = (search_id or "").strip() or None
    if cleaned_sid is not None:
        wl = repo.get_watchlist(cleaned_sid)
        if wl is None:
            raise _watchlist_not_found_exc(cleaned_sid)
        return wl
    cleaned_ig = (item_group or "").strip() or None
    cleaned_lg = (league or "").strip() or None
    if cleaned_ig is not None:
        if cleaned_lg is not None and is_shared_item_group(cleaned_ig) and hasattr(repo, "find_pool_watchlist"):
            wl = repo.find_pool_watchlist(cleaned_lg, cleaned_ig)
            if wl is not None:
                return wl
        matches = [
            w for w in repo.list_watchlists()
            if (w.item_group or "").strip().lower() == cleaned_ig.lower()
            and (cleaned_lg is None or (w.league or "").strip().lower() == cleaned_lg.lower())
        ]
        if not matches:
            raise HTTPException(status_code=404, detail=f"No watchlist found for item_group '{cleaned_ig}'")
        return max(matches, key=lambda w: (int(w.pool_listing_count or w.listing_count or 0), int(w.listing_count or 0)))
    candidates = [
        w for w in repo.list_watchlists()
        if cleaned_lg is None or (w.league or "").strip().lower() == cleaned_lg.lower()
    ]
    if not candidates:
        raise HTTPException(status_code=404, detail="No watchlists found")
    return max(candidates, key=lambda w: (int(w.pool_listing_count or w.listing_count or 0), int(w.listing_count or 0)))


def _safe_get_bundle(request: Request, model_key: str, search_id: str) -> dict[str, Any] | None:
    scorer = getattr(request.app.state, "scorer", None)
    if scorer is None or not hasattr(scorer, "_get_bundle"):
        return None
    try:
        bundle = scorer._get_bundle(model_key)
        if bundle is None and model_key != search_id:
            bundle = scorer._get_bundle(search_id)
        return bundle if isinstance(bundle, dict) else None
    except Exception as exc:
        logger.debug("Stat curve bundle lookup failed for %s: %s", model_key, exc)
        return None


@router.get("/suggestions/stat-curve")
async def get_stat_price_curve(
    request: Request,
    search_id: str | None = Query(default=None),
    item_group: str | None = Query(default=None),
    league: str | None = Query(default=None),
    stat_hash: str | None = Query(default=None),
    corrupted: Literal["all", "clean", "corrupted"] = Query(default="all"),
    sockets: int | None = Query(default=None, ge=0),
    active_only: bool = Query(default=True),
) -> dict[str, Any]:
    """Return quantile price curve, step costs, and Vaal over-roll multipliers for a stat."""
    repo = request.app.state.repo
    wl = _resolve_stat_curve_watchlist(repo, search_id, item_group, league)
    if active_only:
        if is_shared_item_group(wl.item_group) and wl.item_group and hasattr(repo, "get_pool_active_listings"):
            listings = repo.get_pool_active_listings(
                wl.league, wl.item_group, instant_buyout_only=wl.instant_buyout_only, include_raw=False
            )
        else:
            listings = repo.get_active_listings(
                wl.search_id, instant_buyout_only=wl.instant_buyout_only, include_raw=False
            )
    else:
        listings = _load_wl_training_listings(repo, wl)
    mkey = pool_model_key(wl.league, wl.item_group, wl.search_id)
    bundle = _safe_get_bundle(request, mkey, wl.search_id)
    mod_weights = bundle.get("mod_weights") if isinstance(bundle, dict) else None
    curve = await asyncio.to_thread(
        compute_stat_price_curve,
        listings,
        stat_hash=(stat_hash or "").strip() or None,
        corrupted=corrupted,
        sockets=sockets,
        mod_weights=mod_weights,
        polarity_overrides=wl.config.polarity_overrides if wl.config else None,
        use_net_rune_price=bool(wl.config.use_net_rune_price) if wl.config else False,
        bundle=bundle,
    )
    return {
        "item_name": wl.item_name or wl.label,
        "item_group": wl.item_group or f"search:{wl.search_id}",
        "league": wl.league,
        "search_id": wl.search_id,
        **curve,
    }


@router.get("/suggestions", response_model=list[WatchlistSuggestion])
async def list_suggestions(
    request: Request,
    status: str | None = Query(default=None),
    league: str | None = Query(default=None),
    item_group: str | None = Query(default=None),
) -> list[WatchlistSuggestion]:
    return request.app.state.repo.list_watchlist_suggestions(
        status=status or None, league=league or None, item_group=item_group or None
    )


@router.post("/suggestions/generate", response_model=list[WatchlistSuggestion])
async def generate_suggestions_endpoint(
    request: Request,
    search_id: str | None = Query(default=None),
    min_samples: int | None = Query(default=None, ge=1),
) -> list[WatchlistSuggestion]:
    repo = request.app.state.repo
    eff_min = auto_suggestions_min_samples(min_samples)
    cleaned_sid = (search_id or "").strip() or None
    if cleaned_sid is not None:
        wl = repo.get_watchlist(cleaned_sid)
        if wl is None:
            raise _watchlist_not_found_exc(cleaned_sid)
        targets = [wl]
    else:
        targets, seen_pools = [], set()
        for wl in repo.list_watchlists():
            if is_shared_item_group(wl.item_group) and wl.item_group:
                pk = (wl.league.lower(), wl.item_group)
                if pk in seen_pools:
                    continue
                seen_pools.add(pk)
            targets.append(wl)
    results: list[WatchlistSuggestion] = []
    for wl in targets:
        try:
            results.extend(await generate_and_persist_suggestions(repo, wl, _load_wl_training_listings(repo, wl), min_samples=eff_min))
        except Exception as exc:
            logger.warning("Suggestion generation failed for %s: %s", wl.search_id, exc)
    return results


@router.post("/suggestions/{suggestion_key}/apply", response_model=SuggestionActionResponse)
async def apply_suggestion(suggestion_key: str, request: Request) -> SuggestionActionResponse:
    repo = request.app.state.repo
    suggestion = repo.get_watchlist_suggestion(suggestion_key)
    if suggestion is None:
        raise HTTPException(status_code=404, detail=f"Suggestion '{suggestion_key}' not found")
    target_ids: list[str] = []
    if is_shared_item_group(suggestion.item_group) and hasattr(repo, "get_sibling_search_ids"):
        target_ids.extend(repo.get_sibling_search_ids(suggestion.league, suggestion.item_group))
    if suggestion.source_search_id and suggestion.source_search_id not in target_ids:
        target_ids.append(suggestion.source_search_id)
    tier_updates = {k: float(suggestion.suggested_tiers[k]) for k in _ALLOWED_TIER_KEYS if suggestion.suggested_tiers.get(k) is not None}
    updated_search_ids: list[str] = []
    for sid in target_ids:
        wl = repo.get_watchlist(sid)
        if wl is None:
            continue
        new_tiers = wl.config.tiers.model_copy(update=tier_updates) if tier_updates else None
        patch = WatchlistConfigPatch(tiers=new_tiers, min_savings_exalt=float(suggestion.suggested_min_savings_exalt))
        if repo.update_watchlist_config(sid, patch) is not None:
            updated_search_ids.append(sid)
    repo.update_suggestion_status(suggestion_key, "applied")
    return SuggestionActionResponse(ok=True, suggestion_key=suggestion_key, status="applied", updated_search_ids=updated_search_ids)


@router.post("/suggestions/{suggestion_key}/dismiss", response_model=SuggestionActionResponse)
async def dismiss_suggestion(suggestion_key: str, request: Request) -> SuggestionActionResponse:
    if not request.app.state.repo.update_suggestion_status(suggestion_key, "dismissed"):
        raise HTTPException(status_code=404, detail=f"Suggestion '{suggestion_key}' not found")
    return SuggestionActionResponse(ok=True, suggestion_key=suggestion_key, status="dismissed", updated_search_ids=[])
