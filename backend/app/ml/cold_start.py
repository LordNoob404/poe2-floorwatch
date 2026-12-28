"""Decaying cold-start market prior shrinkage and clean-bucket reference selection."""

from __future__ import annotations

import math
from typing import Any

DEFAULT_COLD_START_MAX_N = 15
DEFAULT_COLD_START_BASE_K = 5.0


def _positive_finite(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        f = float(value)
        if math.isfinite(f) and f > 0.0:
            return f
    return None


def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def resolve_market_prior_exalt(
    prior_lookup: Any, league: str, item_name: str, *, base_type: str = ""
) -> float | None:
    """Safely resolve a positive finite market prior price in Exalts."""
    if prior_lookup is None or not league or not item_name:
        return None
    try:
        fn = prior_lookup.get_item_prior if hasattr(prior_lookup, "get_item_prior") else prior_lookup
        if not callable(fn):
            return None
        try:
            res = fn(league, item_name, base_type=base_type) if base_type else fn(league, item_name)
        except TypeError:
            res = fn(league, item_name)
    except Exception:  # noqa: BLE001 - cold-start prior lookup must be fail-safe
        return None
    if res is None:
        return None
    direct = _positive_finite(res)
    if direct is not None:
        return direct
    return _positive_finite(_get_field(res, "primary_exalt"))


def apply_cold_start_prior(
    pareto_floor: float | None,
    *,
    mode: str,
    n_active: int,
    prior_exalt: float | None,
    is_filtered: bool = False,
    max_n: int = DEFAULT_COLD_START_MAX_N,
    base_k: float = DEFAULT_COLD_START_BASE_K,
) -> tuple[float | None, bool]:
    """Blend a sparse pareto_only floor toward an external market prior in log space.

    Uses decaying pseudo-count shrinkage empirically validated in Study 2C:
    k_eff = base_k * max(0, 1 - n_active / max_n), w_prior = k_eff / (n_active + k_eff).
    Never invents a floor when pareto_floor is None.
    """
    if mode != "pareto_only" or is_filtered or max_n <= 0 or base_k <= 0.0 or n_active >= max_n:
        return pareto_floor, False
    floor = _positive_finite(pareto_floor)
    prior = _positive_finite(prior_exalt)
    if floor is None or prior is None:
        return pareto_floor, False
    n = max(0.0, float(n_active))
    k_eff = float(base_k) * max(0.0, 1.0 - n / float(max_n))
    denom = n + k_eff
    if k_eff <= 0.0 or denom <= 0.0:
        return pareto_floor, False
    w_prior = k_eff / denom
    blended = math.exp((1.0 - w_prior) * math.log(floor) + w_prior * math.log(prior))
    return blended, True


def pick_clean_bucket_reference_p20(buckets: list[Any]) -> float | None:
    """Pick p20_exalt of the largest clean (|corr0|) bucket, falling back to largest overall."""
    if not buckets:
        return None

    def _sample_count(b: Any) -> int:
        raw = _get_field(b, "sample_count", 0)
        return int(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else 0

    clean = [
        b for b in buckets
        if "|corr0|" in str(_get_field(b, "bucket_key", "") or "")
        and _positive_finite(_get_field(b, "p20_exalt")) is not None
    ]
    if clean:
        best = max(clean, key=_sample_count)
        return _positive_finite(_get_field(best, "p20_exalt"))

    best_any = max(buckets, key=_sample_count)
    return _positive_finite(_get_field(best_any, "p20_exalt")) or _positive_finite(_get_field(best_any, "p50_exalt"))
