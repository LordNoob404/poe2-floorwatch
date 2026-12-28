"""poe.ninja PoE2 exchange (Runes/SoulCores/Idols) & plural stash Unique priors."""

from __future__ import annotations

import math
from typing import Any

import httpx

from app.features.corruption import MULTI_BASE_UNIQUES, normalize_unique_base
from app.market.http_cache import fetch_json_cached

EXCHANGE_URL = "https://poe.ninja/poe2/api/economy/exchange/current/overview"
STASH_ITEM_URL = "https://poe.ninja/poe2/api/economy/stash/current/item/overview"
EXCHANGE_CATEGORIES: tuple[str, ...] = ("Runes", "SoulCores", "Idols")
UNIQUE_STASH_CATEGORIES: tuple[str, ...] = (
    "UniqueWeapons", "UniqueArmours", "UniqueAccessories",
    "UniqueFlasks", "UniqueJewels", "UniqueCharms",
)


def _num(val: Any, *, positive: bool = False) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        n = float(val)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) and (n > 0.0 if positive else n >= 0.0) else None


def _int_or_none(val: Any) -> int | None:
    return int(val) if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0 else None


def _extract_spark(obj: dict[str, Any]) -> tuple[list[float], float | None]:
    raw = obj.get("sparkLine") if isinstance(obj.get("sparkLine"), dict) else obj.get("sparkline")
    if not isinstance(raw, dict):
        return [], None
    data: list[float] = []
    for pt in raw.get("data") or []:
        if pt is not None and not isinstance(pt, bool):
            try:
                f = float(pt)
                if math.isfinite(f):
                    data.append(f)
            except (TypeError, ValueError):
                pass
    tc, trend = raw.get("totalChange"), None
    if tc is not None and not isinstance(tc, bool):
        try:
            tf = float(tc)
            trend = tf if math.isfinite(tf) else None
        except (TypeError, ValueError):
            pass
    return data, trend


def _resolve_primary_to_exalt(
    payload: dict[str, Any], items_by_id: dict[str, dict[str, Any]], fallback_divine_exalt: float | None = None
) -> float | None:
    core = payload.get("core")
    if not isinstance(core, dict):
        return None
    primary = str(core.get("primary") or "").strip().lower()
    if primary in ("exalted", "exalted-orb"):
        return 1.0
    rates = core.get("rates")
    if isinstance(rates, dict) and (rate := _num(rates.get("exalted"), positive=True)) is not None:
        return rate
    for line in payload.get("lines") or []:
        if not isinstance(line, dict):
            continue
        lid = str(line.get("id") or "")
        meta = items_by_id.get(lid, {})
        if any(str(t or "").strip().lower() in ("exalted", "exalted-orb", "exalted orb") for t in (lid, meta.get("detailsId"), meta.get("name"))):
            if (ex_val := _num(line.get("primaryValue"), positive=True)) is not None:
                return 1.0 / ex_val
    if primary in ("divine", "divine-orb") and fallback_divine_exalt and fallback_divine_exalt > 0:
        return float(fallback_divine_exalt)
    return None


def parse_ninja_exchange(
    payload: dict[str, Any], league: str, category: str,
    fallback_divine_exalt: float | None = None, fetched_at: str | None = None,
) -> list[dict[str, Any]]:
    """Parse a poe.ninja exchange overview into Exalt-normalized market_priors rows."""
    if not isinstance(payload, dict) or not isinstance(payload.get("lines"), list):
        return []
    items_by_id = {i["id"]: i for i in (payload.get("items") or []) if isinstance(i, dict) and isinstance(i.get("id"), str)}
    p2e = _resolve_primary_to_exalt(payload, items_by_id, fallback_divine_exalt)
    if not p2e or p2e <= 0.0:
        return []
    out: dict[str, dict[str, Any]] = {}
    for line in payload["lines"]:
        if not isinstance(line, dict):
            continue
        lid = str(line.get("id") or "")
        meta = items_by_id.get(lid, {})
        name = str(meta.get("name") or line.get("name") or lid).strip()
        if any(str(t or "").strip().lower() in ("exalted", "exalted-orb", "exalted orb") for t in (lid, meta.get("detailsId"), name)):
            continue
        pval = _num(line.get("primaryValue"), positive=True)
        if not name or pval is None:
            continue
        vol = _num(line.get("volumePrimaryValue"))
        spark, trend = _extract_spark(line)
        key = name.lower()
        out[key] = {
            "league": league, "source": "poe.ninja", "category": category, "item_key": key,
            "primary_exalt": round(pval * p2e, 4),
            "volume_exalt": round(vol * p2e, 2) if vol is not None else None,
            "listing_count": _int_or_none(line.get("listingCount")),
            "trend_7d_pct": trend, "sparkline": spark, "fetched_at": fetched_at,
            "meta": {"name": name, "id": lid or None, "details_id": meta.get("detailsId"), "base_type": meta.get("baseType")},
        }
    return list(out.values())


