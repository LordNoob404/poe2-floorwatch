"""Exact and broad PoE2 trade search URL builders (gzip-encoded query format)."""

from __future__ import annotations

import base64
import gzip
import json
import math
import re
from typing import Any, Mapping
from urllib.parse import quote, unquote, urlparse

from app.fx.slugs import canonicalize_slug

_POE_HOST_RE = re.compile(r"^(?:[a-z0-9-]+\.)?pathofexile2?\.com$", re.IGNORECASE)
_LEAGUE_PATH_RE = re.compile(r"^/trade2?/search/(?:poe2/)?([^/?#]+)", re.IGNORECASE)
_CURRENCY_SLUG_RE = re.compile(r"^[a-z0-9-]+$")
_MAX_STAT_FILTERS = 6


def _is_num(val: Any) -> bool:
    return val is not None and not isinstance(val, bool) and isinstance(val, (int, float))


def _pos_int_range(val: Any) -> dict[str, int] | None:
    if not _is_num(val):
        return None
    fv = float(val)
    if not math.isfinite(fv) or fv <= 0.0:
        return None
    iv = int(fv)
    return {"min": iv, "max": iv}


def _resolve_trade_target(
    search_url: str | None,
    league: str | None,
    item_name: str | None,
    base_type: str | None,
    account_name: str | None,
) -> tuple[str, bool, str, str, str, str] | None:
    origin, is_poe2_domain, path_league = "https://www.pathofexile.com", False, ""
    if search_url and isinstance(search_url, str):
        try:
            parsed = urlparse(search_url.strip())
            host = (parsed.hostname or "").lower()
            if parsed.scheme in ("https", "http") and _POE_HOST_RE.match(host):
                origin = f"https://{parsed.netloc.lower()}"
                is_poe2_domain = "pathofexile2" in host
            m = _LEAGUE_PATH_RE.match(parsed.path or "")
            if m:
                path_league = unquote(m.group(1)).strip()
        except Exception:
            pass
    league_clean = (league or "").strip() or path_league
    name_clean, base_clean, acct_clean = (item_name or "").strip(), (base_type or "").strip(), (account_name or "").strip()
    if not league_clean or not (name_clean or base_clean or acct_clean):
        return None
    return origin, is_poe2_domain, league_clean, name_clean, base_clean, acct_clean


def _encode_trade_url(origin: str, is_poe2_domain: bool, league_clean: str, query: dict[str, Any]) -> str:
    payload = json.dumps(query, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    encoded = base64.urlsafe_b64encode(gzip.compress(payload, compresslevel=6, mtime=0)).decode("ascii")
    path_seg = "trade" if is_poe2_domain else "trade2"
    return f"{origin}/{path_seg}/search/poe2/{quote(league_clean, safe='')}/{encoded}"


def _build_base_query(
    name_clean: str, base_clean: str, identified: bool, status_option: str, stat_filters: list[dict[str, Any]]
) -> dict[str, Any]:
    query: dict[str, Any] = {"status": {"option": status_option or "securable"}}
    if identified and name_clean:
        query["name"] = name_clean
    if base_clean:
        query["type"] = base_clean
    elif not identified and name_clean:
        query["type"] = name_clean
    query["stats"] = [{"type": "and", "filters": stat_filters}]
    return query


def _build_stat_filters(
    mod_values: Mapping[str, float] | None,
    explicit_stat_hashes: list[str] | None,
) -> list[dict[str, Any]]:
    if not mod_values:
        return []
    ordered_hashes = explicit_stat_hashes if explicit_stat_hashes else list(mod_values.keys())
    filters: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_h in ordered_hashes:
        if not isinstance(raw_h, str):
            continue
        s = raw_h.strip()
        h = s[5:] if s.startswith("stat.") else s
        if not h.startswith("explicit.stat_") or h in seen:
            continue
        raw_v = mod_values.get(raw_h) if raw_h in mod_values else mod_values.get(h)
        if not _is_num(raw_v):
            continue
        v = float(raw_v)
        if not math.isfinite(v):
            continue
        if v.is_integer():
            iv = int(v)
            val_range: dict[str, int | float] = {"min": iv, "max": iv}
        else:
            val_range = {"min": round(v - 0.5, 2), "max": round(v + 0.5, 2)}
        seen.add(h)
        filters.append({"id": h, "value": val_range, "disabled": False})
        if len(filters) >= _MAX_STAT_FILTERS:
            break
    return filters


def build_direct_trade_url(
    search_url: str | None,
    league: str | None,
    item_name: str | None,
    base_type: str | None,
    identified: bool = True,
    account_name: str | None = None,
    status_option: str = "securable",
    price_amount: float | None = None,
    price_currency: str | None = None,
    fee_gold: int | None = None,
    ilvl: int | None = None,
    quality: int | None = None,
    corrupted: bool | None = None,
    socket_count: int | None = None,
    mod_values: Mapping[str, float] | None = None,
    explicit_stat_hashes: list[str] | None = None,
) -> str | None:
    """Build a gzip-encoded PoE2 trade search URL narrowed to an exact listing."""
    resolved = _resolve_trade_target(search_url, league, item_name, base_type, account_name)
    if resolved is None:
        return None
    origin, is_poe2_domain, league_clean, name_clean, base_clean, acct_clean = resolved
    stat_filters = _build_stat_filters(mod_values, explicit_stat_hashes) if identified else []
    query = _build_base_query(name_clean, base_clean, identified, status_option, stat_filters)

    trade_filters: dict[str, Any] = {}
    if acct_clean:
        trade_filters["account"] = {"input": acct_clean}
    if _is_num(price_amount) and price_currency and isinstance(price_currency, str):
        fv = float(price_amount)
        raw_slug = price_currency.strip().lower()
        slug = canonicalize_slug(price_currency) or raw_slug
        if math.isfinite(fv) and fv > 0.0 and _CURRENCY_SLUG_RE.match(slug):
            amt: int | float = int(fv) if fv.is_integer() else fv
            trade_filters["price"] = {"option": slug, "min": amt, "max": amt}
    if (fee_rng := _pos_int_range(fee_gold)) is not None:
        trade_filters["fee"] = fee_rng

    type_filters: dict[str, Any] = {}
    if (ilvl_rng := _pos_int_range(ilvl)) is not None:
        type_filters["ilvl"] = ilvl_rng
    if (qual_rng := _pos_int_range(quality)) is not None:
        type_filters["quality"] = qual_rng

    has_narrowing = bool(acct_clean) or ("fee" in trade_filters) or ("price" in trade_filters)
    misc_filters: dict[str, Any] = {}
    if corrupted is not None:
        misc_filters["corrupted"] = {"option": "true" if corrupted else "false"}
    if not identified or has_narrowing:
        misc_filters["identified"] = {"option": "true" if identified else "false"}

    equipment_filters: dict[str, Any] = {}
    if _is_num(socket_count) and math.isfinite(float(socket_count)):
        i_sock = int(float(socket_count))
        if i_sock >= 0 and (i_sock > 0 or bool(acct_clean) or ("fee" in trade_filters)):
            equipment_filters["total_augment_sockets"] = {"min": i_sock, "max": i_sock}

    groups = (
        ("type_filters", type_filters),
        ("equipment_filters", equipment_filters),
        ("misc_filters", misc_filters),
        ("trade_filters", trade_filters),
    )
    all_filters = {name: {"filters": data} for name, data in groups if data}
    if all_filters:
        query["filters"] = all_filters
    return _encode_trade_url(origin, is_poe2_domain, league_clean, query)


def build_broad_seller_url(
    search_url: str | None,
    league: str | None,
    item_name: str | None,
    base_type: str | None,
    identified: bool = True,
    account_name: str | None = None,
    status_option: str = "securable",
) -> str | None:
    """Build a fallback PoE2 trade URL matching only item and seller account."""
    resolved = _resolve_trade_target(search_url, league, item_name, base_type, account_name)
    if resolved is None:
        return None
    origin, is_poe2_domain, league_clean, name_clean, base_clean, acct_clean = resolved
    query = _build_base_query(name_clean, base_clean, identified, status_option, [])
    if acct_clean:
        query["filters"] = {"trade_filters": {"filters": {"account": {"input": acct_clean}}}}
    return _encode_trade_url(origin, is_poe2_domain, league_clean, query)
