"""Public market prior, rune valuation, and external listing import endpoints."""

from __future__ import annotations

import asyncio, csv, io, math
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query, Request
from pydantic import BaseModel

from app.api.common import (
    _call_scorer_train, _dominant_item_group, _extract_valid_deduped,
    _get_active_cache, _parse_utc_iso, _utc_now_iso,
)
from app.api.watchlists_api import (
    _load_pool_or_single_listings, _maybe_generate_suggestions, _sync_pool_snapshots_and_cache,
)
from app.features.corruption import compute_item_group, is_shared_item_group, pool_model_key
from app.market.service import MarketService
from app.schemas import ExtractedItem
from app.schemas_v2 import (
    ListingImportRequest, ListingImportResponse, MarketPriorSummary,
    MarketStatusResponse, NormalizedImportItem, RuneValuationResponse,
)

router = APIRouter()
MAX_IMPORT_ROWS = 1000


class MarketRefreshRequest(BaseModel):
    league: str | None = None
    force: bool = False


def _get_market(request: Request) -> MarketService:
    market = getattr(request.app.state, "market", None)
    if market is None:
        market = MarketService(repo=request.app.state.repo)
        request.app.state.market = market
    return market


def _resolve_league(request: Request, league: str | None) -> str:
    if league and league.strip():
        return league.strip()
    repo = request.app.state.repo
    if hasattr(repo, "get_any_fx_league") and (fx_lg := repo.get_any_fx_league()):
        return fx_lg
    wls = repo.list_watchlists() if hasattr(repo, "list_watchlists") else []
    return wls[0].league if wls else "Standard"


def _parse_bool(val: Any) -> bool:
    return val if isinstance(val, bool) else str(val or "").strip().lower() in ("1", "true", "yes", "y")


def _parse_int(val: Any) -> int:
    try:
        return int(float(str(val).strip())) if val is not None and str(val).strip() != "" else 0
    except (TypeError, ValueError):
        return 0


def _valid_pos_price(amount: Any, currency: Any) -> bool:
    if amount is None or isinstance(amount, bool) or not currency or not str(currency).strip():
        return False
    try:
        num = float(amount)
    except (TypeError, ValueError):
        return False
    return math.isfinite(num) and num > 0.0


def _build_synthetic_item(item: NormalizedImportItem, now_iso: str) -> tuple[dict[str, Any], ExtractedItem]:
    indexed_at = (item.indexed_at or now_iso).strip()
    dt, now_dt = _parse_utc_iso(indexed_at), _parse_utc_iso(now_iso)
    age_h = round(max(0.0, (now_dt - dt).total_seconds() / 3600.0), 2) if (dt and now_dt) else 0.0
    lid, name, bt, cur = (item.listing_id or "").strip(), item.item_name.strip(), item.base_type.strip(), item.price_currency.strip()
    acct = item.account_name.strip() if item.account_name else None
    ext = ExtractedItem(
        listing_id=lid, item_name=name, base_type=bt, rarity=(item.rarity or "unique").strip().lower(),
        indexed_at=indexed_at, age_hours=age_h, price_amount=float(item.price_amount), price_currency=cur,
        has_buyout_fee=bool(item.has_buyout_fee), identified=bool(item.identified), corrupted=bool(item.corrupted),
        socket_count=int(item.socket_count), quality=int(item.quality), ilvl=int(item.ilvl),
        granted_skill_level=int(item.granted_skill_level), account_name=acct, mod_values=dict(item.mods or {}),
    )
    raw = {
        "id": lid,
        "listing": {"indexed": indexed_at, "price": {"amount": float(item.price_amount), "currency": cur}, "account": {"name": acct} if acct else {}, "fee": 1 if ext.has_buyout_fee else 0, "method": "instant" if ext.has_buyout_fee else "direct"},
        "item": {
            "name": name, "typeLine": bt, "baseType": bt, "rarity": ext.rarity, "identified": ext.identified,
            "corrupted": ext.corrupted, "ilvl": ext.ilvl, "sockets": [{}] * max(0, ext.socket_count),
            "properties": [{"name": "Quality", "values": [[f"+{ext.quality}%", 1]]}] if ext.quality > 0 else [],
            "grantedSkills": [{"name": f"Level {ext.granted_skill_level} Skill"}] if ext.granted_skill_level > 0 else [],
        },
    }
    return raw, ext


