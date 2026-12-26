"""FastAPI routes and SSE pub/sub event bus for poe2-floorwatch."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.schemas import (
    AlertTestRequest,
    AlertTestResponse,
    BootstrapRequest,
    BootstrapResponse,
    DeleteWatchlistResponse,
    FXRefreshRequest,
    FXSnapshot,
    HealthResponse,
    LiveHitRequest,
    LiveHitResponse,
    MuteRequest,
    MuteResponse,
    RetrainResponse,
    ScoredHit,
    SimulateRequest,
    SimulateResponse,
    WatchlistConfigPatch,
    WatchlistSummary,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _format_listed_raw(amount: float | None, currency: str | None) -> str:
    if amount is None or not currency:
        return "unpriced"
    if float(amount).is_integer():
        return f"{int(amount)} {currency}"
    return f"{amount:g} {currency}"


def _get_active_cache(app: Any) -> dict[str, dict[str, dict[str, Any]]]:
    cache = getattr(app.state, "active_cache", None)
    if cache is None:
        cache = {}
        app.state.active_cache = cache
    return cache


def _get_last_watchlist_alert_ts(app: Any) -> dict[str, float]:
    ts_map = getattr(app.state, "last_watchlist_alert_ts", None)
    if ts_map is None:
        ts_map = {}
        app.state.last_watchlist_alert_ts = ts_map
    return ts_map


def _parse_utc_iso(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _prune_stale_cache(
    cache_map: dict[str, dict[str, Any]],
    max_age_hours: float = 336.0,
) -> int:
    if not cache_map:
        return 0
    now_dt = datetime.now(timezone.utc)
    stale_ids: list[str] = []
    for lid, row in cache_map.items():
        ts = _parse_utc_iso(row.get("indexed_at"))
        if ts is not None and (now_dt - ts).total_seconds() / 3600.0 > max_age_hours:
            stale_ids.append(lid)
    for lid in stale_ids:
        cache_map.pop(lid, None)
    return len(stale_ids)


def _watchlist_not_found_exc(search_id: str) -> HTTPException:
    return HTTPException(
        status_code=404,
        detail={
            "code": "watchlist_not_found",
            "search_id": search_id,
            "message": f"Watchlist '{search_id}' not bootstrapped yet",
        },
    )


def _renormalize_stored_listings(repo: Any, fx: Any, search_id: str, league: str, skip_ids: set[str] | None = None) -> None:
    skip = skip_ids or set()
    renorm_rows = repo.get_listings_for_renorm(search_id)
    fx_updates: list[tuple[float | None, str, str]] = []
    for stored in renorm_rows:
        lid = stored["listing_id"]
        if lid in skip:
            continue
        new_price_exalt, new_fx_status = fx.normalize(
            league,
            stored["price_amount"],
            stored["price_currency"],
        )
        if new_fx_status != stored["fx_status"] or _price_differs(stored["price_exalt"], new_price_exalt):
            fx_updates.append((new_price_exalt, new_fx_status, lid))
    if fx_updates:
        repo.update_listing_fx_prices(search_id, fx_updates)


def _get_bg_tasks(app: Any) -> set[asyncio.Task[Any]]:
    tasks = getattr(app.state, "bg_tasks", None)
    if tasks is None:
        tasks = set()
        app.state.bg_tasks = tasks
    return tasks


def _get_fx_refresh_tasks(app: Any) -> dict[str, asyncio.Task[Any]]:
    tasks = getattr(app.state, "fx_refresh_tasks", None)
    if tasks is None:
        tasks = {}
        app.state.fx_refresh_tasks = tasks
    return tasks


def _price_differs(old_val: float | None, new_val: float | None) -> bool:
    if old_val is None and new_val is None:
        return False
    if old_val is None or new_val is None:
        return True
    return not math.isclose(float(old_val), float(new_val), rel_tol=1e-9, abs_tol=1e-9)


def _schedule_fx_refresh(app: Any, fx: Any, league: str) -> None:
    key = league.strip().lower()
    if not key:
        return
    fx_tasks = _get_fx_refresh_tasks(app)
    existing = fx_tasks.get(key)
    if existing is not None and not existing.done():
        return

    bg_tasks = _get_bg_tasks(app)

    async def _runner() -> None:
        try:
            await fx.refresh_if_stale(league)
        except Exception as exc:  # noqa: BLE001 - background guard
            logger.warning("Background FX refresh failed for league=%r: %s", league, exc)
        finally:
            if fx_tasks.get(key) is task:
                fx_tasks.pop(key, None)

    task = asyncio.create_task(_runner())
    fx_tasks[key] = task
    bg_tasks.add(task)
    task.add_done_callback(bg_tasks.discard)


class SSEEventBus:
    """In-process asyncio.Queue pub/sub bus for Server-Sent Events."""

    def __init__(self, max_queue_size: int = 256) -> None:
        self._max_queue_size = max_queue_size
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._max_queue_size)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    def publish(self, event_type: str, data: dict[str, Any]) -> None:
        message = {"event": event_type, "data": data}
        for queue in list(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                pass


@router.get("/health", response_model=HealthResponse)
async def health(request: Request) -> HealthResponse:
    repo = request.app.state.repo
    fx = request.app.state.fx
    watchlists = repo.list_watchlists()
    return HealthResponse(
        status="ok",
        fx_stale=fx.is_stale(),
        watchlists=len(watchlists),
    )


@router.post("/watchlists/bootstrap", response_model=BootstrapResponse)
async def bootstrap_watchlist(
    req: BootstrapRequest,
    request: Request,
) -> BootstrapResponse:
    repo = request.app.state.repo
    fx = request.app.state.fx
    extractor = request.app.state.extractor
    scorer = request.app.state.scorer
    sse_bus: SSEEventBus = request.app.state.sse_bus

    wl = repo.upsert_watchlist(
        search_id=req.search_id,
        label=req.label,
        league=req.league,
        search_url=req.search_url,
        instant_buyout_only=req.instant_buyout_only,
    )

    await fx.refresh_if_stale(req.league)

    now_iso = _utc_now_iso()
    rows: list[dict[str, Any]] = []
    quarantined = 0

    for entry in req.items:
        extracted = extractor.extract(entry)
        price_exalt, fx_status = fx.normalize(
            req.league,
            extracted.price_amount,
            extracted.price_currency,
        )
        if fx_status == "quarantined":
            quarantined += 1
        rows.append(
            {
                "listing_id": extracted.listing_id,
                "indexed_at": extracted.indexed_at,
                "last_seen_at": now_iso,
                "price_amount": extracted.price_amount,
                "price_currency": extracted.price_currency,
                "price_exalt": price_exalt,
                "fx_status": fx_status,
                "has_buyout_fee": extracted.has_buyout_fee,
                "source": "bootstrap",
                "features": extracted.model_dump(),
                "raw": entry,
            }
        )

    ingested = repo.upsert_listings(req.search_id, rows)

    # Re-normalize previously stored DB listings against current FX so multi-week drift doesn't skew training.
    just_ingested_ids = {r["listing_id"] for r in rows}
    _renormalize_stored_listings(repo, fx, req.search_id, req.league, skip_ids=just_ingested_ids)

    # Disappearance / estimated_sold tracking when the extension uploads all_result_ids.
    if req.all_result_ids is not None and len(req.all_result_ids) > 0:
        present_ids = set(req.all_result_ids) | just_ingested_ids
        repo.mark_missing_listings_gone(req.search_id, present_ids, now_iso)

    training_listings = repo.get_training_listings(
        req.search_id,
        instant_buyout_only=req.instant_buyout_only,
        include_raw=False,
    )
    active_listings = repo.get_active_listings(
        req.search_id,
        instant_buyout_only=req.instant_buyout_only,
        include_raw=False,
    )
    diagnostics = await asyncio.to_thread(
        scorer.train,
        req.search_id,
        training_listings,
        wl.config,
        req.instant_buyout_only,
    )
    repo.save_model_snapshot(req.search_id, diagnostics)
    total_count = repo.count_listings(req.search_id)
    repo.update_watchlist_bootstrap_stats(
        req.search_id,
        last_bootstrapped_at=diagnostics.trained_at,
        listing_count=total_count,
    )

    active_cache = _get_active_cache(request.app)
    active_cache[req.search_id] = {row["listing_id"]: row for row in active_listings}

    response = BootstrapResponse(
        search_id=req.search_id,
        ingested=ingested,
        quarantined=quarantined,
        model_mode=diagnostics.mode,
        cv_mdape=diagnostics.cv_mdape,
    )
    sse_bus.publish("bootstrap_done", response.model_dump())
    return response


@router.post("/watchlists/{search_id}/live-hit", response_model=LiveHitResponse)
async def live_hit(
    search_id: str,
    req: LiveHitRequest,
    request: Request,
) -> LiveHitResponse:
    repo = request.app.state.repo
    fx = request.app.state.fx
    extractor = request.app.state.extractor
    scorer = request.app.state.scorer
    alerts = request.app.state.alerts
    sse_bus: SSEEventBus = request.app.state.sse_bus

    wl = repo.get_watchlist(search_id)
    if wl is None:
        raise _watchlist_not_found_exc(search_id)

    if fx.is_stale(req.league):
        _schedule_fx_refresh(request.app, fx, req.league)

    active_cache = _get_active_cache(request.app)
    cache_map = active_cache.get(search_id)
    if cache_map is None:
        loaded = repo.get_active_listings(
            search_id,
            instant_buyout_only=wl.instant_buyout_only,
            include_raw=False,
        )
        cache_map = {row["listing_id"]: row for row in loaded}
        active_cache[search_id] = cache_map
    else:
        _prune_stale_cache(cache_map)

    last_alert_ts_map = _get_last_watchlist_alert_ts(request.app)
    cooldown_sec = max(0, int(wl.config.alert_cooldown_sec))

    extracted_items = [(entry, extractor.extract(entry)) for entry in req.items]
    incoming_ids = [extracted.listing_id for _, extracted in extracted_items]
    last_alerted_map = repo.get_last_alerted_prices(search_id, incoming_ids)
    # Pass the exact persistent dicts so pareto._parsed_pareto attaches once and is reused.
    active_list = list(cache_map.values())

    now_iso = _utc_now_iso()
    results: list[ScoredHit] = []
    listing_rows: list[dict[str, Any]] = []
    event_records: list[tuple[ScoredHit, float | None, str | None, bool]] = []

    for entry, extracted in extracted_items:
        price_exalt, fx_status = fx.normalize(
            req.league,
            extracted.price_amount,
            extracted.price_currency,
        )
        listed_raw = _format_listed_raw(extracted.price_amount, extracted.price_currency)

        hit = scorer.score(
            search_id,
            extracted,
            price_exalt,
            listed_raw,
            fx_status,
            wl.config,
            active_list,
            instant_buyout_only=wl.instant_buyout_only,
        )
        hit.source = req.source

        last_alerted = last_alerted_map.get(hit.listing_id)
        now_mono = time.monotonic()
        last_wl_alert = last_alert_ts_map.get(search_id)
        cooldown_ok = (
            cooldown_sec <= 0
            or last_wl_alert is None
            or (now_mono - last_wl_alert) >= cooldown_sec
        )
        should_alert = (
            not wl.config.muted
            and cooldown_ok
            and (req.source == "live" or wl.config.alert_on_passive)
            and hit.tier >= 1
            and hit.fx_status == "ok"
            and hit.listed_exalt is not None
            and (last_alerted is None or hit.listed_exalt <= last_alerted * 0.95)
        )
        if should_alert:
            dispatched = await alerts.dispatch(hit, search_url=req.search_url)
            hit.alert_dispatched = bool(dispatched)
            if hit.alert_dispatched:
                last_alerted_map[hit.listing_id] = hit.listed_exalt
                last_alert_ts_map[search_id] = now_mono
        else:
            hit.alert_dispatched = False

        listing_rows.append(
            {
                "listing_id": extracted.listing_id,
                "indexed_at": extracted.indexed_at,
                "last_seen_at": now_iso,
                "price_amount": extracted.price_amount,
                "price_currency": extracted.price_currency,
                "price_exalt": price_exalt,
                "fx_status": fx_status,
                "has_buyout_fee": extracted.has_buyout_fee,
                "source": req.source,
                "features": extracted.model_dump(),
                "raw": entry,
            }
        )
        event_records.append(
            (hit, extracted.price_amount, extracted.price_currency, hit.alert_dispatched)
        )
        results.append(hit)

    if req.items:
        repo.upsert_listings(search_id, listing_rows)
        repo.save_live_events(event_records)
        repo.update_watchlist_listing_count(search_id, repo.count_listings(search_id))

        for row in listing_rows:
            lid = row["listing_id"]
            eligible = (
                row["fx_status"] == "ok"
                and row["price_exalt"] is not None
                and (not wl.instant_buyout_only or bool(row["has_buyout_fee"]))
            )
            if eligible:
                prev = cache_map.get(lid)
                cache_map[lid] = {
                    "listing_id": lid,
                    "search_id": search_id,
                    "indexed_at": row["indexed_at"],
                    "first_seen_at": prev["first_seen_at"] if prev is not None else now_iso,
                    "last_seen_at": now_iso,
                    "price_amount": row["price_amount"],
                    "price_currency": row["price_currency"],
                    "price_exalt": row["price_exalt"],
                    "fx_status": row["fx_status"],
                    "has_buyout_fee": bool(row["has_buyout_fee"]),
                    "source": row["source"],
                    "features": row["features"],
                    "raw": None,
                }
            else:
                cache_map.pop(lid, None)

        for hit in results:
            sse_bus.publish("live_hit", hit.model_dump())

    return LiveHitResponse(results=results)


@router.get("/watchlists", response_model=list[WatchlistSummary])
async def list_watchlists(request: Request) -> list[WatchlistSummary]:
    return request.app.state.repo.list_watchlists()


@router.patch("/watchlists/{search_id}/config", response_model=WatchlistSummary)
async def patch_watchlist_config(
    search_id: str,
    patch: WatchlistConfigPatch,
    request: Request,
) -> WatchlistSummary:
    updated = request.app.state.repo.update_watchlist_config(search_id, patch)
    if updated is None:
        raise _watchlist_not_found_exc(search_id)
    if patch.instant_buyout_only is not None:
        _get_active_cache(request.app).pop(search_id, None)
    return updated


@router.post("/watchlists/{search_id}/retrain", response_model=RetrainResponse)
async def retrain_watchlist(
    search_id: str,
    request: Request,
) -> RetrainResponse:
    repo = request.app.state.repo
    fx = request.app.state.fx
    scorer = request.app.state.scorer
    sse_bus: SSEEventBus = request.app.state.sse_bus

    wl = repo.get_watchlist(search_id)
    if wl is None:
        raise _watchlist_not_found_exc(search_id)

    _renormalize_stored_listings(repo, fx, search_id, wl.league)

    training_listings = repo.get_training_listings(
        search_id,
        instant_buyout_only=wl.instant_buyout_only,
        include_raw=False,
    )
    diagnostics = await asyncio.to_thread(
        scorer.train,
        search_id,
        training_listings,
        wl.config,
        wl.instant_buyout_only,
    )
    repo.save_model_snapshot(search_id, diagnostics)
    total_count = repo.count_listings(search_id)
    repo.update_watchlist_bootstrap_stats(
        search_id,
        last_bootstrapped_at=diagnostics.trained_at,
        listing_count=total_count,
    )

    active_listings = repo.get_active_listings(
        search_id,
        instant_buyout_only=wl.instant_buyout_only,
        include_raw=False,
    )
    _get_active_cache(request.app)[search_id] = {row["listing_id"]: row for row in active_listings}

    sse_bus.publish(
        "bootstrap_done",
        BootstrapResponse(
            search_id=search_id,
            ingested=0,
            quarantined=0,
            model_mode=diagnostics.mode,
            cv_mdape=diagnostics.cv_mdape,
        ).model_dump(),
    )
    return RetrainResponse(
        search_id=search_id,
        sample_count=diagnostics.sample_count,
        model_mode=diagnostics.mode,
        cv_mdape=diagnostics.cv_mdape,
        cv_coverage=diagnostics.cv_coverage,
        cv_skill_score=diagnostics.cv_skill_score,
    )


@router.delete("/watchlists/{search_id}", response_model=DeleteWatchlistResponse)
async def delete_watchlist(
    search_id: str,
    request: Request,
) -> DeleteWatchlistResponse:
    repo = request.app.state.repo
    scorer = request.app.state.scorer

    if not repo.delete_watchlist(search_id):
        raise _watchlist_not_found_exc(search_id)

    _get_active_cache(request.app).pop(search_id, None)
    _get_last_watchlist_alert_ts(request.app).pop(search_id, None)
    if hasattr(scorer, "evict"):
        scorer.evict(search_id)

    return DeleteWatchlistResponse(deleted=True, search_id=search_id)


@router.post("/watchlists/{search_id}/simulate", response_model=SimulateResponse)
async def simulate_watchlist(
    search_id: str,
    req: SimulateRequest,
    request: Request,
) -> SimulateResponse:
    repo = request.app.state.repo
    wl = repo.get_watchlist(search_id)
    if wl is None:
        raise _watchlist_not_found_exc(search_id)

    events = repo.list_events(search_id=search_id, min_tier=0, limit=req.limit)
    t = req.tiers or wl.config.tiers
    min_savings = (
        req.min_savings_exalt if req.min_savings_exalt is not None else wl.config.min_savings_exalt
    )
    min_snr = (
        req.min_snr_sigma if req.min_snr_sigma is not None else wl.config.min_snr_sigma
    )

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
                roll_top is not None
                and roll_top <= t.t3_roll_top_pct
                and discount_pct >= t.t3_roll_discount_pct
                and abs_savings >= t.t3_roll_abs_savings_exalt
            )
            is_t2 = (
                discount_pct >= t.t2_discount_pct and abs_savings >= t.t2_abs_savings_exalt
            ) or (
                roll_top is not None
                and roll_top <= t.t2_roll_top_pct
                and discount_pct >= t.t2_roll_discount_pct
                and abs_savings >= t.t2_roll_abs_savings_exalt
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

            if (
                hit.mode == "dual"
                and min_snr > 0.0
                and hit.snr_sigma is not None
                and hit.snr_sigma < min_snr
                and hit.pareto_floor_exalt is None
                and sim_tier > 1
            ):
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


@router.post("/maintenance/prune")
async def prune_maintenance(
    request: Request,
    max_age_days: int = Query(default=30, ge=1, le=365),
    body: dict[str, Any] | None = Body(default=None),
) -> dict[str, int]:
    days = max_age_days
    if body and "max_age_days" in body and body["max_age_days"] is not None:
        try:
            days = int(body["max_age_days"])
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="max_age_days must be an integer") from exc
        if days < 1 or days > 365:
            raise HTTPException(status_code=422, detail="max_age_days must be between 1 and 365")
    pruned = request.app.state.repo.prune_old_events(max_age_days=days)
    return {"pruned": pruned}


@router.get("/events", response_model=list[ScoredHit])
async def list_events(
    request: Request,
    search_id: str | None = Query(default=None),
    min_tier: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=1000),
) -> list[ScoredHit]:
    return request.app.state.repo.list_events(
        search_id=search_id or None,
        min_tier=min_tier,
        limit=limit,
    )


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
                    payload = json.dumps(msg["data"])
                    yield f"event: {msg['event']}\ndata: {payload}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            sse_bus.unsubscribe(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/fx", response_model=FXSnapshot)
async def get_fx(
    request: Request,
    league: str | None = Query(default=None),
) -> FXSnapshot:
    return request.app.state.fx.get_snapshot(league=league or None)


@router.post("/fx/refresh", response_model=FXSnapshot)
async def refresh_fx(
    request: Request,
    req: FXRefreshRequest | None = Body(default=None),
) -> FXSnapshot:
    fx = request.app.state.fx
    sse_bus: SSEEventBus = request.app.state.sse_bus
    target_league = req.league if req else None
    snapshot = await fx.refresh_if_stale(league=target_league, force=True)
    sse_bus.publish("fx_updated", snapshot.model_dump())
    return snapshot


@router.post("/alerts/test", response_model=AlertTestResponse)
async def test_alert(
    req: AlertTestRequest,
    request: Request,
) -> AlertTestResponse:
    return await request.app.state.alerts.test_alert(req.tier)


@router.post("/alerts/mute", response_model=MuteResponse)
async def set_mute(
    req: MuteRequest,
    request: Request,
) -> MuteResponse:
    alerts = request.app.state.alerts
    alerts.set_muted(req.muted)
    return MuteResponse(muted=alerts.is_muted())


@router.get("/alerts/status", response_model=MuteResponse)
async def get_mute_status(request: Request) -> MuteResponse:
    return MuteResponse(muted=request.app.state.alerts.is_muted())
