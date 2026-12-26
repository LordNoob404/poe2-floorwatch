"""FX rate providers and pure response parsers for poe.ninja and poe2scout."""

from __future__ import annotations

import math
from typing import Any
from urllib.parse import quote

import httpx

from app.fx.slugs import canonicalize_slug

USER_AGENT = "poe2-floorwatch/1.0 (local personal tool)"
DEFAULT_TIMEOUT = 5.0
DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/json",
}
EXALTED_VOLUME_SENTINEL = 1e9


def _as_positive_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num <= 0:
        return None
    return num


def _as_non_negative_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num < 0:
        return None
    return num


def parse_poeninja_overview(
    payload: dict[str, Any],
    league: str | None = None,  # noqa: ARG001 - kept for signature parity
) -> tuple[dict[str, float], dict[str, float]]:
    """Parse a poe.ninja Currency overview JSON payload into Exalt-denominated rates & volumes."""
    if not isinstance(payload, dict):
        raise ValueError("poe.ninja payload must be a JSON object")

    core = payload.get("core")
    lines = payload.get("lines")
    if not isinstance(core, dict) or not isinstance(lines, list):
        raise ValueError("poe.ninja payload missing required 'core' object or 'lines' list")

    items_list = payload.get("items")
    items_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(items_list, list):
        for item in items_list:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                items_by_id[item["id"]] = item

    raw_primary = core.get("primary")
    core_primary = canonicalize_slug(raw_primary) or (
        raw_primary.strip().lower() if isinstance(raw_primary, str) else ""
    )

    primary_to_exalt: float | None = None
    if core_primary == "exalted":
        primary_to_exalt = 1.0
    else:
        core_rates = core.get("rates")
        if isinstance(core_rates, dict):
            primary_to_exalt = _as_positive_float(core_rates.get("exalted"))

        if primary_to_exalt is None:
            for line in lines:
                if not isinstance(line, dict):
                    continue
                line_id = line.get("id")
                item_meta = items_by_id.get(line_id, {}) if isinstance(line_id, str) else {}
                slug = (
                    canonicalize_slug(line_id)
                    or canonicalize_slug(item_meta.get("detailsId"))
                    or canonicalize_slug(item_meta.get("name"))
                )
                if slug == "exalted":
                    exalt_in_primary = _as_positive_float(line.get("primaryValue"))
                    if exalt_in_primary is not None:
                        primary_to_exalt = 1.0 / exalt_in_primary
                    break

    if primary_to_exalt is None or primary_to_exalt <= 0:
        raise ValueError("Unable to determine exalted conversion rate from poe.ninja overview")

    rates: dict[str, float] = {}
    volumes: dict[str, float] = {}

    for line in lines:
        if not isinstance(line, dict):
            continue
        line_id = line.get("id")
        item_meta = items_by_id.get(line_id, {}) if isinstance(line_id, str) else {}
        slug = (
            canonicalize_slug(line_id)
            or canonicalize_slug(item_meta.get("detailsId"))
            or canonicalize_slug(item_meta.get("name"))
        )
        if not slug:
            continue

        primary_val = _as_positive_float(line.get("primaryValue"))
        if primary_val is None:
            continue

        exalt_value = primary_val * primary_to_exalt
        vol_primary = _as_non_negative_float(line.get("volumePrimaryValue"))
        volume_exalt = vol_primary * primary_to_exalt if vol_primary is not None else 0.0

        rates[slug] = exalt_value
        volumes[slug] = volume_exalt

    # Always anchor exalted == 1.0 (with high volume sentinel) and core primary currency.
    rates["exalted"] = 1.0
    volumes["exalted"] = max(volumes.get("exalted", 0.0), EXALTED_VOLUME_SENTINEL)
    if core_primary and core_primary != "exalted":
        rates[core_primary] = primary_to_exalt
        volumes.setdefault(core_primary, EXALTED_VOLUME_SENTINEL)

    return rates, volumes


def parse_poe2scout_currencies(
    payload: dict[str, Any],
    league: str | None = None,  # noqa: ARG001 - kept for signature parity
) -> tuple[dict[str, float], dict[str, float]]:
    """Parse a poe2scout Currencies/ByCategory PascalCase JSON payload into Exalt rates & volumes."""
    if not isinstance(payload, dict):
        raise ValueError("poe2scout payload must be a JSON object")

    items = payload.get("Items")
    if not isinstance(items, list):
        raise ValueError("poe2scout payload missing required 'Items' list")

    rates: dict[str, float] = {}
    volumes: dict[str, float] = {}

    for item in items:
        if not isinstance(item, dict):
            continue
        slug = canonicalize_slug(item.get("ApiId")) or canonicalize_slug(item.get("Text"))
        if not slug:
            continue

        price = _as_positive_float(item.get("CurrentPrice"))
        if price is None:
            continue

        qty = _as_non_negative_float(item.get("CurrentQuantity"))
        volume_exalt = qty * price if qty is not None else 0.0

        rates[slug] = price
        volumes[slug] = volume_exalt

    rates["exalted"] = 1.0
    volumes["exalted"] = max(volumes.get("exalted", 0.0), EXALTED_VOLUME_SENTINEL)

    return rates, volumes


