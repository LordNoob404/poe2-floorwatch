"""Rune-adjusted pricing helpers and FX drift re-normalization / retrain sync."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import Mapping
from typing import Any

from app.api.common import (
    _call_scorer_train,
    _get_active_cache,
    _get_bg_tasks,
    _renormalize_stored_listings,
)
from app.features.corruption import is_shared_item_group, pool_model_key
from app.schemas import BootstrapResponse

logger = logging.getLogger(__name__)

CORE_FX_CURRENCIES: tuple[str, ...] = ("divine", "chaos", "mirror", "annul", "vaal", "alch", "regal")
RUNE_HAIRCUT_FACTOR = 0.8


def _valid_nonneg_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) and num >= 0.0 else None


def _resolve_rune_names_and_fallback(extracted_or_feats: Any) -> tuple[list[str], float | None]:
    if isinstance(extracted_or_feats, Mapping):
        raw_names = extracted_or_feats.get("socketed_rune_names")
        fallback = extracted_or_feats.get("socketed_value_exalt")
    else:
        raw_names = getattr(extracted_or_feats, "socketed_rune_names", None)
        fallback = getattr(extracted_or_feats, "socketed_value_exalt", None)
    names = [str(n) for n in raw_names if n] if isinstance(raw_names, (list, tuple)) else []
    return names, _valid_nonneg_float(fallback)


def compute_listing_rune_prices(
    rune_valuer: Any,
    league: str,
    extracted_or_feats: Any,
    price_exalt: float | None,
) -> tuple[float | None, float | None]:
    """Return `(socketed_value_exalt, net_price_exalt)` using a 0.8x haircut."""
    px = _valid_nonneg_float(price_exalt)
    if px is None:
        return (None, None)

    rune_names, fallback = _resolve_rune_names_and_fallback(extracted_or_feats)
    if not rune_names:
        return (0.0, px)

    sock_val: float | None = None
    if rune_valuer is not None:
        try:
            fn = rune_valuer.value_runes if hasattr(rune_valuer, "value_runes") else rune_valuer
            if callable(fn):
                sock_val = _valid_nonneg_float(fn(league, rune_names))
        except Exception as exc:  # noqa: BLE001 - best-effort rune pricing
            logger.debug("Rune valuation failed for league=%r: %s", league, exc)
            sock_val = None

    if sock_val is None:
        sock_val = fallback

    if sock_val is None:
        return (None, px)

    sock_rounded = round(sock_val, 4)
    net_rounded = round(max(0.0, px - RUNE_HAIRCUT_FACTOR * sock_rounded), 4)
    return (sock_rounded, net_rounded)


def apply_listing_rune_prices(
    extracted: Any,
    rune_valuer: Any,
    league: str,
    price_exalt: float | None,
) -> tuple[float | None, float | None]:
    """Compute `(sock_val, net_px)` and attach them onto an ExtractedItem when supported."""
    sock_val, net_px = compute_listing_rune_prices(rune_valuer, league, extracted, price_exalt)
    if hasattr(extracted, "socketed_value_exalt"):
        extracted.socketed_value_exalt = sock_val
    if hasattr(extracted, "net_price_exalt"):
        extracted.net_price_exalt = net_px
    return (sock_val, net_px)


def parse_features_dict(raw_feats: Any) -> dict[str, Any]:
    """Parse a stored JSON string or dict into a shallow dict safely."""
    if isinstance(raw_feats, dict):
        return dict(raw_feats)
    if isinstance(raw_feats, str) and raw_feats:
        try:
            parsed = json.loads(raw_feats)
            return dict(parsed) if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def compute_max_fx_drift(
    old_rates: Mapping[str, float] | None,
    new_rates: Mapping[str, float] | None,
) -> float:
    """Compute max relative drift across core PoE2 currencies present & positive in both dicts."""
    if not old_rates or not new_rates:
        return 0.0
    max_drift = 0.0
    for slug in CORE_FX_CURRENCIES:
        old_val = _valid_nonneg_float(old_rates.get(slug))
        new_val = _valid_nonneg_float(new_rates.get(slug))
        if old_val is None or new_val is None or old_val <= 0.0 or new_val <= 0.0:
            continue
        max_drift = max(max_drift, abs(new_val - old_val) / old_val)
    return max_drift


def _get_fx_retrain_last_ts(app: Any) -> dict[str, float]:
    ts_map = getattr(app.state, "fx_retrain_last_ts", None)
    if ts_map is None:
        ts_map = {}
        app.state.fx_retrain_last_ts = ts_map
    return ts_map


def _load_listings_for_retrain(repo: Any, wl: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    shared = is_shared_item_group(wl.item_group)
    if shared and wl.item_group and hasattr(repo, "get_pool_training_listings"):
        training = repo.get_pool_training_listings(
            wl.league, wl.item_group, instant_buyout_only=wl.instant_buyout_only, include_raw=False
        )
        active = repo.get_pool_active_listings(
            wl.league, wl.item_group, search_id=wl.search_id,
            instant_buyout_only=wl.instant_buyout_only, include_raw=False,
        )
        return training, active
    training = repo.get_training_listings(
        wl.search_id, instant_buyout_only=wl.instant_buyout_only, include_raw=False
    )
    active = repo.get_active_listings(
        wl.search_id, instant_buyout_only=wl.instant_buyout_only, include_raw=False
    )
    return training, active


async def handle_fx_update(
    app: Any,
    league: str,
    old_rates: Mapping[str, float] | None,
    new_rates: Mapping[str, float] | None,
    *,
    stale: bool = False,
    renorm_threshold: float = 0.05,
    retrain_threshold: float = 0.10,
    retrain_cooldown_sec: float = 1800.0,
) -> dict[str, Any]:
    """Re-normalize listings on >=5% FX drift and debounce pool retraining on >=10% drift."""
    drift = compute_max_fx_drift(old_rates, new_rates)
    if stale or not old_rates or not new_rates or drift < renorm_threshold:
        return {"drift": drift, "renormalized": 0, "retrain_scheduled": 0}

    league_key = (league or "").strip().lower()
    if not league_key:
        return {"drift": drift, "renormalized": 0, "retrain_scheduled": 0}

    repo = app.state.repo
    fx = app.state.fx
    rune_valuer = getattr(app.state, "rune_valuer", None)
    affected_wls = [w for w in repo.list_watchlists() if (w.league or "").strip().lower() == league_key]
    if not affected_wls:
        return {"drift": drift, "renormalized": 0, "retrain_scheduled": 0}

    active_cache = _get_active_cache(app)
    renorm_seen_pools: set[tuple[str, str]] = set()
    unique_pools: dict[tuple[str, str], Any] = {}
    renormalized = 0
    for wl in affected_wls:
        shared = is_shared_item_group(wl.item_group) and bool(wl.item_group)
        pk = (league_key, str(wl.item_group)) if shared else (league_key, f"__single__:{wl.search_id}")
        unique_pools.setdefault(pk, wl)
        if pk not in renorm_seen_pools:
            renorm_seen_pools.add(pk)
            renormalized += int(_renormalize_stored_listings(
                repo, fx, wl.search_id, wl.league,
                item_group=wl.item_group if shared else None, rune_valuer=rune_valuer,
            ) or 0)
        active_cache.pop(wl.search_id, None)

    retrain_scheduled = 0
    if drift >= retrain_threshold:
        ts_map = _get_fx_retrain_last_ts(app)
        now_mono = time.monotonic()
        last_ts = ts_map.get(league_key)
        if last_ts is None or (now_mono - last_ts) >= retrain_cooldown_sec:
            ts_map[league_key] = now_mono
            pools_to_train = list(unique_pools.values())
            retrain_scheduled = len(pools_to_train)
            scorer = app.state.scorer
            sse_bus = getattr(app.state, "sse_bus", None)

            async def _retrain_pools() -> None:
                for wl in pools_to_train:
                    try:
                        training, active = _load_listings_for_retrain(repo, wl)
                        if len(training) < 20:
                            continue
                        m_key = pool_model_key(wl.league, wl.item_group, wl.search_id)
                        diag = await asyncio.to_thread(
                            _call_scorer_train, scorer, wl.search_id, m_key,
                            training, wl.config, wl.instant_buyout_only,
                        )
                        repo.save_model_snapshot(wl.search_id, diag)
                        shared_map = {row["listing_id"]: row for row in active}
                        active_cache[wl.search_id] = shared_map
                        if is_shared_item_group(wl.item_group) and wl.item_group and hasattr(repo, "get_sibling_search_ids"):
                            for sib_id in repo.get_sibling_search_ids(wl.league, wl.item_group):
                                if sib_id == wl.search_id:
                                    continue
                                repo.save_model_snapshot(sib_id, diag)
                                active_cache[sib_id] = dict(shared_map)
                        if sse_bus is not None:
                            sse_bus.publish(
                                "bootstrap_done",
                                BootstrapResponse(
                                    search_id=wl.search_id, ingested=0, quarantined=0,
                                    model_mode=diag.mode, cv_mdape=diag.cv_mdape,
                                ).model_dump(),
                            )
                    except Exception as exc:  # noqa: BLE001 - background guard
                        logger.warning("FX-drift retrain failed for %s: %s", wl.search_id, exc)

            bg_tasks = _get_bg_tasks(app)
            task = asyncio.create_task(_retrain_pools())
            bg_tasks.add(task)
            task.add_done_callback(bg_tasks.discard)

    return {"drift": drift, "renormalized": renormalized, "retrain_scheduled": retrain_scheduled}
