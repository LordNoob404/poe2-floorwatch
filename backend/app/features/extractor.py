"""Resilient feature extractor for PoE2 trade2 listing payloads."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.features.markup import (
    _build_bounds_map,
    _compute_pseudo_stats,
    _extract_bounds_from_mod_dict,
    _extract_skill_level_from_entries,
    _format_utc,
    _normalize_stat_hash,
    _parse_account_name,
    _parse_fee_gold,
    _parse_has_buyout_fee,
    _parse_hash_entries,
    _parse_mod_line,
    _parse_quality,
    _parse_rarity,
    _to_float,
    _to_utc_datetime,
)
from app.features.rare_slots import compute_rare_composites
from app.features.sockets import extract_socket_info
from app.schemas import ExtractedItem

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


@dataclass(slots=True)
class _ModAcc:
    rarity: str
    saw_tier: bool
    affix_counts: dict[str, int]
    enchant_hashes: list[str]
    explicit_stat_hashes: list[str] = field(default_factory=list)
    seen_explicit: set[str] = field(default_factory=set)
    pseudo_hashes: set[str] = field(default_factory=set)
    mod_values: dict[str, float] = field(default_factory=dict)
    mod_bounds: dict[str, tuple[float, float]] = field(default_factory=dict)
    mod_labels: dict[str, str] = field(default_factory=dict)
    corrupted: bool = False
    stat_label_lookup: Callable[[str], str | None] | None = None

    def lookup_template(self, stat_hash: str) -> str | None:
        if self.stat_label_lookup is None:
            return None
        try:
            return self.stat_label_lookup(stat_hash)
        except Exception:
            return None

    def record(self, bucket: str, stat_hash: str, vals: list[float], label: str) -> None:
        if vals:
            self.mod_values[stat_hash] = sum(vals)
        if label:
            self.mod_labels[stat_hash] = label
        elif stat_hash not in self.mod_labels:
            self.mod_labels[stat_hash] = stat_hash
        if bucket == "explicit" and stat_hash not in self.seen_explicit:
            self.seen_explicit.add(stat_hash)
            self.explicit_stat_hashes.append(stat_hash)
        if bucket in _PSEUDO_BUCKETS:
            self.pseudo_hashes.add(stat_hash)


def _count_tiers(mods: Any) -> tuple[int, int, bool]:
    pref = suff = 0
    saw = False
    if isinstance(mods, list):
        for mod in mods:
            tier = mod.get("tier") if isinstance(mod, dict) else None
            if isinstance(tier, str):
                t = tier.strip().upper()
                if t.startswith("P"):
                    pref, saw = pref + 1, True
                elif t.startswith("S"):
                    suff, saw = suff + 1, True
    return pref, suff, saw


def _store_affixes(affix_counts: dict[str, int], rarity: str, pref: int, suff: int) -> None:
    affix_counts["prefix_count"], affix_counts["suffix_count"] = pref, suff
    if rarity == "rare":
        affix_counts["open_prefixes"] = max(0, 3 - pref)
        affix_counts["open_suffixes"] = max(0, 3 - suff)


def _pair_dict_mod_lines(
    hash_entries: list[tuple[str, list[int]]],
    lines: list[Any],
) -> list[tuple[str, list[dict[str, Any]]]]:
    by_hash: dict[str, list[dict[str, Any]]] = {}
    for obj in lines:
        raw_dh = obj.get("hash") if isinstance(obj, dict) else None
        if isinstance(raw_dh, str) and raw_dh.strip() and (nh := _normalize_stat_hash(raw_dh)):
            by_hash.setdefault(nh, []).append(obj)

    pairs: list[tuple[str, list[dict[str, Any]]]] = []
    used_ids: set[int] = set()
    used_hashes: set[str] = set()
    for pos, (stat_hash, indices) in enumerate(hash_entries):
        matched: list[dict[str, Any]] = []
        # Prefer the dict mod's own hash field first (GGG indices can be reversed on multi-enchants).
        if stat_hash in by_hash:
            matched.extend(md for md in by_hash[stat_hash] if id(md) not in used_ids)
        if not matched:
            seen_idx: set[int] = set()
            for idx in indices:
                if (
                    idx not in seen_idx
                    and 0 <= idx < len(lines)
                    and isinstance(lines[idx], dict)
                    and id(lines[idx]) not in used_ids
                ):
                    seen_idx.add(idx)
                    matched.append(lines[idx])
        if not matched and 0 <= pos < len(lines) and isinstance(lines[pos], dict) and id(lines[pos]) not in used_ids:
            matched.append(lines[pos])
        used_ids.update(id(md) for md in matched)
        used_hashes.add(stat_hash)
        pairs.append((stat_hash, matched))

    for obj in lines:
        if not isinstance(obj, dict) or id(obj) in used_ids:
            continue
        raw_dh = obj.get("hash")
        if isinstance(raw_dh, str) and raw_dh.strip() and (nh := _normalize_stat_hash(raw_dh)) and nh not in used_hashes:
            used_hashes.add(nh)
            matched = [d for d in by_hash.get(nh, [obj]) if id(d) not in used_ids]
            used_ids.update(id(md) for md in matched)
            pairs.append((nh, matched))
    return pairs


def _extract_dict_bucket(
    acc: _ModAcc, bucket: str, hash_entries: list[tuple[str, list[int]]], lines: list[Any], bounds_map: dict[str, tuple[float, float]]
) -> None:
    live_p = live_s = 0
    live_saw = False
    for stat_hash, matched in _pair_dict_mod_lines(hash_entries, lines):
        blist = [b for md in matched if (b := _extract_bounds_from_mod_dict(md)) is not None]
        resolved = (sum(b[0] for b in blist), sum(b[1] for b in blist)) if blist else bounds_map.get(stat_hash)
        if resolved is not None:
            acc.mod_bounds[stat_hash] = resolved
        vals: list[float] = []
        first_label = ""
        for md in matched:
            desc = md.get("description") if isinstance(md.get("description"), str) and md["description"].strip() else md.get("text")
            if isinstance(desc, str) and desc.strip():
                val, label = _parse_mod_line(
                    desc,
                    bounds=resolved,
                    corrupted=acc.corrupted,
                    stat_template=acc.lookup_template(stat_hash),
                )
                if val is not None:
                    vals.append(val)
                if not first_label and label:
                    first_label = label
            if bucket == "explicit" and not acc.saw_tier:
                dp, ds, dsaw = _count_tiers(md.get("mods"))
                live_p, live_s, live_saw = live_p + dp, live_s + ds, (live_saw or dsaw)
        acc.record(bucket, stat_hash, vals, first_label)
        if bucket == "enchant" and stat_hash not in acc.enchant_hashes:
            acc.enchant_hashes.append(stat_hash)
    if bucket == "explicit" and not acc.saw_tier and live_saw:
        _store_affixes(acc.affix_counts, acc.rarity, live_p, live_s)


def _extract_str_bucket(
    acc: _ModAcc, bucket: str, hash_entries: list[tuple[str, list[int]]], lines: list[Any],
    bucket_mods: list[Any], bounds_map: dict[str, tuple[float, float]],
) -> None:
    for pos, (stat_hash, indices) in enumerate(hash_entries):
        resolved = bounds_map.get(stat_hash)
        if resolved is None and pos < len(bucket_mods) and isinstance(bucket_mods[pos], dict):
            mags = bucket_mods[pos].get("magnitudes")
            if isinstance(mags, list) and mags and isinstance(mags[0], dict):
                lo, hi = _to_float(mags[0].get("min")), _to_float(mags[0].get("max"))
                if lo is not None and hi is not None:
                    resolved = (hi, lo) if lo > hi else (lo, hi)
        if resolved is not None:
            acc.mod_bounds[stat_hash] = resolved
        seen_idx: set[int] = set()
        matched = [lines[i] for i in indices if i not in seen_idx and not seen_idx.add(i) and 0 <= i < len(lines) and isinstance(lines[i], str)]
        if not matched and 0 <= pos < len(lines) and isinstance(lines[pos], str):
            matched.append(lines[pos])
        vals, first_label = [], ""
        for lt in matched:
            val, label = _parse_mod_line(
                lt,
                bounds=resolved,
                corrupted=acc.corrupted,
                stat_template=acc.lookup_template(stat_hash),
            )
            if val is not None:
                vals.append(val)
            if not first_label and label:
                first_label = label
        acc.record(bucket, stat_hash, vals, first_label)


class PoE2FeatureExtractor:
    """Extracts structural cliffs, numeric mod rolls, and metadata from PoE2 trade2 entries."""

    def __init__(self, stat_label_lookup: Callable[[str], str | None] | None = None) -> None:
        self._stat_label_lookup = stat_label_lookup

    def extract(self, entry: dict[str, Any], now: datetime | None = None) -> ExtractedItem:
        now_dt = datetime.now(timezone.utc) if now is None else (now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc))
        listing = entry.get("listing") if isinstance(entry.get("listing"), dict) else {}
        item = entry.get("item") if isinstance(entry.get("item"), dict) else {}

        item_name = str(item.get("name") or item.get("typeLine") or item.get("baseType") or "").strip()
        base_type = str(item.get("baseType") or item.get("typeLine") or item_name).strip()
        price = listing.get("price") if isinstance(listing.get("price"), dict) else {}
        raw_cur = price.get("currency")
        indexed_dt = _to_utc_datetime(listing.get("indexed"), fallback=now_dt)
        rarity = _parse_rarity(item)
        raw_ilvl = item.get("ilvl")
        try:
            ilvl = int(raw_ilvl) if raw_ilvl is not None and not isinstance(raw_ilvl, bool) else 0
        except (TypeError, ValueError):
            ilvl = 0

        extended = item.get("extended") if isinstance(item.get("extended"), dict) else {}
        hashes_root = extended.get("hashes") if isinstance(extended.get("hashes"), dict) else {}
        ext_mods = extended.get("mods")
        mods_root = ext_mods if isinstance(ext_mods, dict) and ext_mods else (item.get("mods") if isinstance(item.get("mods"), dict) else {})

        sock_info = extract_socket_info(item, hashes_root)
        pref, suff, saw_tier = _count_tiers(mods_root.get("explicit"))
        affix_counts: dict[str, int] = {}
        if saw_tier or rarity == "rare":
            _store_affixes(affix_counts, rarity, pref, suff)
        is_corrupted = bool(item.get("corrupted", False))
        props = item.get("properties") if isinstance(item.get("properties"), list) else []
        has_sanctified_prop = any(
            isinstance(p, dict) and isinstance(p.get("name"), str) and "sanctified" in p["name"].lower()
            for p in props
        )
        special_mod_counts: dict[str, int] = {
            k: len(hashes_root.get(k) or []) if isinstance(hashes_root.get(k), list) else 0
            for k in ("fractured", "desecrated", "mutated")
        }
        if item.get("mutated"):
            special_mod_counts["mutated"] = max(special_mod_counts["mutated"], 1)
        special_mod_counts["sanctified"] = 1 if (item.get("sanctified") or has_sanctified_prop) else 0
        special_mod_counts["twice_corrupted"] = (
            1 if (item.get("twiceCorrupted") or item.get("twice_corrupted")) else 0
        )
        imp_hashes = hashes_root.get("implicit")
        imp_mods = item.get("implicitMods")
        if is_corrupted:
            if isinstance(imp_hashes, list) and imp_hashes:
                special_mod_counts["corrupted_implicit"] = len(imp_hashes)
            elif isinstance(imp_mods, list) and imp_mods:
                special_mod_counts["corrupted_implicit"] = len(imp_mods)
            else:
                special_mod_counts["corrupted_implicit"] = 0
        else:
            special_mod_counts["corrupted_implicit"] = 0

        acc = _ModAcc(
            rarity,
            saw_tier,
            affix_counts,
            [h for h, _ in _parse_hash_entries(hashes_root.get("enchant"))],
            corrupted=is_corrupted,
            stat_label_lookup=self._stat_label_lookup,
        )

        for bucket, line_key in _MOD_BUCKETS:
            hash_entries = _parse_hash_entries(hashes_root.get(bucket))
            lines = item.get(line_key) if isinstance(item.get(line_key), list) else []
            has_dicts = any(isinstance(x, dict) for x in lines)
            if not hash_entries and not has_dicts:
                continue
            bucket_mods = mods_root.get(bucket) if isinstance(mods_root.get(bucket), list) else []
            bounds_map = _build_bounds_map(bucket_mods)
            if has_dicts:
                _extract_dict_bucket(acc, bucket, hash_entries, lines, bounds_map)
            else:
                _extract_str_bucket(acc, bucket, hash_entries, lines, bucket_mods, bounds_map)

        local_stats = {k: float(v) for k in _LOCAL_STAT_KEYS if (v := _to_float(extended.get(k))) is not None and v > 0.0}
        base_pseudo = _compute_pseudo_stats(acc.pseudo_hashes, acc.mod_values, acc.mod_labels)
        pseudo_stats = compute_rare_composites(local_stats, base_pseudo, acc.mod_values, acc.mod_labels)

        return ExtractedItem(
            listing_id=str(entry.get("id", "")),
            item_name=item_name,
            base_type=base_type,
            rarity=rarity,
            indexed_at=_format_utc(indexed_dt),
            age_hours=max(0.0, (now_dt - indexed_dt).total_seconds() / 3600.0),
            price_amount=_to_float(price.get("amount")),
            price_currency=raw_cur.strip().lower() if isinstance(raw_cur, str) and raw_cur.strip() else None,
            has_buyout_fee=_parse_has_buyout_fee(listing),
            identified=bool(item.get("identified", True)),
            corrupted=bool(item.get("corrupted", False)),
            socket_count=sock_info["socket_count"],
            quality=_parse_quality(item),
            ilvl=ilvl,
            granted_skill_level=max(_extract_skill_level_from_entries(item.get("grantedSkills")), _extract_skill_level_from_entries(item.get("properties"))),
            enchant_hashes=sorted(dict.fromkeys(h for h in acc.enchant_hashes if h)),
            special_mod_counts=special_mod_counts,
            mod_values=acc.mod_values,
            mod_bounds=acc.mod_bounds,
            mod_labels=acc.mod_labels,
            explicit_stat_hashes=acc.explicit_stat_hashes,
            account_name=_parse_account_name(listing),
            fee_gold=_parse_fee_gold(listing),
            socketed_rune_count=sock_info["socketed_rune_count"],
            rune_mod_hashes=sock_info["rune_mod_hashes"],
            rune_mod_labels=sock_info["rune_mod_labels"],
            empty_socket_count=sock_info["empty_socket_count"],
            filled_socket_count=sock_info["filled_socket_count"],
            socketed_rune_names=sock_info["socketed_rune_names"],
            socketed_gem_details=sock_info["socketed_gem_details"],
            local_stats=local_stats,
            affix_counts=acc.affix_counts,
            pseudo_stats=pseudo_stats,
        )
