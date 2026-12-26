"""FX rate caching, provider fallback, and Exalted Orb normalization service."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import weakref
from datetime import datetime, timezone
from typing import Any

import httpx

from app.db.repository import Repository
from app.fx.providers import (
    DEFAULT_HEADERS,
    DEFAULT_TIMEOUT,
    EXALTED_VOLUME_SENTINEL,
    Poe2ScoutProvider,
    PoeNinjaProvider,
)
from app.fx.slugs import canonicalize_slug
from app.schemas import FXSnapshot

logger = logging.getLogger(__name__)

MIN_LIQUID_VOLUME_EXALT = 50.0


def _clamp_ttl_hours(value: float) -> float:
    return max(1.0, min(24.0, value))


def _resolve_ttl_hours(explicit: float | None) -> float:
    if explicit is not None:
        return _clamp_ttl_hours(float(explicit))
    raw_env = os.environ.get("FX_TTL_HOURS")
    if raw_env is None or not raw_env.strip():
        return 4.0
    try:
        return _clamp_ttl_hours(float(raw_env))
    except ValueError:
        logger.warning("Invalid FX_TTL_HOURS=%r; defaulting to 4.0", raw_env)
        return 4.0


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class FXService:
    """Manages FX rate fetching with primary/fallback providers, SQLite cache, and normalization."""

    def __init__(
        self,
        repo: Repository,
        primary_provider: Any = None,
        fallback_provider: Any = None,
        ttl_hours: float | None = None,
    ) -> None:
        self.repo = repo
        self.primary_provider = primary_provider or PoeNinjaProvider()
        self.fallback_provider = fallback_provider or Poe2ScoutProvider()
        self.ttl_hours = _resolve_ttl_hours(ttl_hours)
        self._cache: dict[str, FXSnapshot] = {}
        self._loop_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
            weakref.WeakKeyDictionary()
        )

    def _get_refresh_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._loop_locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            self._loop_locks[loop] = lock
        return lock

    def _is_snapshot_stale(self, snapshot: FXSnapshot | None) -> bool:
        if snapshot is None or not snapshot.fetched_at or not snapshot.rates:
            return True
        fetched_dt = _parse_iso_utc(snapshot.fetched_at)
        if fetched_dt is None:
            return True
        age_seconds = (datetime.now(timezone.utc) - fetched_dt).total_seconds()
        return age_seconds >= self.ttl_hours * 3600.0

    def _load_cached(self, league: str | None) -> FXSnapshot | None:
        if league:
            key = league.strip().lower()
            cached = self._cache.get(key)
            if cached is not None:
                return cached
            from_db = self.repo.get_fx_rates(league)
            if from_db is not None:
                self._cache[key] = from_db
                self._cache[from_db.league.strip().lower()] = from_db
                return from_db
            return None

        any_league = self.repo.get_any_fx_league()
        if any_league:
            return self._load_cached(any_league)
        if self._cache:
            return next(iter(self._cache.values()))
        return None

    def get_snapshot(self, league: str | None = None) -> FXSnapshot:
        """Return the cached FX snapshot for league with accurate staleness flag."""
        snap = self._load_cached(league)
        if snap is not None:
            return snap.model_copy(update={"stale": self._is_snapshot_stale(snap)})

        resolved_league = league or self.repo.get_any_fx_league() or "Standard"
        return FXSnapshot(
            league=resolved_league,
            fetched_at=None,
            stale=True,
            provider=None,
            rates={"exalted": 1.0},
            volumes={"exalted": EXALTED_VOLUME_SENTINEL},
        )

    def is_stale(self, league: str | None = None) -> bool:
        """Return True if no fresh FX snapshot exists for league (or any league when None)."""
        snap = self._load_cached(league)
        return self._is_snapshot_stale(snap)

    async def _try_provider(
        self,
        provider: Any,
        client: httpx.AsyncClient,
        league: str | None,
    ) -> tuple[str, dict[str, float], dict[str, float]]:
        target_league = league
        if not target_league:
            if hasattr(provider, "resolve_league"):
                target_league = await provider.resolve_league(client, None)
            elif hasattr(provider, "fetch_leagues"):
                leagues = await provider.fetch_leagues(client)
                if leagues and isinstance(leagues[0], dict):
                    target_league = str(
                        leagues[0].get("name")
                        or leagues[0].get("Value")
                        or leagues[0].get("id")
                        or ""
                    )
            if not target_league:
                raise ValueError(f"Provider {getattr(provider, 'name', 'unknown')} returned no league")

        rates, volumes = await provider.fetch_rates(client, target_league)
        if not isinstance(rates, dict) or not rates:
            raise ValueError("Provider returned empty FX rates")
        return target_league, rates, volumes

    async def refresh_if_stale(
        self,
        league: str | None = None,
        force: bool = False,
    ) -> FXSnapshot:
        """Refresh FX rates from primary (poe.ninja) or fallback (poe2scout).

        Serialized per event loop via asyncio.Lock. Never raises on network/provider
        errors; returns cached SQLite snapshot marked stale=True.
        """
        async with self._get_refresh_lock():
            target_league = league.strip() if isinstance(league, str) and league.strip() else None
            if target_league is None:
                target_league = self.repo.get_any_fx_league()

            if not force and target_league:
                existing = self._load_cached(target_league)
                if existing is not None and not self._is_snapshot_stale(existing):
                    return existing.model_copy(update={"stale": False})

            providers = [self.primary_provider, self.fallback_provider]
            async with httpx.AsyncClient(headers=DEFAULT_HEADERS, timeout=DEFAULT_TIMEOUT) as client:
                for provider in providers:
                    if provider is None:
                        continue
                    provider_name = str(getattr(provider, "name", provider.__class__.__name__))
                    try:
                        resolved_league, rates, volumes = await self._try_provider(
                            provider, client, target_league
                        )
                        # Guarantee exalted anchor is always present.
                        rates = dict(rates)
                        volumes = dict(volumes)
                        rates["exalted"] = 1.0
                        volumes["exalted"] = max(volumes.get("exalted", 0.0), EXALTED_VOLUME_SENTINEL)

                        fetched_at = _utc_now_iso()
                        self.repo.save_fx_rates(
                            league=resolved_league,
                            provider=provider_name,
                            fetched_at=fetched_at,
                            rates=rates,
                            volumes=volumes,
                        )
                        snap = FXSnapshot(
                            league=resolved_league,
                            fetched_at=fetched_at,
                            stale=False,
                            provider=provider_name,
                            rates=rates,
                            volumes=volumes,
                        )
                        self._cache[resolved_league.strip().lower()] = snap
                        if target_league:
                            self._cache[target_league.strip().lower()] = snap
                        return snap
                    except Exception as exc:  # noqa: BLE001 - intentional graceful fallback
                        logger.warning(
                            "FX provider %s failed for league=%r: %s",
                            provider_name,
                            target_league,
                            exc,
                        )

            fallback_snap = self._load_cached(target_league)
            if fallback_snap is not None:
                return fallback_snap.model_copy(update={"stale": True})

            return FXSnapshot(
                league=target_league or "Standard",
                fetched_at=None,
                stale=True,
                provider=None,
                rates={"exalted": 1.0},
                volumes={"exalted": EXALTED_VOLUME_SENTINEL},
            )

    def normalize(
        self,
        league: str,
        amount: float | None,
        currency: str | None,
    ) -> tuple[float | None, str]:
        """Convert (amount, currency) into Exalted Orbs.

        Returns (price_exalt, fx_status) where fx_status is 'ok', 'missing_price', or 'quarantined'.
        """
        if amount is None or not currency or (isinstance(currency, str) and not currency.strip()):
            return None, "missing_price"

        if isinstance(amount, bool):
            return None, "quarantined"
        try:
            num_amount = float(amount)
        except (TypeError, ValueError):
            return None, "quarantined"
        if not math.isfinite(num_amount) or num_amount < 0:
            return None, "quarantined"

        slug = canonicalize_slug(currency)
        if slug is None:
            return None, "quarantined"

        if slug == "exalted":
            return num_amount, "ok"

        snap = self._load_cached(league)
        if snap is None:
            return None, "quarantined"

        exalt_value = snap.rates.get(slug)
        if exalt_value is None or not math.isfinite(exalt_value) or exalt_value <= 0:
            return None, "quarantined"

        volume_exalt = snap.volumes.get(slug)
        if volume_exalt is not None and volume_exalt < MIN_LIQUID_VOLUME_EXALT:
            return None, "quarantined"

        return num_amount * float(exalt_value), "ok"
