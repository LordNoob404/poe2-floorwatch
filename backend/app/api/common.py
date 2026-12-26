"""Shared FastAPI route helpers, SSE event bus, and URL builders."""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException

from app.features.corruption import (
    build_broad_seller_url,
    build_direct_trade_url,
    compute_item_group,
    is_shared_item_group,
)
from app.schemas import ScoredHit

logger = logging.getLogger(__name__)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _format_listed_raw(amount: float | None, currency: str | None) -> str:
    if amount is None or not currency:
        return "unpriced"
    if float(amount).is_integer():
        return f"{int(amount)} {currency}"
    return f"{amount:g} {currency}"


def _parse_listed_raw(raw: str | None) -> tuple[float | None, str | None]:
    if not raw or not isinstance(raw, str):
        return (None, None)
    parts = raw.strip().split(None, 1)
    if len(parts) != 2:
        return (None, None)
    try:
        amount = float(parts[0])
    except ValueError:
        return (None, None)
    if not math.isfinite(amount) or amount <= 0.0:
        return (None, None)
    return (amount, parts[1].strip() or None)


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


def _prune_stale_cache(cache_map: dict[str, dict[str, Any]], max_age_hours: float = 336.0) -> int:
    if not cache_map:
        return 0
    now_dt = datetime.now(timezone.utc)
    stale_ids = [
        lid for lid, row in cache_map.items()
        if (ts := _parse_utc_iso(row.get("indexed_at"))) is not None
        and (now_dt - ts).total_seconds() / 3600.0 > max_age_hours
    ]
    for lid in stale_ids:
        cache_map.pop(lid, None)
    return len(stale_ids)


def _extract_valid_deduped(
    extractor: Any,
    items: list[dict[str, Any]],
    dedupe_by_price: bool = False,
) -> list[tuple[dict[str, Any], Any]]:
    """Filter out invalid entries, clear non-positive prices, and deduplicate a batch."""
    out: list[tuple[dict[str, Any], Any]] = []
    seen: set[Any] = set()
    for entry in items:
        if not isinstance(entry, dict):
            continue
        extracted = extractor.extract(entry)
        lid = (extracted.listing_id or "").strip()
        if not lid:
            continue
        if extracted.price_amount is not None:
            try:
                p_amt = float(extracted.price_amount)
            except (TypeError, ValueError):
                extracted.price_amount = None
            else:
                if not math.isfinite(p_amt) or p_amt <= 0.0:
                    extracted.price_amount = None
        key: Any = (lid, extracted.price_amount, extracted.price_currency) if dedupe_by_price else lid
        if key in seen:
            continue
        seen.add(key)
        out.append((entry, extracted))
    return out


def _watchlist_not_found_exc(search_id: str) -> HTTPException:
    return HTTPException(
        status_code=404,
        detail={
            "code": "watchlist_not_found",
            "search_id": search_id,
            "message": f"Watchlist '{search_id}' not bootstrapped yet",
        },
    )


def _accepts_model_key(fn: Any) -> bool:
    try:
        return "model_key" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _call_scorer_train(
    scorer: Any, search_id: str, model_key: str,
    listings: list[dict[str, Any]], config: Any, instant_buyout_only: bool,
) -> Any:
    if _accepts_model_key(scorer.train):
        return scorer.train(search_id, listings, config, instant_buyout_only, model_key=model_key)
    return scorer.train(search_id, listings, config, instant_buyout_only)


def _call_scorer_score(
    scorer: Any, search_id: str, model_key: str, extracted: Any,
    listed_exalt: float | None, listed_raw: str, fx_status: str,
    config: Any, active_listings: list[dict[str, Any]], instant_buyout_only: bool,
) -> Any:
    if _accepts_model_key(scorer.score):
        return scorer.score(
            search_id, extracted, listed_exalt, listed_raw, fx_status,
            config, active_listings, instant_buyout_only=instant_buyout_only, model_key=model_key,
        )
    return scorer.score(
        search_id, extracted, listed_exalt, listed_raw, fx_status,
        config, active_listings, instant_buyout_only=instant_buyout_only,
    )


def _dominant_item_group(rows: list[dict[str, Any]], search_id: str) -> tuple[str | None, str | None]:
    shared_counts: Counter[tuple[str, str]] = Counter()
    all_counts: Counter[tuple[str, str]] = Counter()
    for r in rows:
        ig = r.get("item_group")
        if not ig:
            continue
        pair = (str(ig), str(r.get("item_name") or ""))
        all_counts[pair] += 1
        if is_shared_item_group(pair[0]):
            shared_counts[pair] += 1
    if shared_counts:
        return shared_counts.most_common(1)[0][0]
    if all_counts:
        return all_counts.most_common(1)[0][0]
    return (f"search:{search_id}", None)


def _reextract_stored_listings(
    repo: Any, extractor: Any, search_id: str,
    league: str | None = None, item_group: str | None = None,
) -> int:
    if extractor is None or not hasattr(repo, "get_listings_for_reextract"):
        return 0
    if league and is_shared_item_group(item_group) and hasattr(repo, "get_pool_listings_for_reextract"):
        raw_rows = repo.get_pool_listings_for_reextract(league, item_group)
    else:
        raw_rows = repo.get_listings_for_reextract(search_id)
    by_sid: dict[str, list[tuple[Any, ...]]] = {}
    for row in raw_rows:
        raw = row.get("raw")
        if not isinstance(raw, dict) or not isinstance(raw.get("item"), dict):
            continue
        rsid = str(row.get("search_id") or search_id)
        ext = extractor.extract(raw)
        ig, disp = compute_item_group(ext.item_name, ext.base_type, ext.rarity, ext.identified, rsid)
        by_sid.setdefault(rsid, []).append(
            (ext.model_dump_json(), 1 if ext.has_buyout_fee else 0, disp, ig, row["listing_id"])
        )
    return sum(int(repo.update_listing_features(rsid, upd)) for rsid, upd in by_sid.items())


