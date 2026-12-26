"""Listing parsing, seller deduplication, and bound helpers for Pareto scoring."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.schemas import ExtractedItem

_MIN_BUCKET_COMPARABLES = 3
_MIN_SOFT_BUCKET_COMPARABLES = 5
_RECENCY_HOURS = 72.0
_TOLERANCE_FRAC = 0.02
_SOFT_UTILITY_FRAC = 0.95
_OUTLIER_TRIM_MIN_SELECTED = 5
_OUTLIER_TRIM_RATIO = 0.65
_DOUBLE_OUTLIER_TRIM_MIN_SELECTED = 8
_DOUBLE_OUTLIER_TRIM_RATIO = 0.45


@dataclass(slots=True)
class _ParsedListing:
    listing_id: str
    price_exalt: float
    indexed_ts: float | None
    fallback_age_hours: float
    skill: int
    sock: int
    corr: bool
    primary_enc: str
    mod_values: dict[str, float]
    mod_bounds: dict[str, tuple[float, float]]
    account_name: str | None = None
    identified: bool = True
    empty_socket_count: int = 0
    socketed_value_exalt: float | None = None
    net_price_exalt: float | None = None


def canonical_enchant_key(enchant_hashes: list[str] | None) -> str:
    """Build order-independent canonical enchant key ('none', single hash, or 'h1+h2')."""
    if not enchant_hashes:
        return "none"
    uniq = sorted(dict.fromkeys(str(h) for h in enchant_hashes if h))
    if not uniq:
        return "none"
    return uniq[0] if len(uniq) == 1 else "+".join(uniq[:2])


def make_bucket_key(
    granted_skill_level: int,
    socket_count: int,
    corrupted: bool,
    enchant_hashes: list[str],
) -> str:
    """Build canonical structural bucket key."""
    primary = canonical_enchant_key(enchant_hashes)
    return f"skill{int(granted_skill_level)}|sock{int(socket_count)}|corr{int(bool(corrupted))}|enc:{primary}"


def _load_features(listing: dict[str, Any]) -> dict[str, Any]:
    raw_features = listing.get("features")
    if isinstance(raw_features, ExtractedItem):
        return raw_features.model_dump()
    if isinstance(raw_features, dict):
        return raw_features
    fj = listing.get("features_json")
    if isinstance(fj, dict):
        return fj
    if isinstance(fj, str) and fj:
        try:
            parsed = json.loads(fj)
            if isinstance(parsed, dict):
                return parsed
        except (TypeError, ValueError):
            pass
    return listing


def _parse_indexed_ts(listing: dict[str, Any], feats: dict[str, Any]) -> float | None:
    indexed = listing.get("indexed_at") or feats.get("indexed_at")
    if isinstance(indexed, str) and indexed.strip():
        text = indexed.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).timestamp()
        except ValueError:
            pass
    return None


def _parse_age_hours(
    listing: dict[str, Any],
    feats: dict[str, Any],
    now: datetime | None = None,
) -> float:
    indexed_ts = _parse_indexed_ts(listing, feats)
    if indexed_ts is not None:
        now_dt = (
            datetime.now(timezone.utc)
            if now is None
            else (now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc))
        )
        return max(0.0, (now_dt.timestamp() - indexed_ts) / 3600.0)
    age = feats.get("age_hours")
    if isinstance(age, (int, float)) and not isinstance(age, bool):
        return max(0.0, float(age))
    return 0.0


def _live_age_hours(c: _ParsedListing, now_ts: float) -> float:
    if c.indexed_ts is not None:
        return max(0.0, (now_ts - c.indexed_ts) / 3600.0)
    return c.fallback_age_hours


def _coerce_bounds(raw: Any) -> dict[str, tuple[float, float]]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, tuple[float, float]] = {}
    for h, pair in raw.items():
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            lo, hi = pair
            if (
                isinstance(lo, (int, float))
                and not isinstance(lo, bool)
                and isinstance(hi, (int, float))
                and not isinstance(hi, bool)
            ):
                flo, fhi = float(lo), float(hi)
                out[str(h)] = (flo, fhi) if flo <= fhi else (fhi, flo)
    return out


def parse_listing_for_pareto(row: dict[str, Any]) -> _ParsedListing | None:
    """Parse a listing dict into a reusable `_ParsedListing` with dynamic `indexed_ts`."""
    if not isinstance(row, dict):
        return None
    raw_price = row.get("price_exalt")
    if raw_price is None or isinstance(raw_price, bool):
        return None
    try:
        price_exalt = float(raw_price)
    except (TypeError, ValueError):
        return None
    if price_exalt <= 0.0:
        return None

    feats = _load_features(row)
    row_id = str(row.get("listing_id") or feats.get("listing_id") or "")
    indexed_ts = _parse_indexed_ts(row, feats)
    raw_age = feats.get("age_hours")
    fallback_age_hours = (
        max(0.0, float(raw_age))
        if isinstance(raw_age, (int, float)) and not isinstance(raw_age, bool)
        else 0.0
    )

    skill = int(feats.get("granted_skill_level") or 0)
    sock = int(feats.get("socket_count") or 0)
    corr = bool(feats.get("corrupted", False))

    raw_encs = feats.get("enchant_hashes")
    enc_list = raw_encs if isinstance(raw_encs, list) else []
    primary_enc = canonical_enchant_key(enc_list)

    raw_mvals = feats.get("mod_values")
    mod_values: dict[str, float] = {}
    if isinstance(raw_mvals, dict):
        for h, v in raw_mvals.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                mod_values[str(h)] = float(v)

    raw_acct = feats.get("account_name")
    if not isinstance(raw_acct, str):
        raw_acct = row.get("account_name")
    account_name = raw_acct.strip() if isinstance(raw_acct, str) and raw_acct.strip() else None

    raw_empty = feats.get("empty_socket_count")
    empty_socket_count = (
        max(0, int(raw_empty))
        if isinstance(raw_empty, (int, float)) and not isinstance(raw_empty, bool) and math.isfinite(float(raw_empty))
        else 0
    )
    raw_sock_val = row.get("socketed_value_exalt")
    if raw_sock_val is None:
        raw_sock_val = feats.get("socketed_value_exalt")
    socketed_value_exalt = (
        float(raw_sock_val)
        if isinstance(raw_sock_val, (int, float))
        and not isinstance(raw_sock_val, bool)
        and math.isfinite(float(raw_sock_val))
        and float(raw_sock_val) >= 0.0
        else None
    )
    raw_net = row.get("net_price_exalt")
    if raw_net is None:
        raw_net = feats.get("net_price_exalt")
    if (
        isinstance(raw_net, (int, float))
        and not isinstance(raw_net, bool)
        and math.isfinite(float(raw_net))
        and float(raw_net) >= 0.0
    ):
        net_price_exalt: float | None = float(raw_net)
    elif socketed_value_exalt is not None:
        net_price_exalt = max(0.0, price_exalt - 0.8 * socketed_value_exalt)
    else:
        net_price_exalt = None

    return _ParsedListing(
        listing_id=row_id,
        price_exalt=price_exalt,
        indexed_ts=indexed_ts,
        fallback_age_hours=fallback_age_hours,
        skill=skill,
        sock=sock,
        corr=corr,
        primary_enc=primary_enc,
        mod_values=mod_values,
        mod_bounds=_coerce_bounds(feats.get("mod_bounds")),
        account_name=account_name,
        identified=bool(feats.get("identified", True)),
        empty_socket_count=empty_socket_count,
        socketed_value_exalt=socketed_value_exalt,
        net_price_exalt=net_price_exalt,
    )


def _effective_price(c: _ParsedListing, use_net: bool = False) -> float:
    if use_net and c.net_price_exalt is not None and c.net_price_exalt > 0.0:
        return float(c.net_price_exalt)
    return float(c.price_exalt)


def _dedup_by_seller(selected: list[_ParsedListing]) -> list[_ParsedListing]:
    """Keep only the lowest-priced listing per seller (`account_name`); keep anonymous listings."""
    seen_sellers: set[str] = set()
    deduped: list[_ParsedListing] = []
    for c in selected:
        if c.account_name:
            key = c.account_name.strip().lower()
            if key:
                if key in seen_sellers:
                    continue
                seen_sellers.add(key)
        deduped.append(c)
    return deduped


def _robust_floor(selected: list[_ParsedListing], use_net: bool = False) -> tuple[float, bool]:
    """Return 1- or 2-outlier-resistant floor price and whether low listing(s) were trimmed."""
    p0 = _effective_price(selected[0], use_net)
    if len(selected) >= _DOUBLE_OUTLIER_TRIM_MIN_SELECTED:
        p1 = _effective_price(selected[1], use_net)
        p2 = _effective_price(selected[2], use_net)
        p3 = _effective_price(selected[3], use_net)
        # Double-trim only when p0 & p1 are clustered snipes and p2 & p3 form a tight cluster.
        if (
            p0 > 0.0
            and p1 <= 1.5 * p0
            and p1 < _DOUBLE_OUTLIER_TRIM_RATIO * p2
            and p2 > 0.0
            and p3 <= 1.5 * p2
        ):
            return (p2, True)
    if len(selected) >= _OUTLIER_TRIM_MIN_SELECTED:
        p1 = _effective_price(selected[1], use_net)
        if p0 < _OUTLIER_TRIM_RATIO * p1:
            return (p1, True)
    return (p0, False)


def _norm_roll(val: float, lo: float, hi: float, polarity: str) -> float:
    span = hi - lo
    if span <= 1e-9:
        return 1.0
    raw = (hi - val) / span if polarity == "lower" else (val - lo) / span
    if raw < 0.0:
        return 0.0
    if raw > 1.2:
        return 1.2
    return raw


def _build_cand_mods(candidate: ExtractedItem) -> list[str]:
    cand_mods: list[str] = []
    seen: set[str] = set()
    for h in candidate.explicit_stat_hashes:
        if h in candidate.mod_values and h not in seen:
            seen.add(h)
            cand_mods.append(h)
    for h in candidate.enchant_hashes:
        if h in seen or h not in candidate.mod_values:
            continue
        bounds = candidate.mod_bounds.get(h)
        if bounds is not None and len(bounds) == 2 and float(bounds[1]) > float(bounds[0]):
            seen.add(h)
            cand_mods.append(h)
    return cand_mods
