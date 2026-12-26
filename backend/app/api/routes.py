"""Thin FastAPI router aggregator for poe2-floorwatch."""

from __future__ import annotations

from fastapi import APIRouter

from app.api.common import SSEEventBus
from app.api.events_api import router as events_router
from app.api.market_api import router as market_router
from app.api.sold_api import router as sold_router
from app.api.suggestions_api import router as suggestions_router
from app.api.system_api import router as system_router
from app.api.watchlists_api import router as watchlists_router

router = APIRouter(prefix="/api")
router.include_router(system_router)
router.include_router(watchlists_router)
router.include_router(sold_router)
router.include_router(events_router)
router.include_router(market_router)
router.include_router(suggestions_router)

__all__ = ["SSEEventBus", "router"]
