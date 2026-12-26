"""Pure text, timestamp, metadata, and mod-line parsing helpers for PoE2 payloads."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

_SKILL_LEVEL_RE = re.compile(r"Level\s+(\d+)", re.IGNORECASE)
_INT_RE = re.compile(r"[+-]?(\d+)")
_RANGE_RE = re.compile(r"([+-]?\d+(?:\.\d+)?)\s+to\s+([+-]?\d+(?:\.\d+)?)", re.IGNORECASE)
_NUM_RE = re.compile(r"[+-]?\d+(?:\.\d+)?")
_LABEL_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_MARKUP_PIPE_RE = re.compile(r"\[[^|\[\]]+\|([^\[\]]+)\]")
_MARKUP_PLAIN_RE = re.compile(r"\[([^\[\]]+)\]")
_FRAME_TYPE_RARITY = {0: "normal", 1: "magic", 2: "rare", 3: "unique"}
_ELE_RES_NAMES: tuple[str, ...] = ("fire", "cold", "lightning")
_ATTR_NAMES: tuple[str, ...] = ("strength", "dexterity", "intelligence")


def _strip_poe2_markup(text: str) -> str:
    return " ".join(_MARKUP_PLAIN_RE.sub(r"\1", _MARKUP_PIPE_RE.sub(r"\1", text)).split())


def _normalize_stat_hash(stat_hash: str) -> str:
    h = stat_hash.strip()
    return h[5:] if h.startswith("stat.") else h


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        s = val.strip().rstrip("%")
        if s:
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
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_has_buyout_fee(listing: dict[str, Any]) -> bool:
    fee = listing.get("fee")
    if isinstance(fee, dict) and len(fee) > 0:
        return True
    if isinstance(fee, (int, float)) and not isinstance(fee, bool) and fee > 0:
        return True
    method = listing.get("method")
    return isinstance(method, str) and method.strip().lower() == "instant"


def _parse_account_name(listing: dict[str, Any]) -> str | None:
    account = listing.get("account")
    name = account.get("name") if isinstance(account, dict) else None
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


def _parse_fee_gold(listing: dict[str, Any]) -> int | None:
    fee = listing.get("fee")
    if isinstance(fee, dict):
        amt = _to_float(fee.get("amount"))
        return int(amt) if amt is not None and amt > 0 else None
    if isinstance(fee, (int, float)) and not isinstance(fee, bool) and fee > 0:
        return int(fee)
    return None


def _parse_rarity(item: dict[str, Any]) -> str:
    raw_rarity = item.get("rarity")
    if isinstance(raw_rarity, str) and raw_rarity.strip():
        return raw_rarity.strip().lower()
    ft = item.get("frameType")
    if isinstance(ft, int) and not isinstance(ft, bool):
        return _FRAME_TYPE_RARITY.get(ft, "unknown")
    return "unknown"


def _parse_quality(item: dict[str, Any]) -> int:
    props = item.get("properties")
    if not isinstance(props, list):
        return 0
    for prop in props:
        if not isinstance(prop, dict):
            continue
        name = prop.get("name")
        if not isinstance(name, str) or _strip_poe2_markup(name).lower() != "quality":
            continue
        values = prop.get("values")
        if isinstance(values, list):
            for v in values:
                text = v[0] if isinstance(v, (list, tuple)) and v else v
                if isinstance(text, str) and (m := _INT_RE.search(text)):
                    return int(m.group(1))
                if isinstance(text, (int, float)) and not isinstance(text, bool):
                    return int(text)
    return 0


def _extract_skill_level_from_entries(entries: Any) -> int:
    if not isinstance(entries, list):
        return 0
    best = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        lvl = entry.get("level")
        if isinstance(lvl, (int, float)) and not isinstance(lvl, bool):
            best = max(best, int(lvl))
        name = entry.get("name")
        if isinstance(name, str) and (m := _SKILL_LEVEL_RE.search(name)):
            best = max(best, int(m.group(1)))
        values = entry.get("values")
        if isinstance(values, list):
            for v in values:
                text = v[0] if isinstance(v, (list, tuple)) and v else v
                if isinstance(text, str) and (m := _SKILL_LEVEL_RE.search(text)):
                    best = max(best, int(m.group(1)))
    return best


def _parse_hash_entries(raw_entries: Any) -> list[tuple[str, list[int]]]:
    if not isinstance(raw_entries, list):
        return []
    parsed: list[tuple[str, list[int]]] = []
    for entry in raw_entries:
        if not isinstance(entry, (list, tuple)) or not entry or not isinstance(entry[0], str) or not entry[0]:
            continue
        stat_hash = _normalize_stat_hash(entry[0])
        if not stat_hash:
            continue
        indices: list[int] = []
        if len(entry) >= 2:
            raw_idx = entry[1]
            if isinstance(raw_idx, int) and not isinstance(raw_idx, bool):
                indices.append(raw_idx)
            elif isinstance(raw_idx, (list, tuple)):
                indices.extend(i for i in raw_idx if isinstance(i, int) and not isinstance(i, bool))
        parsed.append((stat_hash, indices))
    return parsed


def _parse_mod_line(line: str, bounds: tuple[float, float] | None = None) -> tuple[float | None, str]:
    text = _strip_poe2_markup(line)
    if (rm := _RANGE_RE.search(text)):
        value: float | None = (float(rm.group(1)) + float(rm.group(2))) / 2.0
        return value, " ".join(_RANGE_RE.sub("# to #", text).split())

    b_lo, b_hi = (None, None)
    if bounds is not None:
        b_lo, b_hi = (bounds[0], bounds[1]) if bounds[0] <= bounds[1] else (bounds[1], bounds[0])

    nums = _NUM_RE.findall(text)
    if not nums:
        value = None
    elif len(nums) == 1 or b_lo is None or b_hi is None:
        value = float(nums[0])
    else:
        vals = [float(n) for n in nums]
        inside = [i for i, v in enumerate(vals) if (b_lo - 1e-9) <= v <= (b_hi + 1e-9)]
        if not inside and b_hi < 0.0:
            inside = [i for i, v in enumerate(vals) if (abs(b_hi) - 1e-9) <= v <= (abs(b_lo) + 1e-9)]
        if inside:
            value = vals[inside[-1]]  # prefer last numeric token inside bounds
        else:
            def _dist(v: float) -> float:
                if b_hi < 0.0 and v > 0.0:
                    alo, ahi = abs(b_hi), abs(b_lo)
                    return 0.0 if alo <= v <= ahi else min(abs(v - alo), abs(v - ahi))
                return (b_lo - v) if v < b_lo else ((v - b_hi) if v > b_hi else 0.0)
            value = vals[min(range(len(vals)), key=lambda i: (_dist(vals[i]), -i))]

    if value is not None and value > 0.0 and b_lo is not None and b_hi is not None and b_hi < 0.0:
        if (abs(b_hi) - 1e-9) <= value <= (abs(b_lo) + 1e-9):
            value = -value

    return value, " ".join(_LABEL_NUM_RE.sub("#", text).split())


def _extract_bounds_from_mod_dict(mod_entry: dict[str, Any]) -> tuple[float, float] | None:
    sub_mods = mod_entry.get("mods")
    if isinstance(sub_mods, list) and sub_mods:
        candidates = [sm for sm in sub_mods if isinstance(sm, dict)]
    elif isinstance(mod_entry.get("magnitudes"), list):
        candidates = [mod_entry]
    else:
        return None

    total_lo, total_hi, found = 0.0, 0.0, False
    for sm in candidates:
        mags = sm.get("magnitudes")
        if not isinstance(mags, list):
            continue
        pairs: list[tuple[float, float]] = []
        for mag in mags:
            if not isinstance(mag, dict):
                continue
            lo, hi = _to_float(mag.get("min")), _to_float(mag.get("max"))
            if lo is not None and hi is not None:
                pairs.append((hi, lo) if lo > hi else (lo, hi))
        if not pairs:
            continue
        sm_lo, sm_hi = ((pairs[0][0] + pairs[1][0]) / 2.0, (pairs[0][1] + pairs[1][1]) / 2.0) if len(pairs) == 2 else pairs[0]
        total_lo, total_hi, found = total_lo + sm_lo, total_hi + sm_hi, True
    return (total_lo, total_hi) if found else None


def _build_bounds_map(bucket_mods: Any) -> dict[str, tuple[float, float]]:
    if not isinstance(bucket_mods, list):
        return {}
    bounds: dict[str, tuple[float, float]] = {}
    for mod in bucket_mods:
        mags = mod.get("magnitudes") if isinstance(mod, dict) else None
        if not isinstance(mags, list):
            continue
        per_mod: dict[str, list[tuple[float, float]]] = {}
        for mag in mags:
            if not isinstance(mag, dict) or not isinstance(mag.get("hash"), str) or not mag["hash"]:
                continue
            h = _normalize_stat_hash(mag["hash"])
            lo, hi = _to_float(mag.get("min")), _to_float(mag.get("max"))
            if h and lo is not None and hi is not None:
                per_mod.setdefault(h, []).append((hi, lo) if lo > hi else (lo, hi))
        for h, pairs in per_mod.items():
            # Two magnitudes inside one mod -> range average; separate mods -> hybrid sum.
            mb = ((pairs[0][0] + pairs[1][0]) / 2.0, (pairs[0][1] + pairs[1][1]) / 2.0) if len(pairs) == 2 else pairs[0]
            bounds[h] = (bounds[h][0] + mb[0], bounds[h][1] + mb[1]) if h in bounds else mb
    return bounds


def _compute_pseudo_stats(
    pseudo_hashes: set[str],
    mod_values: dict[str, float],
    mod_labels: dict[str, str],
) -> dict[str, float]:
    total_ele_res = total_chaos_res = total_attributes = 0.0
    skip_res = ("maximum", "penetrat", "exposure", "reduction", "over", "against")
    for h in pseudo_hashes:
        val = mod_values.get(h)
        label = mod_labels.get(h, "").lower()
        if val is None or val == 0.0 or not label:
            continue
        if "resistance" in label and not any(tok in label for tok in skip_res):
            if "all elemental resistances" in label:
                total_ele_res += 3.0 * val
            else:
                total_ele_res += float(sum(1 for ele in _ELE_RES_NAMES if ele in label)) * val
                if "chaos" in label:
                    total_chaos_res += val
        if "requirement" not in label and "%" not in label:
            if "all attributes" in label:
                total_attributes += 3.0 * val
            else:
                hits = sum(1 for a in _ATTR_NAMES if (f"to {a}" in label or f"and {a}" in label))
                total_attributes += float(hits) * val
    total_all_res = total_ele_res + total_chaos_res
    return {
        k: v
        for k, v in (("total_ele_res", total_ele_res), ("total_all_res", total_all_res), ("total_attributes", total_attributes))
        if v != 0.0
    }