def _renormalize_stored_listings(
    repo: Any, fx: Any, search_id: str, league: str,
    skip_ids: set[str] | None = None, item_group: str | None = None, rune_valuer: Any = None,
) -> int:
    from app.api.fx_sync import compute_listing_rune_prices, parse_features_dict

    skip = skip_ids or set()
    if is_shared_item_group(item_group) and hasattr(repo, "get_pool_listings_for_renorm"):
        renorm_rows = repo.get_pool_listings_for_renorm(league, item_group)
    else:
        renorm_rows = repo.get_listings_for_renorm(search_id)
    by_sid: dict[str, list[tuple[Any, ...]]] = {}
    for stored in renorm_rows:
        lid, rsid = stored["listing_id"], str(stored.get("search_id") or search_id)
        if rsid == search_id and lid in skip:
            continue
        new_px, new_st = fx.normalize(league, stored["price_amount"], stored["price_currency"])
        feats = parse_features_dict(stored.get("features_json"))
        old_sock, old_net = stored.get("socketed_value_exalt"), stored.get("net_price_exalt")
        if rune_valuer is None and old_sock is not None and feats.get("socketed_value_exalt") is None:
            feats["socketed_value_exalt"] = old_sock
        new_sock, new_net = compute_listing_rune_prices(rune_valuer, league, feats, new_px)
        if (
            new_st != stored["fx_status"] or _price_differs(stored["price_exalt"], new_px)
            or _price_differs(old_sock, new_sock) or _price_differs(old_net, new_net)
        ):
            by_sid.setdefault(rsid, []).append((new_px, new_st, new_sock, new_net, lid))
    return sum(int(repo.update_listing_fx_prices(rsid, upd) or 0) for rsid, upd in by_sid.items())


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
            old_snap = fx.get_snapshot(league) if hasattr(fx, "get_snapshot") else None
            old_rates = dict(old_snap.rates) if old_snap and getattr(old_snap, "rates", None) else {}
            old_lg = (getattr(old_snap, "league", "") or "").strip().lower() if old_snap else ""
            new_snap = await fx.refresh_if_stale(league)
            if new_snap is not None and old_rates and old_lg == (getattr(new_snap, "league", "") or "").strip().lower():
                from app.api.fx_sync import handle_fx_update
                await handle_fx_update(app, new_snap.league, old_rates, new_snap.rates, stale=bool(new_snap.stale))
        except Exception as exc:  # noqa: BLE001 - background guard
            logger.warning("Background FX refresh failed for league=%r: %s", league, exc)
        finally:
            if fx_tasks.get(key) is task:
                fx_tasks.pop(key, None)

    task = asyncio.create_task(_runner())
    fx_tasks[key] = task
    bg_tasks.add(task)
    task.add_done_callback(bg_tasks.discard)


def populate_hit_urls(
    hit: ScoredHit,
    wl_search_url: str | None,
    wl_league: str | None,
    listing_feats: dict[str, Any] | None = None,
    price_amount: float | None = None,
    price_currency: str | None = None,
) -> None:
    """Populate hit.account_name (if missing), direct_trade_url, and broad_seller_url."""
    feats = listing_feats or {}
    if not hit.account_name and feats.get("account_name"):
        hit.account_name = str(feats["account_name"])

    has_buyout_fee = feats.get("has_buyout_fee")
    status_option = "securable" if (has_buyout_fee is None or bool(has_buyout_fee)) else "available"
    eff_price_amount = price_amount if price_amount is not None else feats.get("price_amount")
    eff_price_currency = price_currency if price_currency is not None else feats.get("price_currency")
    eff_fee_gold = hit.fee_gold if hit.fee_gold is not None else feats.get("fee_gold")
    eff_ilvl = hit.ilvl if hit.ilvl else int(feats.get("ilvl") or 0)
    eff_quality = hit.quality if hit.quality else int(feats.get("quality") or 0)
    eff_corrupted = bool(hit.corrupted or feats.get("corrupted", False))
    eff_identified = bool(feats["identified"]) if "identified" in feats and feats["identified"] is not None else bool(hit.identified)
    eff_socket_count = hit.socket_count if hit.socket_count else int(feats.get("socket_count") or 0)
    eff_mod_values = feats.get("mod_values") if isinstance(feats.get("mod_values"), dict) else None
    eff_hashes = feats.get("explicit_stat_hashes") if isinstance(feats.get("explicit_stat_hashes"), list) else None

    hit.direct_trade_url = build_direct_trade_url(
        wl_search_url,
        wl_league,
        hit.item_name,
        hit.base_type,
        identified=eff_identified,
        account_name=hit.account_name,
        status_option=status_option,
        price_amount=eff_price_amount,
        price_currency=eff_price_currency,
        fee_gold=eff_fee_gold,
        ilvl=eff_ilvl,
        quality=eff_quality,
        corrupted=eff_corrupted,
        socket_count=eff_socket_count,
        mod_values=eff_mod_values,
        explicit_stat_hashes=eff_hashes,
    )
    hit.broad_seller_url = build_broad_seller_url(
        wl_search_url,
        wl_league,
        hit.item_name,
        hit.base_type,
        identified=eff_identified,
        account_name=hit.account_name,
        status_option=status_option,
    )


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

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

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
