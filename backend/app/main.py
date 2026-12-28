"""FastAPI application factory and wiring for poe2-floorwatch."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.alerts.dispatcher import AlertDispatcher
from app.api.fx_sync import handle_fx_update
from app.api.model_lifecycle_api import router as model_lifecycle_router
from app.api.routes import SSEEventBus, router as api_router
from app.db.database import DEFAULT_DB_PATH, init_db
from app.db.maintenance import migrate_multi_base_unique_groups
from app.db.repository import Repository
from app.features.extractor import PoE2FeatureExtractor
from app.fx.service import FXService
from app.logging_bus import LogBus, PythonLogHandler
from app.market.service import MarketService
from app.ml.scorer import FloorScorer

logger = logging.getLogger("floorwatch.main")

STATIC_DIR = Path(__file__).resolve().parent / "static"
DEFAULT_MODELS_DIR = Path(__file__).resolve().parents[1] / "data" / "models"


def create_app(
    db_path: Path | str | None = None,
    models_dir: Path | str | None = None,
    fx_service: FXService | Any | None = None,
    alert_dispatcher: AlertDispatcher | Any | None = None,
    extractor: PoE2FeatureExtractor | Any | None = None,
    scorer: FloorScorer | Any | None = None,
    enable_startup_fx_refresh: bool = True,
) -> FastAPI:
    resolved_db = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    resolved_models = (
        Path(models_dir)
        if models_dir is not None
        else (resolved_db.parent / "models" if db_path is not None else DEFAULT_MODELS_DIR)
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        init_db(resolved_db)
        resolved_models.mkdir(parents=True, exist_ok=True)

        repo = Repository(resolved_db)
        fx = fx_service if fx_service is not None else FXService(repo=repo)
        market = MarketService(repo=repo)
        feat_extractor = (
            extractor
            if extractor is not None
            else PoE2FeatureExtractor(stat_label_lookup=market.ggg_static.get_stat_label)
        )
        floor_scorer = (
            scorer
            if scorer is not None
            else FloorScorer(models_dir=resolved_models, rune_valuer=market.value_runes, prior_lookup=market)
        )
        if alert_dispatcher is not None:
            alerts = alert_dispatcher
        else:
            persisted_muted = bool(repo.get_setting("alerts.muted", False))
            env_webhook = os.getenv("DISCORD_WEBHOOK_URL")
            resolved_webhook: str | None = None
            if env_webhook and env_webhook.strip():
                resolved_webhook = env_webhook.strip()
            else:
                persisted_webhook = repo.get_setting("alerts.discord_webhook_url", None)
                if isinstance(persisted_webhook, str) and persisted_webhook.strip():
                    resolved_webhook = persisted_webhook.strip()
            alerts = AlertDispatcher(webhook_url=resolved_webhook, muted=persisted_muted)
        sse_bus = SSEEventBus()
        log_bus = LogBus(repo=repo, sse_bus=sse_bus)
        log_handler = PythonLogHandler(log_bus)
        watched_loggers = (logging.getLogger("floorwatch"), logging.getLogger("app"))
        prev_levels: list[tuple[logging.Logger, int]] = []
        for wl_logger in watched_loggers:
            wl_logger.addHandler(log_handler)
            if wl_logger.getEffectiveLevel() > logging.INFO:
                prev_levels.append((wl_logger, wl_logger.level))
                wl_logger.setLevel(logging.INFO)

        app.state.repo = repo
        app.state.fx = fx
        app.state.extractor = feat_extractor
        app.state.scorer = floor_scorer
        app.state.alerts = alerts
        app.state.market = market
        app.state.rune_valuer = market.value_runes
        app.state.sse_bus = sse_bus
        app.state.log_bus = log_bus
        app.state.active_cache = {}
        app.state.bg_tasks = set()
        app.state.fx_refresh_tasks = {}
        app.state.fx_retrain_last_ts = {}
        app.state.last_watchlist_alert_ts = {}

        try:
            with repo._lock, repo._tx() as conn:
                mig = migrate_multi_base_unique_groups(conn)
            if any(mig.values()):
                logger.info("Migrated multi-base unique groups: %s", mig)
        except Exception as exc:  # pragma: no cover - defensive guard
            logger.warning("Startup multi-base unique migration skipped: %s", exc)
        try:
            repo.prune_old_events(30)
        except Exception as exc:  # pragma: no cover - defensive guard
            logger.warning("Startup event prune skipped: %s", exc)
        try:
            repo.prune_model_snapshots(5)
        except Exception as exc:  # pragma: no cover - defensive guard
            logger.warning("Startup snapshot prune skipped: %s", exc)
        try:
            repo.gc_orphan_artifacts(resolved_models)
        except Exception as exc:  # pragma: no cover - defensive guard
            logger.warning("Startup orphan artifact GC skipped: %s", exc)

        refresh_task: asyncio.Task[Any] | None = None
        if enable_startup_fx_refresh:
            async def _fx_refresh_loop() -> None:
                interval_sec = max(300.0, float(getattr(fx, "ttl_hours", 4.0)) * 1800.0)
                while True:
                    try:
                        target_lg = repo.get_any_fx_league()
                        if not target_lg:
                            wls = repo.list_watchlists()
                            target_lg = wls[0].league if wls else None
                        old_snap = fx.get_snapshot(target_lg) if hasattr(fx, "get_snapshot") else None
                        old_rates = dict(old_snap.rates) if old_snap and getattr(old_snap, "rates", None) else {}
                        old_lg = (getattr(old_snap, "league", "") or "").strip().lower() if old_snap else ""
                        snap = await (fx.refresh_if_stale(target_lg) if target_lg else fx.refresh_if_stale())
                        sse_bus.publish("fx_updated", snap.model_dump())
                        if old_rates and old_lg == (getattr(snap, "league", "") or "").strip().lower():
                            await handle_fx_update(app, snap.league, old_rates, snap.rates, stale=bool(snap.stale))
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # pragma: no cover - defensive guard
                        logger.warning("Periodic FX refresh skipped: %s", exc)
                    await asyncio.sleep(interval_sec)

            refresh_task = asyncio.create_task(_fx_refresh_loop())

            async def _startup_market_refresh() -> None:
                try:
                    target = repo.get_any_fx_league()
                    if not target:
                        wls = repo.list_watchlists()
                        target = wls[0].league if wls else None
                    if target:
                        await market.refresh_market_data(target, force=False)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # pragma: no cover - defensive guard
                    logger.warning("Startup market refresh skipped: %s", exc)

            market_task = asyncio.create_task(_startup_market_refresh())
            app.state.bg_tasks.add(market_task)
            market_task.add_done_callback(app.state.bg_tasks.discard)

        try:
            yield
        finally:
            if refresh_task is not None and not refresh_task.done():
                refresh_task.cancel()
                try:
                    await refresh_task
                except asyncio.CancelledError:
                    pass

            pending_bg = list(app.state.bg_tasks)
            for task in pending_bg:
                if not task.done():
                    task.cancel()
            if pending_bg:
                await asyncio.gather(*pending_bg, return_exceptions=True)
            app.state.bg_tasks.clear()
            app.state.fx_refresh_tasks.clear()

            if hasattr(alerts, "aclose"):
                await alerts.aclose()

            for wl_logger in watched_loggers:
                wl_logger.removeHandler(log_handler)
            for wl_logger, prev_level in prev_levels:
                wl_logger.setLevel(prev_level)

            repo.close()

    app = FastAPI(
        title="PoE2 FloorWatch",
        version="1.0.0",
        description="Local Instant Buyout pricing, anomaly scoring, and alert engine.",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://127.0.0.1:8787",
            "http://localhost:8787",
        ],
        allow_origin_regex=r"^moz-extension://[0-9a-zA-Z\-]+$",
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "Accept"],
    )

    @app.middleware("http")
    async def no_cache_static(request: Request, call_next: Any) -> Any:
        response = await call_next(request)
        path = request.url.path
        if path == "/" or path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
            response.headers["Pragma"] = "no-cache"
        return response

    app.include_router(api_router)
    app.include_router(model_lifecycle_router)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(str(STATIC_DIR / "index.html"))

    return app


app = create_app()
