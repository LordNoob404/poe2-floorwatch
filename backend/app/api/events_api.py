"""Live-hit scoring, passive ingest, event feed, and SSE stream endpoints."""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse

from app.api.common import (
    SSEEventBus, _call_scorer_train, _dominant_item_group, _extract_valid_deduped,
    _format_listed_raw, _get_active_cache, _get_last_watchlist_alert_ts, _parse_listed_raw,
    _prune_stale_cache, _schedule_fx_refresh, _utc_now_iso, _watchlist_not_found_exc, populate_hit_urls,
)
from app.api.fx_sync import apply_listing_rune_prices
from app.features.corruption import compute_item_group, is_shared_item_group, pool_model_key
from app.schemas import (
    BootstrapResponse, LiveHitRequest, LiveHitResponse, ModelDiagnostics,
    PassiveIngestRequest, PassiveIngestResponse, ScoredHit,
)

router = APIRouter()
_SCORE_SIG_CACHE: dict[int, tuple[Any, tuple[bool, bool, bool]]] = {}


def _cache_entry(row: dict[str, Any], search_id: str, first_seen: str, last_seen: str) -> dict[str, Any]:
    return {
        "listing_id": row["listing_id"], "search_id": search_id, "indexed_at": row["indexed_at"],
        "first_seen_at": first_seen, "last_seen_at": last_seen, "price_amount": row["price_amount"],
        "price_currency": row["price_currency"], "price_exalt": row["price_exalt"],
        "socketed_value_exalt": row.get("socketed_value_exalt"), "net_price_exalt": row.get("net_price_exalt"),
        "fx_status": row["fx_status"], "has_buyout_fee": bool(row["has_buyout_fee"]),
        "source": row["source"], "features": row["features"], "raw": None,
    }


def _score_with_optional_rune_valuer(
    scorer: Any, search_id: str, model_key: str, extracted: Any,
    listed_exalt: float | None, listed_raw: str, fx_status: str,
    config: Any, active_listings: list[dict[str, Any]],
    instant_buyout_only: bool, rune_valuer: Any, league: str,
) -> Any:
    fn = scorer.score
    fn_target = getattr(fn, "__func__", fn)
    cached = _SCORE_SIG_CACHE.get(id(fn))
    if cached is not None and cached[0] is fn_target:
        has_mk, has_rv, has_lg = cached[1]
    else:
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        flags = ("model_key" in params, "rune_valuer" in params, "league" in params)
        if len(_SCORE_SIG_CACHE) > 128:
            _SCORE_SIG_CACHE.clear()
        _SCORE_SIG_CACHE[id(fn)] = (fn_target, flags)
        has_mk, has_rv, has_lg = flags
    kw: dict[str, Any] = {"instant_buyout_only": instant_buyout_only}
    if has_mk:
        kw["model_key"] = model_key
    if has_rv and rune_valuer is not None:
        kw["rune_valuer"] = rune_valuer
    if has_lg:
        kw["league"] = league
    return fn(search_id, extracted, listed_exalt, listed_raw, fx_status, config, active_listings, **kw)


def _try_auto_attach_pool_watchlist(
    repo: Any, search_id: str, req: LiveHitRequest, extracted_items: list[tuple[dict[str, Any], Any]],
) -> Any:
    if not extracted_items or not hasattr(repo, "find_pool_watchlist"):
        return None
    _, first_ext = extracted_items[0]
    fg, fn = compute_item_group(
        first_ext.item_name, first_ext.base_type, first_ext.rarity, first_ext.identified, search_id
    )
    if not is_shared_item_group(fg):
        return None
    peer_wl = repo.find_pool_watchlist(req.league, fg)
    if peer_wl is None:
        return None
    wl = repo.upsert_watchlist(
        search_id=search_id,
        label=f"{fn} (Live)",
        league=req.league,
        search_url=req.search_url,
        instant_buyout_only=peer_wl.instant_buyout_only,
        config=peer_wl.config,
        item_name=fn,
        item_group=fg,
    )
    peer_snap = repo.get_latest_model_snapshot(peer_wl.search_id)
    if peer_snap is not None:
        fs = peer_snap.get("feature_schema") or {}
        extra = fs.get("diagnostics_extra") if isinstance(fs, dict) else {}
        extra = extra if isinstance(extra, dict) else {}
        repo.save_model_snapshot(
            search_id,
            ModelDiagnostics(
                sample_count=int(peer_snap["sample_count"]), mode=peer_snap["mode"],
                cv_pinball_loss=peer_snap.get("cv_pinball_loss"), cv_mdape=peer_snap.get("cv_mdape"),
                cv_coverage=extra.get("cv_coverage"), cv_skill_score=extra.get("cv_skill_score"),
                oof_sigma=extra.get("oof_sigma"), cal_shift_log=extra.get("cal_shift_log"),
                feature_schema=fs, artifact_path=peer_snap.get("artifact_path"), trained_at=peer_snap["trained_at"],
            ),
        )
    return wl


