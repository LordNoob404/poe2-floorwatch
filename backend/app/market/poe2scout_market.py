"""poe2scout unique market priors (api.poe2scout.com/poe2/Leagues/{league}/...)."""

from __future__ import annotations

import math
from typing import Any
from urllib.parse import quote

import httpx

from app.features.corruption import MULTI_BASE_UNIQUES, normalize_unique_base, parse_unique_variant_key
from app.market.http_cache import fetch_json_cached

SCOUT_BASE_URL = "https://api.poe2scout.com/poe2/Leagues"
ALL_SCOUT_CATEGORIES: tuple[str, ...] = ("weapon", "armour", "accessory", "flask", "jewel", "map", "sanctum")
_CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("flask", ("flask", "phial", "vial")),
    ("jewel", ("jewel", "diamond", "emerald", "ruby", "sapphire", "timeless")),
    ("sanctum", ("relic", "vase", "amphora", "tapestry", "incense", "barya", "urn", "seal")),
    ("map", ("waystone", "tablet", "logbook", "ultimatum", "map")),
    ("accessory", ("ring", "amulet", "belt", "charm", "sash", "band", "loop", "talisman")),
    ("weapon", ("sword", "axe", "mace", "bow", "crossbow", "quarterstaff", "staff", "wand", "sceptre", "dagger", "claw", "spear", "flail", "quiver", "hammer", "blade", "maul", "greataxe", "greatsword")),
    ("armour", ("armour", "armor", "robe", "vest", "coat", "jacket", "cuirass", "brigandine", "plate", "mail", "helmet", "helm", "mask", "cap", "hood", "crown", "circlet", "glove", "gauntlet", "mitt", "boot", "greave", "slipper", "shield", "buckler", "focus", "garment", "tunic", "raiment", "mantle", "vestment", "coil", "cowl")),
)


