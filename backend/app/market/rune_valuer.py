"""Socketed Rune / Soul Core / Idol Exalt valuer backed by market_priors."""

from __future__ import annotations

import math
from typing import Any

RUNE_CATEGORIES: frozenset[str] = frozenset({"Runes", "SoulCores", "Idols"})


class RuneValuer:
    """Matches lower-cased rune/soul-core/idol names against poe.ninja market_priors."""

    def __init__(self, repo: Any) -> None:
        self.repo = repo
        self._cache: dict[str, tuple[int, dict[str, tuple[float, str]]]] = {}

    def invalidate(self, league: str | None = None) -> None:
        if league is None:
            self._cache.clear()
        else:
            self._cache.pop(league.strip().lower(), None)

    def _current_version(self) -> int:
        return int(getattr(self.repo, "_market_priors_version", 0))

    def _get_league_index(self, league: str) -> dict[str, tuple[float, str]]:
        lk = (league or "").strip().lower()
        if not lk or self.repo is None:
            return {}
        version = self._current_version()
        cached = self._cache.get(lk)
        if cached is not None and cached[0] == version:
            return cached[1]

        index: dict[str, tuple[float, str]] = {}
        rows = self.repo.get_market_priors(league, source="poe.ninja")
        for row in rows:
            if row.get("category") not in RUNE_CATEGORIES:
                continue
            price = row.get("primary_exalt")
            if price is None or isinstance(price, bool):
                continue
            val = float(price)
            if not math.isfinite(val) or val <= 0.0:
                continue
            source = str(row.get("source") or "poe.ninja")
            entry = (val, source)
            key = str(row.get("item_key") or "").strip().lower()
            if key:
                index[key] = entry
            meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
            for alias_key in ("name", "id", "details_id"):
                alias = str(meta.get(alias_key) or "").strip().lower()
                if alias:
                    index.setdefault(alias, entry)

        self._cache[lk] = (version, index)
        return index

    def get_rune_price_exalt(self, league: str, rune_name: str) -> tuple[float | None, str | None]:
        """Return (exalt_value, source) for a single rune/soul-core/idol name."""
        key = str(rune_name or "").strip().lower()
        if not key:
            return (None, None)
        hit = self._get_league_index(league).get(key)
        return hit if hit is not None else (None, None)

    def value_runes(self, league: str, rune_names: list[str]) -> float | None:
        """Sum matched Exalt values across rune_names; returns None if none matched."""
        if not rune_names:
            return None
        index = self._get_league_index(league)
        if not index:
            return None
        total = 0.0
        matched = 0
        for name in rune_names:
            key = str(name or "").strip().lower()
            if not key:
                continue
            hit = index.get(key)
            if hit is not None:
                total += hit[0]
                matched += 1
        if matched == 0:
            return None
        return round(total, 4)
