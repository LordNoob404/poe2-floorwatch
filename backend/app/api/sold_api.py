"""Sold-lifecycle verification endpoints."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request

from app.api.common import (
    _get_active_cache,
    _price_differs,
    _utc_now_iso,
    _watchlist_not_found_exc,
)
from app.features.corruption import is_shared_item_group
from app.schemas import (
    VerifyCandidate,
    VerifyCandidatesResponse,
    VerifySoldRequest,
    VerifySoldResponse,
)

router = APIRouter()


@router.get("/watchlists/{search_id}/verify-candidates", response_model=VerifyCandidatesResponse)
async def get_verify_candidates(
    search_id: str,
    request: Request,
    limit: int = Query(default=40, ge=1, le=200),
) -> VerifyCandidatesResponse:
    """Return prioritized listing IDs to verify against the trade2 API."""
    repo = request.app.state.repo
    if repo.get_watchlist(search_id) is None:
        raise _watchlist_not_found_exc(search_id)
    rows = repo.get_verify_candidates(search_id, limit=limit)
    return VerifyCandidatesResponse(
        search_id=search_id,
        candidates=[VerifyCandidate.model_validate(r) for r in rows],
    )


@router.post("/watchlists/{search_id}/verify-sold", response_model=VerifySoldResponse)
async def verify_sold_listings(
    search_id: str,
    req: VerifySoldRequest,
    request: Request,
) -> VerifySoldResponse:
    """Apply live verification results, detect repricing, and invalidate active caches."""
    repo = request.app.state.repo
    fx = request.app.state.fx
    wl = repo.get_watchlist(search_id)
    if wl is None:
        raise _watchlist_not_found_exc(search_id)

    now_iso = _utc_now_iso()
    counts = repo.apply_verify_sold_results(
        search_id,
        [r.model_dump() for r in req.results],
        now_iso,
    )

    repriced_price_ids = {
        item.listing_id
        for item in req.results
        if item.status == "present"
        and (item.price_amount is not None or item.price_currency is not None)
    }
    if repriced_price_ids and fx is not None:
        await fx.refresh_if_stale(wl.league)
        target_sids = [search_id]
        if is_shared_item_group(wl.item_group) and wl.item_group:
            for sid in repo.get_sibling_search_ids(wl.league, wl.item_group):
                if sid not in target_sids:
                    target_sids.append(sid)
        any_fx_updated = False
        for sid in target_sids:
            fx_updates: list[tuple[float | None, str, str]] = []
            for stored in repo.get_listings_for_renorm(sid):
                lid = str(stored["listing_id"])
                if lid not in repriced_price_ids:
                    continue
                new_px, new_st = fx.normalize(wl.league, stored["price_amount"], stored["price_currency"])
                if new_st != stored["fx_status"] or _price_differs(stored["price_exalt"], new_px):
                    fx_updates.append((new_px, new_st, lid))
            if fx_updates:
                repo.update_listing_fx_prices(sid, fx_updates)
                any_fx_updated = True
        if any_fx_updated:
            counts["repriced"] += repo.detect_and_link_repriced(search_id, now_iso)

    active_cache = _get_active_cache(request.app)
    active_cache.pop(search_id, None)
    if is_shared_item_group(wl.item_group) and wl.item_group:
        for sid in repo.get_sibling_search_ids(wl.league, wl.item_group):
            active_cache.pop(sid, None)

    return VerifySoldResponse(search_id=search_id, **counts)


@router.get("/listings/{listing_id}/price-history")
async def get_listing_price_history(
    listing_id: str,
    request: Request,
    search_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """Return append-only chronological price history and drop summary for a listing."""
    repo = request.app.state.repo
    summary = repo.get_listing_price_history_summary(listing_id, search_id=search_id)
    return {
        "listing_id": summary["listing_id"],
        "history": summary["history"],
        "price_drops": summary["price_drops_count"],
        "total_drop_pct": summary["total_drop_pct"],
    }
