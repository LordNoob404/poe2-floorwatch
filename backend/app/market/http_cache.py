"""Polite httpx GET helper with ETag/If-None-Match SQLite caching."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

import httpx

logger = logging.getLogger(__name__)
USER_AGENT = "poe2-floorwatch/1.0 (local personal tool)"
DEFAULT_TIMEOUT = 8.0
DEFAULT_HEADERS = {"User-Agent": USER_AGENT, "Accept": "application/json"}


@dataclass(frozen=True)
class CachedResponse:
    data: Any
    stale: bool
    from_cache: bool
    status_code: int
    fetched_at: str | None
    etag: str | None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _is_fresh(fetched_at: str | None, ttl_hours: float) -> bool:
    dt = _parse_iso_utc(fetched_at) if ttl_hours > 0.0 else None
    return dt is not None and (datetime.now(timezone.utc) - dt).total_seconds() < ttl_hours * 3600.0


def _decode_cached(cached: dict[str, Any] | None) -> tuple[Any, bool]:
    raw = cached.get("payload_json") if cached else None
    if not isinstance(raw, str):
        return None, False
    try:
        return json.loads(raw), True
    except (TypeError, ValueError):
        return None, False


def _build_cache_key(url: str, cache_key: str | None, params: dict[str, Any] | None) -> str:
    if cache_key:
        return cache_key
    return f"{url}?{urlencode(sorted(params.items()))}" if params else url


async def fetch_json_cached(
    repo: Any,
    url: str,
    *,
    cache_key: str | None = None,
    params: dict[str, Any] | None = None,
    ttl_hours: float = 4.0,
    force: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
    transport: httpx.AsyncBaseTransport | None = None,
    client: httpx.AsyncClient | None = None,
) -> CachedResponse | None:
    """GET JSON with ETag conditional caching, TTL check, 304 refresh, and stale fallback."""
    key = _build_cache_key(url, cache_key, params)
    cached = repo.get_static_cache(key) if repo is not None else None
    cached_data, has_valid = _decode_cached(cached)
    cached_etag = str(cached["etag"]) if cached and cached.get("etag") else None

    if not force and has_valid and _is_fresh(cached.get("fetched_at"), ttl_hours):
        return CachedResponse(cached_data, False, True, 200, cached.get("fetched_at"), cached_etag)

    headers = dict(DEFAULT_HEADERS)
    if has_valid and cached_etag:
        headers["If-None-Match"] = cached_etag

    owns_client = client is None
    http = client or httpx.AsyncClient(headers=DEFAULT_HEADERS, timeout=timeout, transport=transport)
    try:
        resp = await http.get(url, params=params, headers=headers, timeout=timeout)
        now_iso = utc_now_iso()
        if resp.status_code == 304 and has_valid:
            new_etag = resp.headers.get("etag") or cached_etag
            if repo is not None:
                repo.save_static_cache(key, new_etag, cached["payload_json"], now_iso)
            return CachedResponse(cached_data, False, True, 304, now_iso, new_etag)
        resp.raise_for_status()
        payload = resp.json()
        new_etag = resp.headers.get("etag")
        if repo is not None:
            repo.save_static_cache(key, new_etag, json.dumps(payload), now_iso)
        return CachedResponse(payload, False, False, resp.status_code, now_iso, new_etag)
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        logger.warning("Cached GET failed for %s: %s", url, exc)
        if has_valid:
            return CachedResponse(cached_data, True, True, 0, cached.get("fetched_at"), cached_etag)
        return None
    finally:
        if owns_client:
            await http.aclose()