def _parse_import_pairs(req: ListingImportRequest, extractor: Any, now_iso: str) -> tuple[list[tuple[dict[str, Any], ExtractedItem]], int]:
    fmt = req.format if req.format != "auto" else ("raw_fetch" if req.raw_items else ("normalized" if req.normalized_items else ("csv" if req.csv_text and req.csv_text.strip() else "raw_fetch")))
    if fmt == "raw_fetch":
        if len(req.raw_items) > MAX_IMPORT_ROWS:
            raise HTTPException(status_code=422, detail=f"Maximum {MAX_IMPORT_ROWS} rows per import")
        pairs = [(e, x) for e, x in _extract_valid_deduped(extractor, req.raw_items) if _valid_pos_price(x.price_amount, x.price_currency)]
        return pairs, len(req.raw_items) - len(pairs)

    if fmt == "normalized":
        if len(req.normalized_items) > MAX_IMPORT_ROWS:
            raise HTTPException(status_code=422, detail=f"Maximum {MAX_IMPORT_ROWS} rows per import")
        candidates: list[NormalizedImportItem] = list(req.normalized_items)
        skipped = 0
    else:
        candidates, skipped, row_count = [], 0, 0
        for row in csv.DictReader(io.StringIO((req.csv_text or "").lstrip("\ufeff").strip())):
            row_count += 1
            if row_count > MAX_IMPORT_ROWS:
                raise HTTPException(status_code=422, detail=f"Maximum {MAX_IMPORT_ROWS} rows per import")
            try:
                amt = float(str(row.get("price_amount") or "").strip())
            except (TypeError, ValueError):
                skipped += 1
                continue
            candidates.append(NormalizedImportItem(
                listing_id=str(row.get("listing_id") or "").strip(), item_name=str(row.get("item_name") or "").strip(),
                base_type=str(row.get("base_type") or "").strip(), price_amount=amt, price_currency=str(row.get("price_currency") or "").strip(),
                corrupted=_parse_bool(row.get("corrupted")), socket_count=_parse_int(row.get("socket_count")),
                quality=_parse_int(row.get("quality")), ilvl=_parse_int(row.get("ilvl")),
                granted_skill_level=_parse_int(row.get("granted_skill_level")),
                indexed_at=str(row.get("indexed_at") or "").strip() or None, account_name=str(row.get("account_name") or "").strip() or None,
            ))

    seen: set[str] = set()
    pairs = []
    for item in candidates:
        lid = (item.listing_id or "").strip()
        if not lid or lid in seen or not item.item_name.strip() or not _valid_pos_price(item.price_amount, item.price_currency):
            skipped += 1
            continue
        seen.add(lid)
        pairs.append(_build_synthetic_item(item, now_iso))
    return pairs, skipped


@router.get("/market/status", response_model=MarketStatusResponse)
async def market_status(request: Request, league: str | None = Query(default=None)) -> MarketStatusResponse:
    return _get_market(request).get_status(_resolve_league(request, league))


@router.post("/market/refresh", response_model=MarketStatusResponse)
async def market_refresh(request: Request, body: MarketRefreshRequest | None = Body(default=None)) -> MarketStatusResponse:
    return await _get_market(request).refresh_market_data(_resolve_league(request, body.league if body else None), force=bool(body.force) if body else False)


@router.get("/market/priors", response_model=list[MarketPriorSummary])
async def market_priors(request: Request, league: str | None = Query(default=None), item_name: str | None = Query(default=None)) -> list[MarketPriorSummary]:
    return _get_market(request).list_priors(_resolve_league(request, league), item_name=item_name or None)


