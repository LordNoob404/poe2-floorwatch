"""System health, maintenance, FX, and alert-control endpoints."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from app.api.common import SSEEventBus
from app.api.fx_sync import handle_fx_update
from app.logging_bus import LogBus, build_debug_bundle
from app.schemas import (
    AlertTestRequest,
    AlertTestResponse,
    FXRefreshRequest,
    FXSnapshot,
    HealthResponse,
    LogBatchRequest,
    LogsResponse,
    MuteRequest,
    MuteResponse,
)

router = APIRouter()


def _get_log_bus(request: Request) -> LogBus:
    log_bus = getattr(request.app.state, "log_bus", None)
    if log_bus is None:
        log_bus = LogBus(
            repo=getattr(request.app.state, "repo", None),
            sse_bus=getattr(request.app.state, "sse_bus", None),
        )
        request.app.state.log_bus = log_bus
    return log_bus


@router.get("/health", response_model=HealthResponse)
async def health(request: Request) -> HealthResponse:
    repo = request.app.state.repo
    fx = request.app.state.fx
    return HealthResponse(
        status="ok",
        fx_stale=fx.is_stale(),
        watchlists=len(repo.list_watchlists()),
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
    repo = request.app.state.repo
    pruned = int(repo.prune_old_events(max_age_days=days))
    snapshots_pruned = int(repo.prune_model_snapshots(5)) if hasattr(repo, "prune_model_snapshots") else 0
    scorer = getattr(request.app.state, "scorer", None)
    models_dir = getattr(scorer, "models_dir", None)
    artifacts_removed = (
        int(repo.gc_orphan_artifacts(models_dir))
        if models_dir is not None and hasattr(repo, "gc_orphan_artifacts")
        else 0
    )
    return {
        "pruned": pruned,
        "snapshots_pruned": snapshots_pruned,
        "artifacts_removed": artifacts_removed,
    }


@router.get("/fx", response_model=FXSnapshot)
async def get_fx(request: Request, league: str | None = Query(default=None)) -> FXSnapshot:
    return request.app.state.fx.get_snapshot(league=league or None)


@router.post("/fx/refresh", response_model=FXSnapshot)
async def refresh_fx(
    request: Request,
    req: FXRefreshRequest | None = Body(default=None),
) -> FXSnapshot:
    fx = request.app.state.fx
    sse_bus: SSEEventBus = request.app.state.sse_bus
    req_league = req.league if req else None
    old_snap = fx.get_snapshot(league=req_league or None) if hasattr(fx, "get_snapshot") else None
    old_rates = dict(old_snap.rates) if old_snap and getattr(old_snap, "rates", None) else {}
    old_lg = (getattr(old_snap, "league", "") or "").strip().lower() if old_snap else ""
    snapshot = await fx.refresh_if_stale(league=req_league, force=True)
    sse_bus.publish("fx_updated", snapshot.model_dump())
    if old_rates and old_lg == (getattr(snapshot, "league", "") or "").strip().lower():
        await handle_fx_update(request.app, snapshot.league, old_rates, snapshot.rates, stale=bool(snapshot.stale))
    return snapshot


@router.post("/alerts/test", response_model=AlertTestResponse)
async def test_alert(req: AlertTestRequest, request: Request) -> AlertTestResponse:
    return await request.app.state.alerts.test_alert(req.tier)


@router.post("/alerts/mute", response_model=MuteResponse)
async def set_mute(req: MuteRequest, request: Request) -> MuteResponse:
    alerts = request.app.state.alerts
    alerts.set_muted(req.muted)
    repo = getattr(request.app.state, "repo", None)
    if repo is not None and hasattr(repo, "set_setting"):
        repo.set_setting("alerts.muted", bool(req.muted))
    return MuteResponse(muted=alerts.is_muted())


@router.get("/alerts/status", response_model=MuteResponse)
async def get_mute_status(request: Request) -> MuteResponse:
    return MuteResponse(muted=request.app.state.alerts.is_muted())


@router.post("/logs")
async def post_logs(req: LogBatchRequest, request: Request) -> dict[str, int]:
    accepted = _get_log_bus(request).record_many(req.entries)
    return {"accepted": len(accepted)}


@router.get("/logs", response_model=LogsResponse)
async def get_logs(
    request: Request,
    level: str | None = Query(default=None),
    scope: str | None = Query(default=None),
    q: str | None = Query(default=None),
    since: str | None = Query(default=None),
    limit: int = Query(default=200),
) -> LogsResponse:
    clamped = max(1, min(int(limit), 500))
    entries = _get_log_bus(request).list_entries(
        level=level,
        scope=scope,
        limit=clamped,
        q=q,
        since=since,
    )
    sse_bus = getattr(request.app.state, "sse_bus", None)
    sub_count = int(getattr(sse_bus, "subscriber_count", 0)) if sse_bus is not None else 0
    return LogsResponse(entries=entries, total=len(entries), sse_subscribers=sub_count)


@router.get("/logs/export")
async def export_logs_bundle(
    request: Request,
    limit: int = Query(default=200),
) -> JSONResponse:
    clamped = max(1, min(int(limit), 500))
    bundle = build_debug_bundle(
        repo=getattr(request.app.state, "repo", None),
        fx=getattr(request.app.state, "fx", None),
        log_bus=_get_log_bus(request),
        limit=clamped,
    )
    return JSONResponse(
        content=bundle,
        headers={"Content-Disposition": 'attachment; filename="floorwatch-diagnostics.json"'},
    )


@router.get("/diagnostics/precision")
async def get_precision_scorecard(
    request: Request,
    days: int = Query(default=7, ge=1, le=90),
    league: str | None = Query(default=None),
) -> dict[str, Any]:
    repo = request.app.state.repo
    if hasattr(repo, "get_alert_precision_scorecard"):
        return repo.get_alert_precision_scorecard(window_days=days, league=league or None)
    return {
        "window_days": days,
        "league": league or None,
        "total_evaluated": 0,
        "tiers": [],
        "alerted_summary": {},
        "note": "Precision scorecard unavailable.",
    }


@router.delete("/logs")
async def delete_logs(request: Request) -> dict[str, int]:
    return {"deleted": _get_log_bus(request).clear()}