def _flt(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _pos(val: Any) -> float | None:
    num = _flt(val)
    return num if num is not None and num > 0.0 else None


def infer_scout_categories(item_name: str = "", base_type: str = "") -> list[str]:
    """Infer ordered candidate poe2scout categories (primary first, then fallbacks)."""
    text = f"{base_type} {item_name}".strip().lower()
    ordered = [cat for cat, kws in _CATEGORY_KEYWORDS if any(kw in text for kw in kws)]
    return ordered + [cat for cat in ALL_SCOUT_CATEGORIES if cat not in ordered]


def parse_scout_search_match(payload: Any, item_name: str, base_type: str = "") -> dict[str, Any] | None:
    """Resolve best matching item record from Uniques/ByCategory response (base-aware)."""
    items = payload.get("Items") if isinstance(payload, dict) else payload
    if not isinstance(items, list) or not items:
        return None
    target = item_name.strip().lower()
    want_bt = normalize_unique_base(base_type).lower()
    partial: dict[str, Any] | None = None
    for entry in items:
        if not isinstance(entry, dict):
            continue
        if (entry.get("ItemId") or entry.get("Id") or entry.get("id")) is None:
            continue
        name = str(entry.get("Name") or entry.get("Text") or "").strip().lower()
        entry_bt = normalize_unique_base(
            str(entry.get("Type") or entry.get("BaseType") or entry.get("type") or "")
        ).lower()
        if want_bt:
            if name == target and entry_bt == want_bt:
                return entry
            if partial is None and target and target in name and entry_bt == want_bt:
                partial = entry
            continue
        if name == target:
            return entry
        if partial is None and target and target in name:
            partial = entry
    return partial


def parse_scout_daily_history(
    payload: Any, league: str, item_name: str, category: str,
    item_id: int | str, fallback_price: float | None = None, fetched_at: str | None = None,
    item_key: str | None = None, base_type: str | None = None,
) -> dict[str, Any] | None:
    """Parse Items/{itemId}/DailyStatsHistory into OHLC, Volume, sparkline, and 7d trend."""
    if isinstance(payload, list):
        raw_days = payload
    elif isinstance(payload, dict):
        raw_days = payload.get("Items") or payload.get("Data") or payload.get("History") or payload.get("DailyStats") or []
    else:
        return None
    if not isinstance(raw_days, list) or not raw_days:
        return None

    ohlc: list[dict[str, Any]] = []
    sparkline: list[float] = []
    total_vol = 0.0
    has_vol = False
    latest_vol: float | None = None
    for day in raw_days:
        if not isinstance(day, dict):
            continue
        o, h = _flt(day.get("Open", day.get("open"))), _flt(day.get("High", day.get("high")))
        lo, c = _flt(day.get("Low", day.get("low"))), _flt(day.get("Close", day.get("close")))
        avg = _flt(day.get("Average", day.get("Avg", day.get("Mean", day.get("Price", day.get("CurrentPrice"))))))
        if avg is None:
            avg = c if c is not None else ((h + lo) / 2.0 if (h is not None and lo is not None) else None)
        vol = _flt(day.get("Volume", day.get("volume")))
        if vol is not None and vol >= 0.0:
            has_vol, latest_vol = True, vol
            total_vol += vol
        dt = day.get("Date") or day.get("Timestamp") or day.get("Day") or day.get("date")
        ohlc.append({"date": str(dt) if dt is not None else None, "open": o, "high": h, "low": lo, "close": c, "avg": avg, "volume": vol})
        if avg is not None and avg > 0.0:
            sparkline.append(round(avg, 4))

    if ohlc and all(d.get("date") for d in ohlc):
        ohlc.sort(key=lambda d: str(d["date"]))
        sparkline = [round(d["avg"], 4) for d in ohlc if d["avg"] is not None and d["avg"] > 0.0]

    primary = (_pos(ohlc[-1]["close"]) or _pos(ohlc[-1]["avg"]) or _pos(fallback_price)) if ohlc else _pos(fallback_price)
    trend = None
    if len(sparkline) >= 2:
        ref = sparkline[max(0, len(sparkline) - 8)]
        if ref > 0.0:
            trend = round(((sparkline[-1] - ref) / ref) * 100.0, 2)

    resolved_key = (item_key or item_name).strip().lower()
    return {
        "league": league, "source": "poe2scout", "category": category, "item_key": resolved_key,
        "primary_exalt": round(primary, 4) if primary is not None else None,
        "volume_exalt": round(total_vol, 2) if has_vol else None,
        "listing_count": int(round(latest_vol)) if latest_vol is not None else None,
        "trend_7d_pct": trend, "sparkline": sparkline, "fetched_at": fetched_at,
        "meta": {"name": item_name, "base_type": base_type, "item_id": item_id, "volume": round(total_vol, 2) if has_vol else None, "latest_volume": latest_vol, "ohlc": ohlc},
    }


async def fetch_scout_item_prior(
    repo: Any, league: str, item_name: str, base_type: str = "", *,
    day_count: int = 14, ttl_hours: float = 4.0, force: bool = False,
    transport: httpx.AsyncBaseTransport | None = None, client: httpx.AsyncClient | None = None,
) -> dict[str, Any] | None:
    """Resolve itemId via Uniques/ByCategory and fetch DailyStatsHistory."""
    cleaned = item_name.strip()
    if not cleaned:
        return None
    parsed_nm, parsed_bt = parse_unique_variant_key(cleaned, base_type=base_type)
    query_name = parsed_nm or cleaned.lower()
    norm_bt = normalize_unique_base(base_type or parsed_bt)
    is_multi = query_name in MULTI_BASE_UNIQUES and bool(norm_bt)
    item_key = f"{query_name}|{norm_bt.lower()}" if is_multi else query_name
    league_enc = quote(league, safe="")
    search_url = f"{SCOUT_BASE_URL}/{league_enc}/Uniques/ByCategory"
    matched, matched_cat = None, None
    for cat in infer_scout_categories(query_name, norm_bt or base_type):
        cached = await fetch_json_cached(
            repo, search_url, cache_key=f"scout:search:{league.lower()}:{cat}:{query_name}",
            params={"category": cat, "search": query_name, "perPage": 10},
            ttl_hours=ttl_hours, force=force, transport=transport, client=client,
        )
        if cached and cached.data is not None:
            match = parse_scout_search_match(cached.data, query_name, base_type=norm_bt if is_multi else "")
            if match is not None:
                matched, matched_cat = match, cat
                break
    if matched is None or matched_cat is None:
        return None
    item_id = matched.get("ItemId") or matched.get("Id") or matched.get("id")
    if item_id is None:
        return None
    hist_url = f"{SCOUT_BASE_URL}/{league_enc}/Items/{quote(str(item_id), safe='')}/DailyStatsHistory"
    hist = await fetch_json_cached(
        repo, hist_url, cache_key=f"scout:history:{league.lower()}:{item_id}:{day_count}",
        params={"dayCount": day_count}, ttl_hours=ttl_hours, force=force, transport=transport, client=client,
    )
    if not hist or hist.data is None:
        return None
    return parse_scout_daily_history(
        hist.data, league, cleaned, matched_cat, item_id, _pos(matched.get("CurrentPrice")), hist.fetched_at,
        item_key=item_key, base_type=norm_bt or None,
    )