@router.post("/watchlists/{search_id}/live-hit", response_model=LiveHitResponse)
async def live_hit(search_id: str, req: LiveHitRequest, request: Request) -> LiveHitResponse:
    repo = request.app.state.repo
    fx = request.app.state.fx
    extractor = request.app.state.extractor
    scorer = request.app.state.scorer
    alerts = request.app.state.alerts
    sse_bus: SSEEventBus = request.app.state.sse_bus

    extracted_items = _extract_valid_deduped(extractor, req.items, dedupe_by_price=True)
    wl = repo.get_watchlist(search_id)
    if wl is None:
        wl = _try_auto_attach_pool_watchlist(repo, search_id, req, extracted_items)
        if wl is None:
            raise _watchlist_not_found_exc(search_id)

    if fx.is_stale(req.league):
        _schedule_fx_refresh(request.app, fx, req.league)

    shared = is_shared_item_group(wl.item_group)
    m_key = pool_model_key(wl.league, wl.item_group, search_id)
    active_cache = _get_active_cache(request.app)
    cache_map = active_cache.get(search_id)
    if cache_map is None:
        if hasattr(repo, "get_pool_active_listings") and shared and wl.item_group:
            loaded = repo.get_pool_active_listings(wl.league, wl.item_group, search_id=search_id, instant_buyout_only=wl.instant_buyout_only, include_raw=False)
        else:
            loaded = repo.get_active_listings(search_id, instant_buyout_only=wl.instant_buyout_only, include_raw=False)
        cache_map = {row["listing_id"]: row for row in loaded}
        active_cache[search_id] = cache_map
    else:
        _prune_stale_cache(cache_map)

    last_alert_ts_map = _get_last_watchlist_alert_ts(request.app)
    cooldown_sec = max(0, int(wl.config.alert_cooldown_sec))
    incoming_ids = [ext.listing_id for _, ext in extracted_items]
    last_alerted_map = repo.get_last_alerted_prices(search_id, incoming_ids)
    if shared and wl.item_group and hasattr(repo, "get_pool_last_alerted_prices"):
        for lid, pval in repo.get_pool_last_alerted_prices(wl.league, wl.item_group, incoming_ids).items():
            if lid not in last_alerted_map or pval < last_alerted_map[lid]:
                last_alerted_map[lid] = pval

    active_list = list(cache_map.values())
    now_iso = _utc_now_iso()
    rune_valuer = getattr(request.app.state, "rune_valuer", None)
    results: list[ScoredHit] = []
    listing_rows: list[dict[str, Any]] = []
    event_records: list[tuple[ScoredHit, float | None, str | None, bool]] = []

    for entry, ext in extracted_items:
        ig, disp = compute_item_group(ext.item_name, ext.base_type, ext.rarity, ext.identified, search_id)
        price_exalt, fx_status = fx.normalize(req.league, ext.price_amount, ext.price_currency)
        sock_val, net_px = apply_listing_rune_prices(ext, rune_valuer, req.league, price_exalt)
        listed_raw = _format_listed_raw(ext.price_amount, ext.price_currency)
        ext_dump = ext.model_dump()

        hit = _score_with_optional_rune_valuer(
            scorer, search_id, m_key, ext, price_exalt, listed_raw, fx_status, wl.config,
            active_list, wl.instant_buyout_only, rune_valuer, wl.league,
        )
        hit.source = req.source
        hit.account_name = ext.account_name
        populate_hit_urls(
            hit, req.search_url, req.league, listing_feats=ext_dump,
            price_amount=ext.price_amount, price_currency=ext.price_currency,
        )

        last_alerted = last_alerted_map.get(hit.listing_id)
        now_mono = time.monotonic()
        last_wl_alert = last_alert_ts_map.get(search_id)
        cooldown_ok = cooldown_sec <= 0 or last_wl_alert is None or (now_mono - last_wl_alert) >= cooldown_sec
        should_alert = (
            not wl.config.muted
            and cooldown_ok
            and (req.source == "live" or wl.config.alert_on_passive)
            and hit.tier >= 1
            and hit.fx_status == "ok"
            and hit.listed_exalt is not None
            and (last_alerted is None or hit.listed_exalt <= last_alerted * 0.95)
        )
        hit.alert_dispatched = False
        if should_alert:
            hit.alert_dispatched = bool(await alerts.dispatch(hit, search_url=req.search_url))
            if hit.alert_dispatched:
                last_alerted_map[hit.listing_id] = hit.listed_exalt
                last_alert_ts_map[search_id] = now_mono

        listing_rows.append({
            "listing_id": ext.listing_id, "league": wl.league, "item_name": disp, "item_group": ig,
            "indexed_at": ext.indexed_at, "last_seen_at": now_iso, "price_amount": ext.price_amount,
            "price_currency": ext.price_currency, "price_exalt": price_exalt, "fx_status": fx_status,
            "socketed_value_exalt": sock_val, "net_price_exalt": net_px,
            "has_buyout_fee": ext.has_buyout_fee, "source": req.source, "features": ext_dump, "raw": entry,
        })
        event_records.append((hit, ext.price_amount, ext.price_currency, hit.alert_dispatched))
        results.append(hit)

    if extracted_items:
        repo.upsert_listings(search_id, listing_rows)
        if hasattr(repo, "link_lifecycle_signals"):
            repo.link_lifecycle_signals(search_id, now_iso)
        repo.save_live_events(event_records)
        repo.update_watchlist_listing_count(search_id, repo.count_listings(search_id))

        sib_maps = [cache_map]
        if shared and wl.item_group and hasattr(repo, "get_sibling_search_ids"):
            sib_maps.extend(
                active_cache[sid] for sid in repo.get_sibling_search_ids(wl.league, wl.item_group)
                if sid != search_id and sid in active_cache
            )
        for row in listing_rows:
            lid = row["listing_id"]
            eligible = row["fx_status"] == "ok" and row["price_exalt"] is not None and (not wl.instant_buyout_only or bool(row["has_buyout_fee"]))
            if eligible:
                prev = cache_map.get(lid)
                entry_obj = _cache_entry(row, search_id, prev["first_seen_at"] if prev is not None else now_iso, now_iso)
                for cm in sib_maps:
                    cm[lid] = entry_obj
            else:
                for cm in sib_maps:
                    cm.pop(lid, None)
        for hit in results:
            sse_bus.publish("live_hit", hit.model_dump())

    return LiveHitResponse(results=results)


