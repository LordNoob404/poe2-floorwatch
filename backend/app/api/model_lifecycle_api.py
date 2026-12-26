"""FastAPI endpoints for champion-vs-challenger model lifecycle management."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from app.api.common import _watchlist_not_found_exc
from app.features.corruption import pool_model_key
from app.ml.champion import force_promote_challenger, get_lifecycle_status, rollback_model
from app.ml.quantile_model import DEFAULT_MODELS_DIR

router = APIRouter()


def _resolve_model_key(request: Request, search_id: str) -> str:
    repo = request.app.state.repo
    wl = repo.get_watchlist(search_id)
    if wl is None:
        raise _watchlist_not_found_exc(search_id)
    return pool_model_key(wl.league, wl.item_group, search_id)


def _resolve_models_dir(request: Request) -> Path:
    scorer = getattr(request.app.state, "scorer", None)
    models_dir = getattr(scorer, "models_dir", None)
    return Path(models_dir) if models_dir is not None else DEFAULT_MODELS_DIR


def _invalidate_scorer_cache(scorer: Any, model_key: str) -> None:
    if scorer is None:
        return
    if hasattr(scorer, "invalidate_bundle"):
        scorer.invalidate_bundle(model_key)
    elif hasattr(scorer, "evict"):
        scorer.evict(model_key)


@router.get("/api/watchlists/{search_id}/model-lifecycle")
async def get_model_lifecycle(search_id: str, request: Request) -> dict[str, Any]:
    """Return champion, previous backup, pending challenger, and history for a watchlist."""
    model_key = _resolve_model_key(request, search_id)
    models_dir = _resolve_models_dir(request)
    return get_lifecycle_status(models_dir, model_key)


@router.post("/api/watchlists/{search_id}/model/rollback")
async def rollback_watchlist_model(search_id: str, request: Request) -> dict[str, Any]:
    """Roll back the active model to the previous champion backup (`*.prev.pkl`)."""
    model_key = _resolve_model_key(request, search_id)
    models_dir = _resolve_models_dir(request)
    try:
        result = rollback_model(models_dir, model_key)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "no_previous_model",
                "search_id": search_id,
                "model_key": model_key,
                "message": str(exc),
            },
        ) from exc
    _invalidate_scorer_cache(getattr(request.app.state, "scorer", None), model_key)
    return {**result, **get_lifecycle_status(models_dir, model_key)}


@router.post("/api/watchlists/{search_id}/model/promote")
async def promote_watchlist_challenger(search_id: str, request: Request) -> dict[str, Any]:
    """Force-promote a pending/rejected challenger model (`*.challenger.pkl`) to active."""
    model_key = _resolve_model_key(request, search_id)
    models_dir = _resolve_models_dir(request)
    try:
        result = force_promote_challenger(models_dir, model_key)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "no_challenger_model",
                "search_id": search_id,
                "model_key": model_key,
                "message": str(exc),
            },
        ) from exc
    _invalidate_scorer_cache(getattr(request.app.state, "scorer", None), model_key)
    return {**result, **get_lifecycle_status(models_dir, model_key)}
