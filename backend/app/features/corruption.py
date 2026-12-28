"""Pure helpers for PoE2 corrupted/Vaal roll regimes and item-name pooling."""

from __future__ import annotations

import math
import re
from typing import Mapping

from app.features.direct_url import build_broad_seller_url, build_direct_trade_url
from app.features.rare_slots import classify_item_slot, is_rare_slot_group

_RUNE_PREFIX_RE = re.compile(r"^(?:runemastered|runeforged)\s+", re.IGNORECASE)
_PAREN_BASE_RE = re.compile(r"^(.+?)\s*\(([^()]+)\)\s*$")

# PoE2 uniques that share an identical name across genuinely distinct base types/effects.
MULTI_BASE_UNIQUES: frozenset[str] = frozenset({
    "grand spectrum",
    "pragmatism",
    "rathpith globe",
    "the prisoner's manacles",
    "voll's protector",
})

__all__ = [
    "MULTI_BASE_UNIQUES",
    "build_broad_seller_url",
    "build_direct_trade_url",
    "classify_corrupted_rolls",
    "compute_item_group",
    "effective_vaal_bounds",
    "is_shared_item_group",
    "normalize_unique_base",
    "parse_unique_variant_key",
    "pool_model_key",
]


def normalize_unique_base(base_type: str | None) -> str:
    """Normalize a unique's baseType while collapsing Runemastered/Runeforged upgrades."""
    raw = str(base_type or "").strip()
    if not raw:
        return ""
    return _RUNE_PREFIX_RE.sub("", raw).strip()


def parse_unique_variant_key(
    item_name: str | None,
    item_group: str | None = None,
    base_type: str | None = None,
) -> tuple[str, str | None]:
    """Extract `(canonical_name_lower, norm_base_lower | None)` from name/group/base."""
    ig = str(item_group or "").strip().lower()
    if ig.startswith("unique:") and "|" in ig[7:]:
        nm, bt = ig[7:].split("|", 1)
        nm_c, bt_c = nm.strip(), normalize_unique_base(bt).lower()
        if nm_c and bt_c:
            return nm_c, bt_c

    raw_name = str(item_name or "").strip()
    m = _PAREN_BASE_RE.match(raw_name)
    if m:
        nm_c = m.group(1).strip().lower()
        bt_c = normalize_unique_base(m.group(2)).lower()
        if nm_c and bt_c and (nm_c in MULTI_BASE_UNIQUES or ig.startswith("unique:")):
            return nm_c, bt_c

    nm_low = raw_name.lower()
    bt_norm = normalize_unique_base(base_type).lower()
    if nm_low and bt_norm:
        return nm_low, bt_norm
    return nm_low, None


def classify_corrupted_rolls(
    corrupted: bool,
    mod_values: Mapping[str, float] | None,
    mod_bounds: Mapping[str, tuple[float, float] | list[float]] | None,
    explicit_stat_hashes: list[str] | None = None,
    polarity_overrides: Mapping[str, str] | None = None,
) -> tuple[int, int, str]:
    """Classify a listing's explicit rolls relative to base bounds.

    Returns `(over_count, under_count, regime)` where `regime` is one of:
    - `"clean"` when `corrupted` is False
    - `"plain"` when corrupted with no out-of-bounds variable explicit rolls
    - `"bricked"` when corrupted with under-rolled mods only
    - `"mixed"` when corrupted with both over-rolled and under-rolled mods
    - `"over"` when corrupted with over-rolled mods only
    """
    if not corrupted:
        return (0, 0, "clean")

    mvals = mod_values or {}
    mbounds = mod_bounds or {}
    polarities = polarity_overrides or {}
    hashes = explicit_stat_hashes if explicit_stat_hashes else list(mvals.keys())

    over = 0
    under = 0
    seen: set[str] = set()
    for h in hashes:
        if h in seen:
            continue
        seen.add(h)
        if h not in mvals or h not in mbounds:
            continue
        raw_b = mbounds[h]
        if not isinstance(raw_b, (list, tuple)) or len(raw_b) != 2:
            continue
        lo = float(raw_b[0])
        hi = float(raw_b[1])
        if lo > hi:
            lo, hi = hi, lo
        raw_v = mvals[h]
        if isinstance(raw_v, bool) or not isinstance(raw_v, (int, float)):
            continue
        v = float(raw_v)
        if not math.isfinite(v):
            continue
        if polarities.get(h, "higher") == "lower":
            if v < lo - 1e-9:
                over += 1
            elif v > hi + 1e-9:
                under += 1
        else:
            if v > hi + 1e-9:
                over += 1
            elif v < lo - 1e-9:
                under += 1

    if over == 0 and under == 0:
        regime = "plain"
    elif over == 0 and under > 0:
        regime = "bricked"
    elif over > 0 and under > 0:
        regime = "mixed"
    else:
        regime = "over"
    return (over, under, regime)


def effective_vaal_bounds(a: float, b: float, v: float) -> tuple[float, float]:
    """Expand base bounds `[a, b]` to PoE2 Vaal scaling limits `[0.78, 1.22]` covering `v`."""
    lo, hi = (float(a), float(b)) if a <= b else (float(b), float(a))
    va = float(math.floor(0.78 * lo)) if lo >= 0.0 else float(math.floor(1.22 * lo))
    vb = float(math.ceil(1.22 * hi)) if hi >= 0.0 else float(math.ceil(0.78 * hi))
    fv = float(v)
    return (min(lo, va, fv), max(hi, vb, fv))


def compute_item_group(
    item_name: str | None,
    base_type: str | None,
    rarity: str | None,
    identified: bool,
    search_id: str,
    pool_rare_by_slot: bool = False,
    local_stats: Mapping[str, float] | None = None,
) -> tuple[str, str]:
    """Return `(item_group_key, display_name)` for pooling across searches."""
    rarity_low = (rarity or "").strip().lower()
    if "unique" in rarity_low:
        cleaned_name = (item_name or "").strip()
        if identified and cleaned_name:
            name_low = cleaned_name.lower()
            norm_bt = normalize_unique_base(base_type)
            if name_low in MULTI_BASE_UNIQUES and norm_bt:
                return (f"unique:{name_low}|{norm_bt.lower()}", f"{cleaned_name} ({norm_bt})")
            return (f"unique:{name_low}", cleaned_name)
        bt = (base_type or cleaned_name or "unknown").strip()
        return (f"unid:{bt.lower()}", f"Unidentified {bt}")

    if rarity_low == "rare" and pool_rare_by_slot:
        slot = classify_item_slot(base_type, local_stats=local_stats, item_name=item_name)
        if slot:
            return (f"rare_slot:{slot}", f"Rare {slot.replace('_', ' ').title()}")

    bt = (base_type or item_name or search_id).strip()
    return (f"search:{search_id}", bt)


def is_shared_item_group(item_group: str | None) -> bool:
    """True when listings can safely pool across multiple trade searches."""
    return bool(item_group and (item_group.startswith("unique:") or is_rare_slot_group(item_group)))


def pool_model_key(league: str, item_group: str | None, search_id: str) -> str:
    """Return the model cache/artifact key (shared per league+unique or per search_id)."""
    if is_shared_item_group(item_group):
        return f"{league.strip().lower()}|{item_group}"
    return search_id