@router.post("/listings/passive-ingest", response_model=PassiveIngestResponse)
async def passive_ingest(req: PassiveIngestRequest, request: Request) -> PassiveIngestResponse:
    """Silently harvest unique listings from normal browsing without firing alerts."""
    repo = request.app.state.repo
    fx = request.app.state.fx
    extractor = request.app.state.extractor
    scorer = request.app.state.scorer
    sse_bus: SSEEventBus = request.app.state.sse_bus
    if not req.items:
        return PassiveIngestResponse(harvested=0)

    now_iso = _utc_now_iso()
    rune_valuer = getattr(request.app.state, "rune_valuer", None)
    harvested_rows: list[dict[str, Any]] = []
    for entry, ext in _extract_valid_deduped(extractor, req.items):
        ig, disp = compute_item_group(ext.item_name, ext.base_type, ext.rarity, ext.identified, req.search_id)
        if not is_shared_item_group(ig):
            continue
        price_exalt, fx_status = fx.normalize(req.league, ext.price_amount, ext.price_currency)
        sock_val, net_px = apply_listing_rune_prices(ext, rune_valuer, req.league, price_exalt)
        harvested_rows.append({
            "listing_id": ext.listing_id, "league": req.league, "item_name": disp, "item_group": ig,
            "indexed_at": ext.indexed_at, "last_seen_at": now_iso, "price_amount": ext.price_amount,
            "price_currency": ext.price_currency, "price_exalt": price_exalt, "fx_status": fx_status,
            "socketed_value_exalt": sock_val, "net_price_exalt": net_px,
            "has_buyout_fee": ext.has_buyout_fee, "source": "passive", "features": ext.model_dump(), "raw": entry,
        })
    if not harvested_rows:
        return PassiveIngestResponse(harvested=0)

    primary_group, primary_name = _dominant_item_group(harvested_rows, req.search_id)
    if not primary_group or not is_shared_item_group(primary_group):
        return PassiveIngestResponse(harvested=0)

    wl = repo.get_watchlist(req.search_id)
    if wl is None:
        wl = repo.upsert_watchlist(
            search_id=req.search_id, label=f"{primary_name or req.search_id} (Passive)",
            league=req.league, search_url=req.search_url, instant_buyout_only=True,
            item_name=primary_name, item_group=primary_group,
        )
    elif not wl.item_group:
        repo.update_watchlist_item_group(req.search_id, primary_name, primary_group)

    group_rows = [r for r in harvested_rows if r["item_group"] == primary_group]
    ingested = repo.upsert_listings(req.search_id, group_rows)
    if hasattr(repo, "link_lifecycle_signals"):
        repo.link_lifecycle_signals(req.search_id, now_iso)
    repo.update_watchlist_listing_count(req.search_id, repo.count_listings(req.search_id))

    active_cache = _get_active_cache(request.app)
    sib_ids = repo.get_sibling_search_ids(req.league, primary_group)
    for r in group_rows:
        if r["fx_status"] == "ok" and r["price_exalt"] is not None and (not wl.instant_buyout_only or bool(r["has_buyout_fee"])):
            entry_obj = _cache_entry(r, req.search_id, now_iso, now_iso)
            for sid in sib_ids:
                if sid in active_cache:
                    active_cache[sid][r["listing_id"]] = entry_obj

    peer_wl = repo.find_pool_watchlist(req.league, primary_group)
    pool_count = (peer_wl.pool_listing_count or peer_wl.listing_count) if peer_wl is not None else ingested
    auto_trained = False
    model_mode = peer_wl.model_mode if peer_wl is not None else None

    if pool_count >= 20 and (peer_wl is None or peer_wl.model_mode != "dual"):
        training_listings = repo.get_pool_training_listings(
            req.league, primary_group, instant_buyout_only=wl.instant_buyout_only, include_raw=False
        )
        m_key = pool_model_key(req.league, primary_group, req.search_id)
        diagnostics = await asyncio.to_thread(
            _call_scorer_train, scorer, req.search_id, m_key,
            training_listings, wl.config, wl.instant_buyout_only,
        )
        repo.save_model_snapshot(req.search_id, diagnostics)
        for sid in sib_ids:
            if sid != req.search_id:
                repo.save_model_snapshot(sid, diagnostics)
        repo.update_watchlist_bootstrap_stats(
            req.search_id, last_bootstrapped_at=diagnostics.trained_at,
            listing_count=repo.count_listings(req.search_id),
        )
        auto_trained = True
        model_mode = diagnostics.mode
        sse_bus.publish(
            "bootstrap_done",
            BootstrapResponse(
                search_id=req.search_id, ingested=ingested,
                quarantined=sum(1 for r in group_rows if r["fx_status"] == "quarantined"),
                model_mode=diagnostics.mode, cv_mdape=diagnostics.cv_mdape,
            ).model_dump(),
        )
    return PassiveIngestResponse(
        harvested=ingested, item_name=primary_name, item_group=primary_group,
        pool_listing_count=pool_count, auto_trained=auto_trained, model_mode=model_mode,
    )