@router.get("/market/rune-value", response_model=RuneValuationResponse)
async def market_rune_value(request: Request, league: str | None = Query(default=None), rune_name: str = Query(..., min_length=1)) -> RuneValuationResponse:
    resolved = _resolve_league(request, league)
    val, src = _get_market(request).rune_valuer.get_rune_price_exalt(resolved, rune_name)
    return RuneValuationResponse(league=resolved, rune_name=rune_name, exalt_value=val, source=src)


@router.post("/listings/import", response_model=ListingImportResponse)
async def import_listings(req: ListingImportRequest, request: Request) -> ListingImportResponse:
    """Import external raw_fetch, normalized, or CSV listings (never dispatches alerts)."""
    repo, fx, extractor, scorer = request.app.state.repo, request.app.state.fx, request.app.state.extractor, request.app.state.scorer
    now_iso = _utc_now_iso()
    pairs, skipped = _parse_import_pairs(req, extractor, now_iso)
    rows: list[dict[str, Any]] = []
    quarantined = 0
    for entry, ext in pairs:
        ig, disp = compute_item_group(ext.item_name, ext.base_type, ext.rarity, ext.identified, req.search_id)
        price_exalt, fx_status = fx.normalize(req.league, ext.price_amount, ext.price_currency)
        quarantined += int(fx_status == "quarantined")
        rows.append({
            "listing_id": ext.listing_id, "league": req.league, "item_name": disp, "item_group": ig,
            "indexed_at": ext.indexed_at, "last_seen_at": now_iso, "price_amount": ext.price_amount,
            "price_currency": ext.price_currency, "price_exalt": price_exalt, "fx_status": fx_status,
            "has_buyout_fee": ext.has_buyout_fee, "source": "import", "features": ext.model_dump(), "raw": entry,
        })
    if not rows:
        return ListingImportResponse(search_id=req.search_id, imported=0, skipped=skipped, quarantined=0)

    primary_group, primary_name = _dominant_item_group(rows, req.search_id)
    wl = repo.get_watchlist(req.search_id)
    if wl is None:
        wl = repo.upsert_watchlist(
            search_id=req.search_id, label=req.label or primary_name or req.search_id, league=req.league,
            search_url=req.search_url, instant_buyout_only=True, item_name=primary_name, item_group=primary_group,
        )
    elif primary_group and (not wl.item_group or wl.item_group.startswith("search:")):
        repo.update_watchlist_item_group(req.search_id, primary_name, primary_group)
        wl = repo.get_watchlist(req.search_id) or wl

    imported = repo.upsert_listings(req.search_id, rows)
    repo.update_watchlist_listing_count(req.search_id, repo.count_listings(req.search_id))
    active_cache = _get_active_cache(request.app)
    active_cache.pop(req.search_id, None)
    eff_group = wl.item_group or primary_group
    if is_shared_item_group(eff_group) and eff_group and hasattr(repo, "get_sibling_search_ids"):
        for sid in repo.get_sibling_search_ids(wl.league, eff_group):
            active_cache.pop(sid, None)

    retrained, model_mode = False, None
    if req.retrain:
        training_listings, active_listings = _load_pool_or_single_listings(repo, req.search_id, wl.league, eff_group, wl.instant_buyout_only)
        if len(training_listings) >= 20:
            m_key = pool_model_key(wl.league, eff_group, req.search_id)
            diag = await asyncio.to_thread(_call_scorer_train, scorer, req.search_id, m_key, training_listings, wl.config, wl.instant_buyout_only)
            repo.save_model_snapshot(req.search_id, diag)
            repo.update_watchlist_bootstrap_stats(req.search_id, diag.trained_at, repo.count_listings(req.search_id))
            _sync_pool_snapshots_and_cache(request.app, repo, req.search_id, wl.league, eff_group, diag, active_listings)
            await _maybe_generate_suggestions(repo, wl, training_listings, diag)
            retrained, model_mode = True, diag.mode

    return ListingImportResponse(
        search_id=req.search_id, imported=imported, skipped=skipped,
        quarantined=quarantined, retrained=retrained, model_mode=model_mode,
    )
