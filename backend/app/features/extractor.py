"""Resilient feature extractor for PoE2 trade2 listing payloads."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from app.schemas import ExtractedItem

_SKILL_LEVEL_RE = re.compile(r"Level\s+(\d+)", re.IGNORECASE)
_INT_RE = re.compile(r"[+-]?(\d+)")
_RANGE_RE = re.compile(r"([+-]?\d+(?:\.\d+)?)\s+to\s+([+-]?\d+(?:\.\d+)?)", re.IGNORECASE)
_NUM_RE = re.compile(r"[+-]?\d+(?:\.\d+)?")
_LABEL_NUM_RE = re.compile(r"\d+(?:\.\d+)?")

_FRAME_TYPE_RARITY = {
    0: "normal",
    1: "magic",
    2: "rare",
    3: "unique",
}

_MOD_BUCKETS: tuple[tuple[str, str], ...] = (
    ("explicit", "explicitMods"),
    ("implicit", "implicitMods"),
    ("enchant", "enchantMods"),
    ("fractured", "fracturedMods"),
    ("desecrated", "desecratedMods"),
    ("mutated", "mutatedMods"),
)

_PSEUDO_BUCKETS: frozenset[str] = frozenset({"explicit", "implicit", "enchant"})
_LOCAL_STAT_KEYS: tuple[str, ...] = ("dps", "pdps", "edps", "ar", "ev", "es", "aps", "crit")
_ELE_RES_NAMES: tuple[str, ...] = ("fire", "cold", "lightning")
_ATTR_NAMES: tuple[str, ...] = ("strength", "dexterity", "intelligence")


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        s = val.strip().rstrip("%")
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            return None
    return None


def _to_utc_datetime(raw: Any, fallback: datetime) -> datetime:
    if not raw or not isinstance(raw, str):
        return fallback
    text = raw.strip()
    if not text:
        return fallback
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return fallback
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_has_buyout_fee(listing: dict[str, Any]) -> bool:
    fee = listing.get("fee")
    if isinstance(fee, dict) and len(fee) > 0:
        return True
    if isinstance(fee, (int, float)) and not isinstance(fee, bool) and fee > 0:
        return True
    method = listing.get("method")
    if isinstance(method, str) and method.strip().lower() == "instant":
        return True
    return False


def _parse_account_name(listing: dict[str, Any]) -> str | None:
    account = listing.get("account")
    if not isinstance(account, dict):
        return None
    name = account.get("name")
    if isinstance(name, str):
        stripped = name.strip()
        if stripped:
            return stripped
    return None


def _parse_fee_gold(listing: dict[str, Any]) -> int | None:
    fee = listing.get("fee")
    if isinstance(fee, dict):
        amt = _to_float(fee.get("amount"))
        if amt is not None and amt > 0:
            return int(amt)
        return None
    if isinstance(fee, (int, float)) and not isinstance(fee, bool) and fee > 0:
        return int(fee)
    return None


def _compute_pseudo_stats(
    pseudo_hashes: set[str],
    mod_values: dict[str, float],
    mod_labels: dict[str, str],
) -> dict[str, float]:
    total_ele_res = 0.0
    total_chaos_res = 0.0
    total_attributes = 0.0

    for h in pseudo_hashes:
        val = mod_values.get(h)
        if val is None or val == 0.0:
            continue
        label = mod_labels.get(h, "").lower()
        if not label:
            continue

        # Resistances (skip maximum/penetration/exposure/reduction modifiers)
        if (
            "resistance" in label
            and "maximum" not in label
            and "penetrat" not in label
            and "exposure" not in label
            and "reduction" not in label
            and "over" not in label
            and "against" not in label
        ):
            if "all elemental resistances" in label:
                total_ele_res += 3.0 * val
            else:
                ele_hits = sum(1 for ele in _ELE_RES_NAMES if ele in label)
                if ele_hits > 0:
                    total_ele_res += float(ele_hits) * val
                if "chaos" in label:
                    total_chaos_res += val

        # Flat Attributes (skip requirements and percent/gem modifiers)
        if "requirement" not in label and "%" not in label:
            if "all attributes" in label:
                total_attributes += 3.0 * val
            else:
                attr_hits = sum(
                    1 for attr in _ATTR_NAMES if (f"to {attr}" in label or f"and {attr}" in label)
                )
                if attr_hits > 0:
                    total_attributes += float(attr_hits) * val

    total_all_res = total_ele_res + total_chaos_res
    pseudo: dict[str, float] = {}
    if total_ele_res != 0.0:
        pseudo["total_ele_res"] = total_ele_res
    if total_all_res != 0.0:
        pseudo["total_all_res"] = total_all_res
    if total_attributes != 0.0:
        pseudo["total_attributes"] = total_attributes
    return pseudo


def _parse_rarity(item: dict[str, Any]) -> str:
    raw_rarity = item.get("rarity")
    if isinstance(raw_rarity, str) and raw_rarity.strip():
        return raw_rarity.strip().lower()
    frame_type = item.get("frameType")
    if isinstance(frame_type, int) and not isinstance(frame_type, bool):
        return _FRAME_TYPE_RARITY.get(frame_type, "unknown")
    return "unknown"


def _parse_quality(item: dict[str, Any]) -> int:
    props = item.get("properties")
    if not isinstance(props, list):
        return 0
    for prop in props:
        if not isinstance(prop, dict):
            continue
        name = prop.get("name")
        if not isinstance(name, str) or name.strip().lower() != "quality":
            continue
        values = prop.get("values")
        if isinstance(values, list):
            for v in values:
                text = v[0] if isinstance(v, (list, tuple)) and v else v
                if isinstance(text, str):
                    m = _INT_RE.search(text)
                    if m:
                        return int(m.group(1))
                elif isinstance(text, (int, float)) and not isinstance(text, bool):
                    return int(text)
    return 0


def _extract_skill_level_from_entries(entries: Any) -> int:
    if not isinstance(entries, list):
        return 0
    best = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        level_val = entry.get("level")
        if isinstance(level_val, (int, float)) and not isinstance(level_val, bool):
            best = max(best, int(level_val))
        name = entry.get("name")
        if isinstance(name, str):
            m = _SKILL_LEVEL_RE.search(name)
            if m:
                best = max(best, int(m.group(1)))
        values = entry.get("values")
        if isinstance(values, list):
            for v in values:
                text = v[0] if isinstance(v, (list, tuple)) and v else v
                if isinstance(text, str):
                    m = _SKILL_LEVEL_RE.search(text)
                    if m:
                        best = max(best, int(m.group(1)))
    return best


def _parse_hash_entries(raw_entries: Any) -> list[tuple[str, list[int]]]:
    if not isinstance(raw_entries, list):
        return []
    parsed: list[tuple[str, list[int]]] = []
    for entry in raw_entries:
        if not isinstance(entry, (list, tuple)) or len(entry) < 1:
            continue
        stat_hash = entry[0]
        if not isinstance(stat_hash, str) or not stat_hash:
            continue
        indices: list[int] = []
        if len(entry) >= 2:
            raw_idx = entry[1]
            if isinstance(raw_idx, int) and not isinstance(raw_idx, bool):
                indices.append(raw_idx)
            elif isinstance(raw_idx, (list, tuple)):
                for idx in raw_idx:
                    if isinstance(idx, int) and not isinstance(idx, bool):
                        indices.append(idx)
        parsed.append((stat_hash, indices))
    return parsed


def _parse_mod_line(
    line: str,
    bounds: tuple[float, float] | None = None,
) -> tuple[float | None, str]:
    text = line.strip()
    range_match = _RANGE_RE.search(text)
    if range_match:
        lo = float(range_match.group(1))
        hi = float(range_match.group(2))
        value: float | None = (lo + hi) / 2.0
        label = _RANGE_RE.sub("# to #", text)
        label = " ".join(label.split())
        return value, label

    b_lo: float | None = None
    b_hi: float | None = None
    if bounds is not None:
        b_lo, b_hi = (bounds[0], bounds[1]) if bounds[0] <= bounds[1] else (bounds[1], bounds[0])

    nums = _NUM_RE.findall(text)
    if not nums:
        value = None
    elif len(nums) == 1 or b_lo is None or b_hi is None:
        value = float(nums[0])
    else:
        vals = [float(n) for n in nums]
        inside_indices = [
            i for i, v in enumerate(vals) if (b_lo - 1e-9) <= v <= (b_hi + 1e-9)
        ]
        if not inside_indices and b_hi < 0.0:
            abs_lo, abs_hi = abs(b_hi), abs(b_lo)
            inside_indices = [
                i for i, v in enumerate(vals) if (abs_lo - 1e-9) <= v <= (abs_hi + 1e-9)
            ]
        if inside_indices:
            # Prefer the last numeric token inside [b_lo, b_hi] (e.g., skips leading condition durations).
            value = vals[inside_indices[-1]]
        else:
            def _interval_dist(v: float) -> float:
                if b_hi < 0.0 and v > 0.0:
                    abs_lo, abs_hi = abs(b_hi), abs(b_lo)
                    if abs_lo <= v <= abs_hi:
                        return 0.0
                    return min(abs(v - abs_lo), abs(v - abs_hi))
                if v < b_lo:
                    return b_lo - v
                if v > b_hi:
                    return v - b_hi
                return 0.0

            best_i = min(range(len(vals)), key=lambda i: (_interval_dist(vals[i]), -i))
            value = vals[best_i]

    # Fix Bug #8: align unsigned "reduced" text with negative signed bounds (e.g. "12% reduced..." with [-20, -10]).
    if (
        value is not None
        and value > 0.0
        and b_lo is not None
        and b_hi is not None
        and b_hi < 0.0
        and (abs(b_hi) - 1e-9) <= value <= (abs(b_lo) + 1e-9)
    ):
        value = -value

    label = _LABEL_NUM_RE.sub("#", text)
    label = " ".join(label.split())
    return value, label


def _build_bounds_map(bucket_mods: Any) -> dict[str, tuple[float, float]]:
    if not isinstance(bucket_mods, list):
        return {}
    bounds: dict[str, tuple[float, float]] = {}
    for mod in bucket_mods:
        if not isinstance(mod, dict):
            continue
        mags = mod.get("magnitudes")
        if not isinstance(mags, list):
            continue
        per_mod: dict[str, list[tuple[float, float]]] = {}
        for mag in mags:
            if not isinstance(mag, dict):
                continue
            h = mag.get("hash")
            if not isinstance(h, str) or not h:
                continue
            lo = _to_float(mag.get("min"))
            hi = _to_float(mag.get("max"))
            if lo is None or hi is None:
                continue
            if lo > hi:
                lo, hi = hi, lo
            per_mod.setdefault(h, []).append((lo, hi))

        for h, pairs in per_mod.items():
            if len(pairs) == 2:
                # Two magnitudes inside the SAME mod object sharing a hash -> damage range average.
                mod_bound = ((pairs[0][0] + pairs[1][0]) / 2.0, (pairs[0][1] + pairs[1][1]) / 2.0)
            else:
                mod_bound = pairs[0]
            if h in bounds:
                # Separate mod objects sharing a hash -> split/hybrid mod sum.
                bounds[h] = (bounds[h][0] + mod_bound[0], bounds[h][1] + mod_bound[1])
            else:
                bounds[h] = mod_bound
    return bounds


class PoE2FeatureExtractor:
    """Extracts structural cliffs, numeric mod rolls, and metadata from PoE2 trade2 entries."""

    def extract(self, entry: dict[str, Any], now: datetime | None = None) -> ExtractedItem:
        now_dt = (
            datetime.now(timezone.utc)
            if now is None
            else (now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc))
        )

        listing = entry.get("listing") if isinstance(entry.get("listing"), dict) else {}
        item = entry.get("item") if isinstance(entry.get("item"), dict) else {}

        listing_id = str(entry.get("id", ""))
        raw_name = item.get("name") or item.get("typeLine") or item.get("baseType") or ""
        item_name = str(raw_name).strip()
        base_type = str(item.get("baseType") or item.get("typeLine") or item_name).strip()

        price = listing.get("price") if isinstance(listing.get("price"), dict) else {}
        price_amount = _to_float(price.get("amount"))
        raw_currency = price.get("currency")
        price_currency = (
            raw_currency.strip().lower()
            if isinstance(raw_currency, str) and raw_currency.strip()
            else None
        )

        indexed_dt = _to_utc_datetime(listing.get("indexed"), fallback=now_dt)
        indexed_at = _format_utc(indexed_dt)
        age_hours = max(0.0, (now_dt - indexed_dt).total_seconds() / 3600.0)

        has_buyout_fee = _parse_has_buyout_fee(listing)
        account_name = _parse_account_name(listing)
        fee_gold = _parse_fee_gold(listing)
        rarity = _parse_rarity(item)
        corrupted = bool(item.get("corrupted", False))

        sockets = item.get("sockets")
        socket_count = len(sockets) if isinstance(sockets, list) else 0
        socketed_items = item.get("socketedItems")
        rune_mods = item.get("runeMods")
        socketed_rune_count = max(
            len(socketed_items) if isinstance(socketed_items, list) else 0,
            len(rune_mods) if isinstance(rune_mods, list) else 0,
        )
        quality = _parse_quality(item)

        raw_ilvl = item.get("ilvl")
        try:
            ilvl = int(raw_ilvl) if raw_ilvl is not None and not isinstance(raw_ilvl, bool) else 0
        except (TypeError, ValueError):
            ilvl = 0

        granted_skill_level = max(
            _extract_skill_level_from_entries(item.get("grantedSkills")),
            _extract_skill_level_from_entries(item.get("properties")),
        )

        extended = item.get("extended") if isinstance(item.get("extended"), dict) else {}
        hashes_root = extended.get("hashes") if isinstance(extended.get("hashes"), dict) else {}
        ext_mods = extended.get("mods")
        item_mods = item.get("mods")
        mods_root = (
            ext_mods
            if isinstance(ext_mods, dict) and ext_mods
            else (item_mods if isinstance(item_mods, dict) else {})
        )

        enchant_entries = _parse_hash_entries(hashes_root.get("enchant"))
        enchant_hashes = [h for h, _ in enchant_entries]

        rune_entries = _parse_hash_entries(hashes_root.get("rune"))
        rune_mod_hashes: list[str] = []
        seen_rune: set[str] = set()
        for h, _ in rune_entries:
            if h not in seen_rune:
                seen_rune.add(h)
                rune_mod_hashes.append(h)

        local_stats: dict[str, float] = {}
        for k in _LOCAL_STAT_KEYS:
            val = _to_float(extended.get(k))
            if val is not None and val > 0.0:
                local_stats[k] = float(val)

        affix_counts: dict[str, int] = {}
        prefix_count = 0
        suffix_count = 0
        saw_tier = False
        explicit_meta = mods_root.get("explicit")
        if isinstance(explicit_meta, list):
            for mod in explicit_meta:
                if not isinstance(mod, dict):
                    continue
                tier = mod.get("tier")
                if isinstance(tier, str):
                    t = tier.strip().upper()
                    if t.startswith("P"):
                        prefix_count += 1
                        saw_tier = True
                    elif t.startswith("S"):
                        suffix_count += 1
                        saw_tier = True
        if saw_tier or rarity == "rare":
            affix_counts["prefix_count"] = prefix_count
            affix_counts["suffix_count"] = suffix_count
            if rarity == "rare":
                affix_counts["open_prefixes"] = max(0, 3 - prefix_count)
                affix_counts["open_suffixes"] = max(0, 3 - suffix_count)

        special_mod_counts = {
            "fractured": len(hashes_root.get("fractured") or []) if isinstance(hashes_root.get("fractured"), list) else 0,
            "desecrated": len(hashes_root.get("desecrated") or []) if isinstance(hashes_root.get("desecrated"), list) else 0,
            "mutated": len(hashes_root.get("mutated") or []) if isinstance(hashes_root.get("mutated"), list) else 0,
        }

        mod_values: dict[str, float] = {}
        mod_bounds: dict[str, tuple[float, float]] = {}
        mod_labels: dict[str, str] = {}
        explicit_stat_hashes: list[str] = []
        seen_explicit: set[str] = set()
        pseudo_hashes: set[str] = set()

        for bucket, line_key in _MOD_BUCKETS:
            hash_entries = _parse_hash_entries(hashes_root.get(bucket))
            if not hash_entries:
                continue
            lines = item.get(line_key) if isinstance(item.get(line_key), list) else []
            bucket_mods = mods_root.get(bucket) if isinstance(mods_root.get(bucket), list) else []
            bounds_map = _build_bounds_map(bucket_mods)

            for pos, (stat_hash, indices) in enumerate(hash_entries):
                resolved_bounds: tuple[float, float] | None = None
                if stat_hash in bounds_map:
                    resolved_bounds = bounds_map[stat_hash]
                elif pos < len(bucket_mods) and isinstance(bucket_mods[pos], dict):
                    mags = bucket_mods[pos].get("magnitudes")
                    if isinstance(mags, list) and mags and isinstance(mags[0], dict):
                        lo = _to_float(mags[0].get("min"))
                        hi = _to_float(mags[0].get("max"))
                        if lo is not None and hi is not None:
                            if lo > hi:
                                lo, hi = hi, lo
                            resolved_bounds = (lo, hi)

                if resolved_bounds is not None:
                    mod_bounds[stat_hash] = resolved_bounds

                seen_idx: set[int] = set()
                matched_lines: list[str] = []
                for idx in indices:
                    if idx not in seen_idx and 0 <= idx < len(lines) and isinstance(lines[idx], str):
                        seen_idx.add(idx)
                        matched_lines.append(lines[idx])
                if not matched_lines and 0 <= pos < len(lines) and isinstance(lines[pos], str):
                    matched_lines.append(lines[pos])

                if matched_lines:
                    parsed_vals: list[float] = []
                    first_label = ""
                    for lt in matched_lines:
                        val, label = _parse_mod_line(lt, bounds=resolved_bounds)
                        if val is not None:
                            parsed_vals.append(val)
                        if not first_label and label:
                            first_label = label
                    if parsed_vals:
                        mod_values[stat_hash] = sum(parsed_vals)
                    if first_label:
                        mod_labels[stat_hash] = first_label
                elif stat_hash not in mod_labels:
                    mod_labels[stat_hash] = stat_hash

                if bucket == "explicit" and stat_hash not in seen_explicit:
                    seen_explicit.add(stat_hash)
                    explicit_stat_hashes.append(stat_hash)
                if bucket in _PSEUDO_BUCKETS:
                    pseudo_hashes.add(stat_hash)

        pseudo_stats = _compute_pseudo_stats(pseudo_hashes, mod_values, mod_labels)

        return ExtractedItem(
            listing_id=listing_id,
            item_name=item_name,
            base_type=base_type,
            rarity=rarity,
            indexed_at=indexed_at,
            age_hours=age_hours,
            price_amount=price_amount,
            price_currency=price_currency,
            has_buyout_fee=has_buyout_fee,
            corrupted=corrupted,
            socket_count=socket_count,
            quality=quality,
            ilvl=ilvl,
            granted_skill_level=granted_skill_level,
            enchant_hashes=enchant_hashes,
            special_mod_counts=special_mod_counts,
            mod_values=mod_values,
            mod_bounds=mod_bounds,
            mod_labels=mod_labels,
            explicit_stat_hashes=explicit_stat_hashes,
            account_name=account_name,
            fee_gold=fee_gold,
            socketed_rune_count=socketed_rune_count,
            rune_mod_hashes=rune_mod_hashes,
            local_stats=local_stats,
            affix_counts=affix_counts,
            pseudo_stats=pseudo_stats,
        )
