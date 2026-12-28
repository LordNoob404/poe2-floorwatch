"""Watchlist lifecycle, training, config, and simulation endpoints."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Request

from app.api.common import (
    SSEEventBus, _call_scorer_train, _dominant_item_group, _extract_valid_deduped,
    _get_active_cache, _get_last_watchlist_alert_ts, _reextract_stored_listings,
    _renormalize_stored_listings, _utc_now_iso, _watchlist_not_found_exc,
)
from app.api.fx_sync import apply_listing_rune_prices
from app.api.suggestions_api import auto_suggestions_min_samples, generate_and_persist_suggestions
from app.features.corruption import compute_item_group, is_shared_item_group, pool_model_key
from app.features.query_decoder import decode_search_query
from app.ml.cold_start import pick_clean_bucket_reference_p20
from app.schemas import (
    BootstrapRequest, BootstrapResponse, DeleteWatchlistResponse, RefreshIdsRequest,
    RefreshIdsResponse, RetrainResponse, ScoredHit, SimulateRequest, SimulateResponse,
    WatchlistConfigPatch, WatchlistSummary,
)

logger = logging.getLogger(__name__)
router = APIRouter()


async def _maybe_generate_suggestions(
    repo: Any, wl: Any, training_listings: list[dict[str, Any]], diagnostics: Any
) -> None:
    try:
        min_samples = auto_suggestions_min_samples()
        if len(training_listings) >= min_samples:
            await generate_and_persist_suggestions(
                repo, wl, training_listings, min_samples=min_samples, diagnostics=diagnostics
            )
    except Exception as exc:  # pragma: no cover - best-effort guard
        logger.warning("Best-effort auto-watchlist suggestions skipped for %s: %s", wl.search_id, exc)


def _load_pool_or_single_listings(
    repo: Any,
    search_id: str,
    league: str,
    item_group: str | None,
    instant_buyout_only: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    shared = is_shared_item_group(item_group)
    if shared and item_group and hasattr(repo, "get_pool_training_listings"):
        training = repo.get_pool_training_listings(
            league, item_group, instant_buyout_only=instant_buyout_only, include_raw=False
        )
        active = repo.get_pool_active_listings(
            league, item_group, search_id=search_id, instant_buyout_only=instant_buyout_only, include_raw=False
        )
        return training, active
    training = repo.get_training_listings(
        search_id, instant_buyout_only=instant_buyout_only, include_raw=False
    )
    active = repo.get_active_listings(
        search_id, instant_buyout_only=instant_buyout_only, include_raw=False
    )
    return training, active


def _sync_pool_snapshots_and_cache(
    app: Any,
    repo: Any,
    search_id: str,
    league: str,
    item_group: str | None,
    diagnostics: Any,
    active_listings: list[dict[str, Any]],
) -> None:
    active_cache = _get_active_cache(app)
    shared_cache_map = {row["listing_id"]: row for row in active_listings}
    active_cache[search_id] = shared_cache_map
    if is_shared_item_group(item_group) and item_group and hasattr(repo, "get_sibling_search_ids"):
        for sib_id in repo.get_sibling_search_ids(league, item_group):
            if sib_id == search_id:
                continue
            repo.save_model_snapshot(sib_id, diagnostics)
            active_cache[sib_id] = dict(shared_cache_map)


@router.post("/watchlists/bootstrap", response_model=BootstrapResponse)
async def bootstrap_watchlist(req: BootstrapRequest, request: Request) -> BootstrapResponse:
    repo = request.app.state.repo
    fx = request.app.state.fx
    extractor = request.app.state.extractor
    scorer = request.app.state.scorer
    sse_bus: SSEEventBus = request.app.state.sse_bus

    _, decoded_query = decode_search_query(req.search_id, req.search_url)
    wl = repo.upsert_watchlist(
        search_id=req.search_id,
        label=req.label,
        league=req.league,
        search_url=req.search_url,
        instant_buyout_only=req.instant_buyout_only,
        search_query_json=decoded_query.model_dump_json() if decoded_query is not None else None,
    )
    await fx.refresh_if_stale(req.league)

    now_iso = _utc_now_iso()
    rows: list[dict[str, Any]] = []
    quarantined = 0
    rune_valuer = getattr(request.app.state, "rune_valuer", None)
    for entry, extracted in _extract_valid_deduped(extractor, req.items):
        ig, disp = compute_item_group(
            extracted.item_name, extracted.base_type, extracted.rarity, extracted.identified,
            req.search_id, pool_rare_by_slot=wl.config.pool_rare_by_slot, local_stats=extracted.local_stats,
        )
        price_exalt, fx_status = fx.normalize(req.league, extracted.price_amount, extracted.price_currency)
        sock_val, net_px = apply_listing_rune_prices(extracted, rune_valuer, req.league, price_exalt)
        if fx_status == "quarantined":
            quarantined += 1
        rows.append({
            "listing_id": extracted.listing_id, "league": req.league, "item_name": disp, "item_group": ig,
            "indexed_at": extracted.indexed_at, "last_seen_at": now_iso, "price_amount": extracted.price_amount,
            "price_currency": extracted.price_currency, "price_exalt": price_exalt, "fx_status": fx_status,
            "socketed_value_exalt": sock_val, "net_price_exalt": net_px,
            "has_buyout_fee": extracted.has_buyout_fee, "source": "bootstrap", "features": extracted.model_dump(), "raw": entry,
        })

    ingested = repo.upsert_listings(req.search_id, rows)
    primary_group, primary_name = _dominant_item_group(rows, req.search_id)
    if primary_group and hasattr(repo, "update_watchlist_item_group"):
        repo.update_watchlist_item_group(req.search_id, primary_name, primary_group)
    shared = is_shared_item_group(primary_group)

    just_ingested_ids = {r["listing_id"] for r in rows}
    _renormalize_stored_listings(
        repo, fx, req.search_id, req.league,
        skip_ids=just_ingested_ids, item_group=primary_group if shared else None, rune_valuer=rune_valuer,
    )

    if req.all_result_ids is not None and len(req.all_result_ids) > 0:
        window_ids = set(req.all_result_ids)
        repo.mark_missing_listings_gone(
            req.search_id,
            window_ids | just_ingested_ids,
            now_iso,
            result_total=req.result_total,
            window_ids=window_ids,
        )
    if hasattr(repo, "link_lifecycle_signals"):
        repo.link_lifecycle_signals(req.search_id, now_iso)

    training_listings, active_listings = _load_pool_or_single_listings(
        repo, req.search_id, req.league, primary_group, req.instant_buyout_only
    )
    m_key = pool_model_key(req.league, primary_group, req.search_id)
    diagnostics = await asyncio.to_thread(
        _call_scorer_train, scorer, req.search_id, m_key,
        training_listings, wl.config, req.instant_buyout_only,
    )
    repo.save_model_snapshot(req.search_id, diagnostics)
    repo.update_watchlist_bootstrap_stats(
        req.search_id,
        last_bootstrapped_at=diagnostics.trained_at,
        listing_count=repo.count_listings(req.search_id),
    )
    _sync_pool_snapshots_and_cache(
        request.app, repo, req.search_id, req.league, primary_group, diagnostics, active_listings
    )
    await _maybe_generate_suggestions(
        repo,
        wl.model_copy(update={"item_group": primary_group, "item_name": primary_name}),
        training_listings,
        diagnostics,
    )

    response = BootstrapResponse(
        search_id=req.search_id,
        ingested=ingested,
        quarantined=quarantined,
        model_mode=diagnostics.mode,
        cv_mdape=diagnostics.cv_mdape,
    )
    sse_bus.publish("bootstrap_done", response.model_dump())
    return response


@router.get("/watchlists", response_model=list[WatchlistSummary])
async def list_watchlists(request: Request) -> list[WatchlistSummary]:
    summaries = request.app.state.repo.list_watchlists()
    market = getattr(request.app.state, "market", None)
    if market is not None:
        for wl in summaries:
            if not wl.item_name:
                continue
            ref_p20 = pick_clean_bucket_reference_p20(wl.buckets)
            try:
                wl.market_prior = market.get_item_prior(
                    wl.league, wl.item_name, reference_p50_exalt=ref_p20, item_group=wl.item_group
                )
            except Exception:  # noqa: BLE001 - best-effort enrichment
                logger.debug("Market prior lookup skipped for %s", wl.search_id)
    return summaries


@router.patch("/watchlists/{search_id}/config", response_model=WatchlistSummary)
async def patch_watchlist_config(
    search_id: str, patch: WatchlistConfigPatch, request: Request
) -> WatchlistSummary:
    updated = request.app.state.repo.update_watchlist_config(search_id, patch)
    if updated is None:
        raise _watchlist_not_found_exc(search_id)
    if patch.instant_buyout_only is not None or patch.pool_rare_by_slot is not None or patch.focus_only_targets is not None:
        _get_active_cache(request.app).pop(search_id, None)
    return updated


@router.post("/watchlists/{search_id}/retrain", response_model=RetrainResponse)
async def retrain_watchlist(search_id: str, request: Request) -> RetrainResponse:
    repo = request.app.state.repo
    fx = request.app.state.fx
    scorer = request.app.state.scorer
    sse_bus: SSEEventBus = request.app.state.sse_bus

    wl = repo.get_watchlist(search_id)
    if wl is None:
        raise _watchlist_not_found_exc(search_id)

    shared = is_shared_item_group(wl.item_group)
    _reextract_stored_listings(
        repo, getattr(request.app.state, "extractor", None), search_id,
        league=wl.league if shared else None, item_group=wl.item_group if shared else None,
    )
    _renormalize_stored_listings(
        repo, fx, search_id, wl.league, item_group=wl.item_group if shared else None,
        rune_valuer=getattr(request.app.state, "rune_valuer", None),
    )

    training_listings, active_listings = _load_pool_or_single_listings(
        repo, search_id, wl.league, wl.item_group, wl.instant_buyout_only
    )
    m_key = pool_model_key(wl.league, wl.item_group, search_id)
    diagnostics = await asyncio.to_thread(
        _call_scorer_train, scorer, search_id, m_key,
        training_listings, wl.config, wl.instant_buyout_only,
    )
    promo = scorer.get_last_promotion(m_key) if hasattr(scorer, "get_last_promotion") else None
    promoted = promo.promoted if promo is not None else True
    if promoted:
        repo.save_model_snapshot(search_id, diagnostics)
        repo.update_watchlist_bootstrap_stats(
            search_id,
            last_bootstrapped_at=diagnostics.trained_at,
            listing_count=repo.count_listings(search_id),
        )
        _sync_pool_snapshots_and_cache(
            request.app, repo, search_id, wl.league, wl.item_group, diagnostics, active_listings
        )
        await _maybe_generate_suggestions(repo, wl, training_listings, diagnostics)
    sse_bus.publish(
        "bootstrap_done",
        BootstrapResponse(
            search_id=search_id, ingested=0, quarantined=0,
            model_mode=diagnostics.mode, cv_mdape=diagnostics.cv_mdape,
        ).model_dump(),
    )
    return RetrainResponse(
        search_id=search_id,
        sample_count=diagnostics.sample_count,
        model_mode=diagnostics.mode,
        cv_mdape=diagnostics.cv_mdape,
        cv_coverage=diagnostics.cv_coverage,
        cv_skill_score=diagnostics.cv_skill_score,
        promoted=promoted,
        promotion_reason=promo.reason if promo is not None else None,
    )


@router.delete("/watchlists/{search_id}", response_model=DeleteWatchlistResponse)
async def delete_watchlist(search_id: str, request: Request) -> DeleteWatchlistResponse:
    repo = request.app.state.repo
    scorer = request.app.state.scorer
    if not repo.delete_watchlist(search_id):
        raise _watchlist_not_found_exc(search_id)
    _get_active_cache(request.app).pop(search_id, None)
    _get_last_watchlist_alert_ts(request.app).pop(search_id, None)
    if hasattr(scorer, "evict"):
        scorer.evict(search_id)
    models_dir = getattr(scorer, "models_dir", None)
    if models_dir is not None and hasattr(repo, "gc_orphan_artifacts"):
        repo.gc_orphan_artifacts(models_dir)
    return DeleteWatchlistResponse(deleted=True, search_id=search_id)


@router.post("/watchlists/{search_id}/simulate", response_model=SimulateResponse)
async def simulate_watchlist(
    search_id: str, req: SimulateRequest, request: Request
) -> SimulateResponse:
    repo = request.app.state.repo
    wl = repo.get_watchlist(search_id)
    if wl is None:
        raise _watchlist_not_found_exc(search_id)

    events = repo.list_events(search_id=search_id, min_tier=0, limit=req.limit)
    t = req.tiers or wl.config.tiers
    min_savings = req.min_savings_exalt if req.min_savings_exalt is not None else wl.config.min_savings_exalt
    min_snr = req.min_snr_sigma if req.min_snr_sigma is not None else wl.config.min_snr_sigma

    tier_counts = {"1": 0, "2": 0, "3": 0}
    alerting_hits: list[ScoredHit] = []
    for hit in events:
        sim_tier = 0
        if (
            hit.fx_status == "ok"
            and hit.listed_exalt is not None
            and hit.effective_floor_exalt is not None
            and hit.effective_floor_exalt > 0.0
        ):
            abs_savings = hit.effective_floor_exalt - hit.listed_exalt
            discount_pct = abs_savings / hit.effective_floor_exalt
            roll_top = hit.roll_top_pct
            is_t3 = (
                discount_pct >= t.t3_discount_pct and abs_savings >= t.t3_abs_savings_exalt
            ) or (
                roll_top is not None and roll_top <= t.t3_roll_top_pct
                and discount_pct >= t.t3_roll_discount_pct and abs_savings >= t.t3_roll_abs_savings_exalt
            )
            is_t2 = (
                discount_pct >= t.t2_discount_pct and abs_savings >= t.t2_abs_savings_exalt
            ) or (
                roll_top is not None and roll_top <= t.t2_roll_top_pct
                and discount_pct >= t.t2_roll_discount_pct and abs_savings >= t.t2_roll_abs_savings_exalt
            )
            is_t1 = discount_pct >= t.t1_discount_pct and abs_savings >= t.t1_abs_savings_exalt
            if is_t3:
                sim_tier = 3
            elif is_t2:
                sim_tier = 2
            elif is_t1:
                sim_tier = 1
            if abs_savings < min_savings:
                sim_tier = 0
            pareto_anchored = (
                hit.pareto_floor_exalt is not None
                and len(hit.comparable_ids) >= 2
                and (hit.model_floor_exalt is None or hit.pareto_floor_exalt <= hit.model_floor_exalt * 1.5)
            )
            if (
                hit.mode == "dual"
                and min_snr > 0.0
                and hit.snr_sigma is not None
                and hit.snr_sigma < min_snr
                and not pareto_anchored
            ):
                if hit.bucket_sigma is not None and hit.bucket_sigma >= 1.5 and hit.snr_sigma < 1.0:
                    sim_tier = 0
                elif sim_tier > 1:
                    sim_tier = 1
        if sim_tier >= 1:
            tier_counts[str(sim_tier)] += 1
            alerting_hits.append(hit.model_copy(update={"tier": sim_tier}))

    return SimulateResponse(
        evaluated=len(events),
        would_alert_total=len(alerting_hits),
        tier_counts=tier_counts,
        sample_hits=alerting_hits[:20],
    )


@router.post("/watchlists/{search_id}/refresh-ids", response_model=RefreshIdsResponse)
async def refresh_watchlist_ids(
    search_id: str, req: RefreshIdsRequest, request: Request
) -> RefreshIdsResponse:
    """Lightweight ID-only disappearance check (1 /search/ call, 0 /fetch/ calls)."""
    repo = request.app.state.repo
    wl = repo.get_watchlist(search_id)
    if wl is None:
        raise _watchlist_not_found_exc(search_id)

    marked_gone, estimated_sold = repo.mark_missing_listings_gone(
        search_id, set(req.all_result_ids), _utc_now_iso(), result_total=req.result_total
    )
    active_cache = _get_active_cache(request.app)
    active_cache.pop(search_id, None)
    if is_shared_item_group(wl.item_group) and wl.item_group:
        for sid in repo.get_sibling_search_ids(wl.league, wl.item_group):
            active_cache.pop(sid, None)
    return RefreshIdsResponse(search_id=search_id, marked_gone=marked_gone, estimated_sold=estimated_sold)