def parse_ninja_stash_uniques(
    payload: dict[str, Any], league: str, category: str,
    fx_rates: dict[str, float] | None = None, fetched_at: str | None = None,
) -> list[dict[str, Any]]:
    """Parse a poe.ninja plural stash unique overview into normalized market_priors rows."""
    if not isinstance(payload, dict) or not isinstance(payload.get("lines"), list):
        return []
    rates = fx_rates or {}
    div_ex, ch_ex = _num(rates.get("divine"), positive=True), _num(rates.get("chaos"), positive=True)
    items_by_id = {i["id"]: i for i in (payload.get("items") or []) if isinstance(i, dict) and isinstance(i.get("id"), str)}
    core_p2e = _resolve_primary_to_exalt(payload, items_by_id, div_ex) if isinstance(payload.get("core"), dict) else None
    # Detect uniques with >= 2 genuinely distinct normalized baseTypes (e.g. Grand Spectrum Ruby/Emerald/Sapphire).
    name_bases: dict[str, set[str]] = {}
    for line in payload["lines"]:
        if not isinstance(line, dict) or not (nm := str(line.get("name") or "").strip()):
            continue
        if (nbt := normalize_unique_base(line.get("baseType"))):
            name_bases.setdefault(nm.lower(), set()).add(nbt.lower())
    multi_base_names = {
        nm for nm, bts in name_bases.items() if len(bts) >= 2 or nm in MULTI_BASE_UNIQUES
    }

    out: dict[str, dict[str, Any]] = {}
    for line in payload["lines"]:
        if not isinstance(line, dict) or not (name := str(line.get("name") or "").strip()):
            continue
        ex_val = _num(line.get("exaltedValue"), positive=True)
        pval = _num(line.get("primaryValue"), positive=True)
        dval, cval = _num(line.get("divineValue"), positive=True), _num(line.get("chaosValue"), positive=True)
        if ex_val is None:
            ex_val = (pval * core_p2e) if (core_p2e and pval) else ((dval * div_ex) if (div_ex and dval) else ((cval * ch_ex) if (ch_ex and cval) else pval))
        if ex_val is None:
            continue
        lc = _int_or_none(line.get("listingCount"))
        raw_bt = str(line.get("baseType") or "").strip() or None
        norm_bt = normalize_unique_base(raw_bt)
        name_low = name.lower()
        is_multi = name_low in multi_base_names and bool(norm_bt)
        key = f"{name_low}|{norm_bt.lower()}" if is_multi else name_low
        if key in out and (out[key]["listing_count"] or 0) >= (lc or 0):
            continue
        spark, trend = _extract_spark(line)
        disp_name = f"{name} ({norm_bt})" if is_multi else name
        out[key] = {
            "league": league, "source": "poe.ninja", "category": category, "item_key": key,
            "primary_exalt": round(ex_val, 4), "volume_exalt": None, "listing_count": lc,
            "trend_7d_pct": trend, "sparkline": spark, "fetched_at": fetched_at,
            "meta": {
                "name": disp_name, "base_name": name, "base_type": norm_bt or raw_bt,
                "raw_base_type": raw_bt, "item_type": line.get("itemType"),
                "variant": line.get("variant"), "links": line.get("links"),
            },
        }
    return list(out.values())


async def _fetch_categories(
    repo: Any, url: str, key_prefix: str, categories: tuple[str, ...], league: str,
    parser: Any, *, force: bool, ttl_hours: float,
    transport: httpx.AsyncBaseTransport | None, client: httpx.AsyncClient | None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for cat in categories:
        cached = await fetch_json_cached(
            repo, url, cache_key=f"ninja:{key_prefix}:{league.lower()}:{cat}",
            params={"league": league, "type": cat}, ttl_hours=ttl_hours, force=force,
            transport=transport, client=client,
        )
        if cached and isinstance(cached.data, dict):
            rows.extend(parser(cached.data, league, cat, cached.fetched_at))
    return rows


async def fetch_ninja_exchange_priors(
    repo: Any, league: str, *, force: bool = False, ttl_hours: float = 4.0,
    fallback_divine_exalt: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None, client: httpx.AsyncClient | None = None,
) -> list[dict[str, Any]]:
    return await _fetch_categories(
        repo, EXCHANGE_URL, "exchange", EXCHANGE_CATEGORIES, league,
        lambda d, lg, c, ts: parse_ninja_exchange(d, lg, c, fallback_divine_exalt, ts),
        force=force, ttl_hours=ttl_hours, transport=transport, client=client,
    )


async def fetch_ninja_unique_priors(
    repo: Any, league: str, *, force: bool = False, ttl_hours: float = 4.0,
    fx_rates: dict[str, float] | None = None,
    transport: httpx.AsyncBaseTransport | None = None, client: httpx.AsyncClient | None = None,
) -> list[dict[str, Any]]:
    return await _fetch_categories(
        repo, STASH_ITEM_URL, "stash", UNIQUE_STASH_CATEGORIES, league,
        lambda d, lg, c, ts: parse_ninja_stash_uniques(d, lg, c, fx_rates, ts),
        force=force, ttl_hours=ttl_hours, transport=transport, client=client,
    )
