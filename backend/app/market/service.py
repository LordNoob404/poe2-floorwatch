"""Coordinator for poe.ninja, poe2scout, GGG static metadata, and rune valuation."""

from __future__ import annotations

import logging
from typing import Any

import httpx

from app.features.corruption import MULTI_BASE_UNIQUES, parse_unique_variant_key
from app.market.ggg_static import GGGStaticCache
from app.market.http_cache import DEFAULT_HEADERS, DEFAULT_TIMEOUT
from app.market.ninja_items import fetch_ninja_exchange_priors, fetch_ninja_unique_priors
from app.market.poe2scout_market import fetch_scout_item_prior
from app.market.rune_valuer import RUNE_CATEGORIES, RuneValuer
from app.schemas_v2 import MarketPriorSummary, MarketStatusResponse

logger = logging.getLogger(__name__)
MAX_WATCHLIST_SCOUT_REFRESH = 25


def _merge_prior_rows(
    item_key: str, rows: list[dict[str, Any]], reference_p50_exalt: float | None = None
) -> MarketPriorSummary | None:
    if not rows:
        return None
    ninja = next(
        (r for r in rows if r.get("source") == "poe.ninja" and r.get("category") not in RUNE_CATEGORIES),
        next((r for r in rows if r.get("source") == "poe.ninja"), None),
    )
    scout = next((r for r in rows if r.get("source") == "poe2scout"), None)
    base = ninja or scout or rows[0]

    def _pick(field: str, prefer_scout: bool = False) -> Any:
        first, second = (scout, ninja) if prefer_scout else (ninja, scout)
        if first and first.get(field) is not None:
            return first[field]
        return second[field] if second and second.get(field) is not None else base.get(field)

    primary_exalt = _pick("primary_exalt")
    sources = [s for s, r in (("poe.ninja", ninja), ("poe2scout", scout)) if r is not None]
    fetched = [str(r["fetched_at"]) for r in rows if r.get("fetched_at")]
    spark = scout["sparkline"] if (scout and scout.get("sparkline")) else (ninja["sparkline"] if ninja else base.get("sparkline") or [])
    disc = (
        round(((reference_p50_exalt - primary_exalt) / primary_exalt) * 100.0, 2)
        if (primary_exalt and primary_exalt > 0.0 and reference_p50_exalt and reference_p50_exalt > 0.0)
        else None
    )
    return MarketPriorSummary(
        league=str(base["league"]), source="+".join(sources) if sources else str(base.get("source") or "unknown"),
        category=str(base["category"]), item_key=item_key, primary_exalt=primary_exalt,
        volume_exalt=_pick("volume_exalt", prefer_scout=True), listing_count=_pick("listing_count"),
        trend_7d_pct=_pick("trend_7d_pct", prefer_scout=True), sparkline=list(spark),
        fetched_at=max(fetched) if fetched else None, discrepancy_pct=disc,
    )