@router.get("/events", response_model=list[ScoredHit])
async def list_events(
    request: Request,
    search_id: str | None = Query(default=None),
    item_name: str | None = Query(default=None),
    league: str | None = Query(default=None),
    min_tier: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=1000),
) -> list[ScoredHit]:
    repo = request.app.state.repo
    hits = repo.list_events(
        search_id=search_id or None,
        item_name=item_name or None,
        league=league,
        min_tier=min_tier,
        limit=limit,
    )
    need_backfill = [h for h in hits if not h.account_name or not h.direct_trade_url or not h.broad_seller_url]
    if need_backfill:
        wl_map = {w.search_id: w for w in repo.list_watchlists()}
        feats_map = repo.lookup_listing_features_map([(h.search_id, h.listing_id) for h in need_backfill])
        for h in need_backfill:
            wl = wl_map.get(h.search_id)
            if wl is None:
                continue
            lfeats = feats_map.get((h.search_id, h.listing_id))
            had_account = bool(h.account_name)
            if not h.account_name and lfeats and lfeats.get("account_name"):
                h.account_name = str(lfeats["account_name"])
            if not h.direct_trade_url or not h.broad_seller_url or (not had_account and h.account_name):
                p_amt, p_cur = _parse_listed_raw(h.listed_raw)
                populate_hit_urls(
                    h, wl.search_url, wl.league, listing_feats=lfeats,
                    price_amount=p_amt, price_currency=p_cur,
                )
    return hits


@router.get("/events/stream")
async def stream_events(request: Request) -> StreamingResponse:
    sse_bus: SSEEventBus = request.app.state.sse_bus
    queue = sse_bus.subscribe()

    async def event_generator():
        try:
            yield ": keepalive\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"event: {msg['event']}\ndata: {json.dumps(msg['data'])}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            sse_bus.unsubscribe(queue)

    return StreamingResponse(
        event_generator(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )
