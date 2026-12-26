"""System health, maintenance, FX, and alert-control endpoints."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query, Request

from app.api.common import SSEEventBus
from app.logging_bus import LogBus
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
    return {"pruned": request.app.state.repo.prune_old_events(max_age_days=days)}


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
    snapshot = await fx.refresh_if_stale(league=req.league if req else None, force=True)
    sse_bus.publish("fx_updated", snapshot.model_dump())
    return snapshot


@router.post("/alerts/test", response_model=AlertTestResponse)
async def test_alert(req: AlertTestRequest, request: Request) -> AlertTestResponse:
    return await request.app.state.alerts.test_alert(req.tier)


@router.post("/alerts/mute", response_model=MuteResponse)
async def set_mute(req: MuteRequest, request: Request) -> MuteResponse:
    alerts = request.app.state.alerts
    alerts.set_muted(req.muted)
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
    limit: int = Query(default=200),
) -> LogsResponse:
    clamped = max(1, min(int(limit), 500))
    entries = _get_log_bus(request).list_entries(level=level, scope=scope, limit=clamped)
    sse_bus = getattr(request.app.state, "sse_bus", None)
    sub_count = int(getattr(sse_bus, "subscriber_count", 0)) if sse_bus is not None else 0
    return LogsResponse(entries=entries, total=len(entries), sse_subscribers=sub_count)


@router.delete("/logs")
async def delete_logs(request: Request) -> dict[str, int]:
    return {"deleted": _get_log_bus(request).clear()}