def _resolve_league_name(
    leagues: list[dict[str, Any]],
    requested: str | None,
    name_keys: tuple[str, ...],
    current_flag: str | None = None,
) -> str | None:
    if not leagues:
        return requested

    if requested:
        req_lower = requested.strip().lower()
        for entry in leagues:
            if not isinstance(entry, dict):
                continue
            for key in name_keys:
                val = entry.get(key)
                if isinstance(val, str) and val.strip().lower() == req_lower:
                    return val

    if current_flag:
        for entry in leagues:
            if isinstance(entry, dict) and entry.get(current_flag):
                for key in name_keys:
                    val = entry.get(key)
                    if isinstance(val, str) and val.strip():
                        return val

    first = leagues[0]
    if isinstance(first, dict):
        for key in name_keys:
            val = first.get(key)
            if isinstance(val, str) and val.strip():
                return val

    return requested


class PoeNinjaProvider:
    """Primary FX provider backed by poe.ninja PoE2 exchange economy endpoints."""

    name = "poe.ninja"
    LEAGUES_URL = "https://poe.ninja/poe2/api/economy/leagues"
    OVERVIEW_URL = "https://poe.ninja/poe2/api/economy/exchange/current/overview"

    async def fetch_leagues(self, client: httpx.AsyncClient) -> list[dict[str, Any]]:
        resp = await client.get(
            self.LEAGUES_URL,
            headers=DEFAULT_HEADERS,
            timeout=DEFAULT_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list):
            raise ValueError("poe.ninja leagues response must be a list")
        return data

    async def resolve_league(self, client: httpx.AsyncClient, requested: str | None) -> str:
        leagues = await self.fetch_leagues(client)
        resolved = _resolve_league_name(leagues, requested, ("name", "id"))
        if not resolved:
            raise ValueError("poe.ninja returned no leagues")
        return resolved

    async def fetch_rates(
        self,
        client: httpx.AsyncClient,
        league: str,
    ) -> tuple[dict[str, float], dict[str, float]]:
        resp = await client.get(
            self.OVERVIEW_URL,
            params={"league": league, "type": "Currency"},
            headers=DEFAULT_HEADERS,
            timeout=DEFAULT_TIMEOUT,
        )
        resp.raise_for_status()
        return parse_poeninja_overview(resp.json(), league)


class Poe2ScoutProvider:
    """Fallback FX provider backed by poe2scout PascalCase currency endpoints."""

    name = "poe2scout"
    LEAGUES_URL = "https://api.poe2scout.com/poe2/Leagues"
    CURRENCIES_URL_TEMPLATE = (
        "https://api.poe2scout.com/poe2/Leagues/{league}/Currencies/ByCategory"
    )

    async def fetch_leagues(self, client: httpx.AsyncClient) -> list[dict[str, Any]]:
        resp = await client.get(
            self.LEAGUES_URL,
            headers=DEFAULT_HEADERS,
            timeout=DEFAULT_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list):
            raise ValueError("poe2scout leagues response must be a list")
        return data

    async def resolve_league(self, client: httpx.AsyncClient, requested: str | None) -> str:
        leagues = await self.fetch_leagues(client)
        resolved = _resolve_league_name(
            leagues,
            requested,
            ("Value", "ShortName"),
            current_flag="IsCurrent",
        )
        if not resolved:
            raise ValueError("poe2scout returned no leagues")
        return resolved

    async def fetch_rates(
        self,
        client: httpx.AsyncClient,
        league: str,
    ) -> tuple[dict[str, float], dict[str, float]]:
        url = self.CURRENCIES_URL_TEMPLATE.format(league=quote(league, safe=""))
        resp = await client.get(
            url,
            params={"category": "currency", "perPage": 100},
            headers=DEFAULT_HEADERS,
            timeout=DEFAULT_TIMEOUT,
        )
        resp.raise_for_status()
        first_page = resp.json()
        if not isinstance(first_page, dict):
            raise ValueError("poe2scout payload must be a JSON object")
        items = first_page.get("Items")
        if not isinstance(items, list):
            raise ValueError("poe2scout payload missing required 'Items' list")

        all_items: list[Any] = list(items)
        try:
            total_pages = int(first_page.get("Pages", 1) or 1)
        except (TypeError, ValueError):
            total_pages = 1
        try:
            current_page = int(first_page.get("CurrentPage", 1) or 1)
        except (TypeError, ValueError):
            current_page = 1

        max_page = min(total_pages, 5)
        if total_pages > 1 and max_page > current_page:
            start_page = max(2, current_page + 1)
            for page in range(start_page, max_page + 1):
                page_resp = await client.get(
                    url,
                    params={"category": "currency", "perPage": 100, "page": page},
                    headers=DEFAULT_HEADERS,
                    timeout=DEFAULT_TIMEOUT,
                )
                page_resp.raise_for_status()
                page_data = page_resp.json()
                if isinstance(page_data, dict) and isinstance(page_data.get("Items"), list):
                    all_items.extend(page_data["Items"])

        return parse_poe2scout_currencies({"Items": all_items}, league)
