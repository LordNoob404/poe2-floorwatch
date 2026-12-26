"""Cached GGG trade2 static metadata (data/stats and data/filters)."""

from __future__ import annotations

import json
from typing import Any

import httpx

from app.market.http_cache import fetch_json_cached

STATS_URL = "https://www.pathofexile.com/api/trade2/data/stats"
FILTERS_URL = "https://www.pathofexile.com/api/trade2/data/filters"
STATS_CACHE_KEY = "ggg_static:stats"
FILTERS_CACHE_KEY = "ggg_static:filters"


def _index_stats(payload: Any) -> dict[str, str]:
    labels: dict[str, str] = {}
    for group in (payload.get("result") if isinstance(payload, dict) else None) or []:
        if not isinstance(group, dict):
            continue
        for entry in group.get("entries") or []:
            eid = str(entry.get("id") or "").strip() if isinstance(entry, dict) else ""
            text = str(entry.get("text") or "").strip() if isinstance(entry, dict) else ""
            if not eid or not text:
                continue
            labels[eid] = labels[eid.lower()] = text
            if "." in eid:
                suffix = eid.split(".", 1)[1]
                labels.setdefault(suffix, text)
                labels.setdefault(suffix.lower(), text)
    return labels


def _index_filters(payload: Any) -> dict[str, set[str]]:
    indexed: dict[str, set[str]] = {}
    for group in (payload.get("result") if isinstance(payload, dict) else None) or []:
        gid = str(group.get("id") or "").strip() if isinstance(group, dict) else ""
        if not gid:
            continue
        fids = indexed.setdefault(gid, set())
        for flt in group.get("filters") or []:
            if isinstance(flt, dict) and flt.get("id"):
                fids.add(str(flt["id"]).strip())
    return indexed


class GGGStaticCache:
    """In-memory index over GGG trade2/data/stats and data/filters backed by SQLite cache."""

    def __init__(self, repo: Any, ttl_hours: float = 24.0) -> None:
        self.repo = repo
        self.ttl_hours = float(ttl_hours)
        self._stat_labels: dict[str, str] = {}
        self._filter_ids: dict[str, set[str]] = {}
        self._loaded = False

    def _hydrate_from_repo(self) -> None:
        if self._loaded or self.repo is None:
            return
        self._loaded = True
        for key, setter in (
            (STATS_CACHE_KEY, lambda d: setattr(self, "_stat_labels", _index_stats(d))),
            (FILTERS_CACHE_KEY, lambda d: setattr(self, "_filter_ids", _index_filters(d))),
        ):
            row = self.repo.get_static_cache(key)
            if row and isinstance(row.get("payload_json"), str):
                try:
                    setter(json.loads(row["payload_json"]))
                except (TypeError, ValueError):
                    pass

    async def refresh(
        self, *, force: bool = False,
        transport: httpx.AsyncBaseTransport | None = None, client: httpx.AsyncClient | None = None,
    ) -> tuple[bool, bool]:
        """Refresh GGG stats and filters with 24h TTL + ETag caching."""
        stats = await fetch_json_cached(
            self.repo, STATS_URL, cache_key=STATS_CACHE_KEY,
            ttl_hours=self.ttl_hours, force=force, transport=transport, client=client,
        )
        filters = await fetch_json_cached(
            self.repo, FILTERS_URL, cache_key=FILTERS_CACHE_KEY,
            ttl_hours=self.ttl_hours, force=force, transport=transport, client=client,
        )
        self._loaded = True
        if stats and isinstance(stats.data, dict):
            self._stat_labels = _index_stats(stats.data)
        if filters and isinstance(filters.data, dict):
            self._filter_ids = _index_filters(filters.data)
        return (stats is not None, filters is not None)

    def get_stat_label(self, stat_hash: str) -> str | None:
        """Resolve a trade2 stat hash (with or without type prefix) to display text."""
        self._hydrate_from_repo()
        key = str(stat_hash or "").strip()
        if not key:
            return None
        hit = self._stat_labels.get(key) or self._stat_labels.get(key.lower())
        if hit is not None:
            return hit
        if "." in key:
            suffix = key.split(".", 1)[1]
            return self._stat_labels.get(suffix) or self._stat_labels.get(suffix.lower())
        return None

    def has_filter(self, group_id: str, filter_id: str) -> bool:
        """Return True if filter_id exists inside trade2 filter group_id."""
        self._hydrate_from_repo()
        gid, fid = str(group_id or "").strip(), str(filter_id or "").strip()
        return bool(gid and fid and fid in self._filter_ids.get(gid, set()))

    def cache_status(self) -> tuple[bool, bool]:
        if self.repo is None:
            return (bool(self._stat_labels), bool(self._filter_ids))
        return (
            self.repo.get_static_cache(STATS_CACHE_KEY) is not None,
            self.repo.get_static_cache(FILTERS_CACHE_KEY) is not None,
        )

    def latest_fetched_at(self) -> str | None:
        if self.repo is None:
            return None
        times = [
            str(row["fetched_at"]) for k in (STATS_CACHE_KEY, FILTERS_CACHE_KEY)
            if (row := self.repo.get_static_cache(k)) and row.get("fetched_at")
        ]
        return max(times) if times else None