class MarketService:
    """High-level coordinator for external market priors, static metadata, and rune pricing."""

    def __init__(self, repo: Any, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.repo = repo
        self.transport = transport
        self.ggg_static = GGGStaticCache(repo)
        self.rune_valuer = RuneValuer(repo)

    def value_runes(self, league: str, rune_names: list[str]) -> float | None:
        return self.rune_valuer.value_runes(league, rune_names)

    async def refresh_item_prior(
        self, league: str, item_name: str, base_type: str = "", *,
        force: bool = False, client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any] | None:
        """Fetch & persist a single unique's poe2scout DailyStatsHistory prior."""
        try:
            row = await fetch_scout_item_prior(
                self.repo, league, item_name, base_type, force=force, transport=self.transport, client=client
            )
            if row is not None:
                self.repo.upsert_market_priors([row])
            return row
        except Exception as exc:  # noqa: BLE001 - never block caller
            logger.warning("poe2scout refresh failed for %s (%s): %s", item_name, league, exc)
            return None

    async def refresh_market_data(self, league: str, force: bool = False) -> MarketStatusResponse:
        """Refresh poe.ninja runes/uniques, GGG static data, and active watchlist poe2scout priors."""
        fx_snap = self.repo.get_fx_rates(league) if hasattr(self.repo, "get_fx_rates") else None
        fx_rates = fx_snap.rates if fx_snap is not None else None
        div_ex = fx_rates.get("divine") if fx_rates else None

        async with httpx.AsyncClient(headers=DEFAULT_HEADERS, timeout=DEFAULT_TIMEOUT, transport=self.transport) as client:
            for label, coro in (
                ("exchange", fetch_ninja_exchange_priors(self.repo, league, force=force, fallback_divine_exalt=div_ex, client=client)),
                ("uniques", fetch_ninja_unique_priors(self.repo, league, force=force, fx_rates=fx_rates, client=client)),
            ):
                try:
                    rows = await coro
                    if rows:
                        self.repo.upsert_market_priors(rows)
                except Exception as exc:  # noqa: BLE001 - best-effort refresh
                    logger.warning("poe.ninja %s refresh skipped for %s: %s", label, league, exc)
            try:
                await self.ggg_static.refresh(force=force, client=client)
            except Exception as exc:  # noqa: BLE001 - best-effort refresh
                logger.warning("GGG static refresh skipped: %s", exc)
            try:
                seen: set[str] = set()
                for wl in (self.repo.list_watchlists() if hasattr(self.repo, "list_watchlists") else []):
                    if len(seen) >= MAX_WATCHLIST_SCOUT_REFRESH:
                        break
                    name = (wl.item_name or "").strip()
                    if wl.league.strip().lower() != league.strip().lower() or not name or not str(wl.item_group or "").startswith("unique:"):
                        continue
                    nm_low, bt_low = parse_unique_variant_key(name, item_group=wl.item_group)
                    key = f"{nm_low}|{bt_low}" if bt_low else nm_low
                    if key not in seen:
                        seen.add(key)
                        await self.refresh_item_prior(league, name, bt_low or "", force=force, client=client)
            except Exception as exc:  # noqa: BLE001 - best-effort refresh
                logger.warning("Active watchlist scout refresh skipped for %s: %s", league, exc)

        self.rune_valuer.invalidate(league)
        return self.get_status(league)

    def get_item_prior(
        self,
        league: str,
        item_name: str,
        reference_p50_exalt: float | None = None,
        *,
        base_type: str = "",
        item_group: str | None = None,
    ) -> MarketPriorSummary | None:
        raw_key = str(item_name or "").strip().lower()
        if not raw_key:
            return None
        nm_low, bt_low = parse_unique_variant_key(item_name, item_group=item_group, base_type=base_type)
        if nm_low and bt_low:
            vkey = f"{nm_low}|{bt_low}"
            if (rows := self.repo.get_market_priors(league, item_key=vkey)):
                return _merge_prior_rows(vkey, rows, reference_p50_exalt)
            if nm_low in MULTI_BASE_UNIQUES:
                return None  # Never compare Emerald against a stale collapsed Ruby row!
        lookup_key = nm_low or raw_key
        return _merge_prior_rows(lookup_key, self.repo.get_market_priors(league, item_key=lookup_key), reference_p50_exalt)

    def list_priors(self, league: str, item_name: str | None = None) -> list[MarketPriorSummary]:
        if item_name and item_name.strip():
            merged = self.get_item_prior(league, item_name)
            return [merged] if merged is not None else []
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in self.repo.get_market_priors(league):
            grouped.setdefault(str(row["item_key"]), []).append(row)
        return [s for k in sorted(grouped) if (s := _merge_prior_rows(k, grouped[k])) is not None]

    def get_status(self, league: str) -> MarketStatusResponse:
        rows = self.repo.get_market_priors(league)
        ninja_runes = sum(1 for r in rows if r.get("source") == "poe.ninja" and r.get("category") in RUNE_CATEGORIES)
        ninja_items = sum(1 for r in rows if r.get("source") == "poe.ninja" and r.get("category") not in RUNE_CATEGORIES)
        scout_priors = sum(1 for r in rows if r.get("source") == "poe2scout")
        times = [str(r["fetched_at"]) for r in rows if r.get("fetched_at")]
        static_stats, static_filters = self.ggg_static.cache_status()
        if (static_ts := self.ggg_static.latest_fetched_at()):
            times.append(static_ts)
        return MarketStatusResponse(
            league=league, ninja_items_count=ninja_items, ninja_runes_count=ninja_runes,
            poe2scout_priors_count=scout_priors, static_stats_cached=static_stats,
            static_filters_cached=static_filters, last_refresh_at=max(times) if times else None,
        )
