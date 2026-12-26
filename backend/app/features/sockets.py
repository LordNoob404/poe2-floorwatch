"""Pure socket, rune, and gem extractor for PoE2 trade2 item payloads."""

from __future__ import annotations

import re
from typing import Any

from app.features.markup import (
    _INT_RE,
    _extract_skill_level_from_entries,
    _normalize_stat_hash,
    _parse_hash_entries,
    _strip_poe2_markup,
)

_LEVEL_SKILL_NAME_RE = re.compile(r"Level\s+\d+\s+(.+)", re.IGNORECASE)
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_RUNE_NAME_HINTS: tuple[str, ...] = ("rune", "soul core", "idol", "talisman")


def _slugify(text: str) -> str:
    return _SLUG_RE.sub("_", text.strip().lower()).strip("_")


def _is_skill_gem_socketed_item(si: Any) -> bool:
    if not isinstance(si, dict):
        return False
    if "gemSockets" in si or "support" in si:
        return True
    if si.get("frameType") == 4:
        return True
    ft_id = si.get("frameTypeId")
    if isinstance(ft_id, str) and ft_id.strip().lower() == "gem":
        return True
    sockets = si.get("sockets")
    if isinstance(sockets, list):
        if any(isinstance(s, dict) and s.get("type") == "gem" for s in sockets):
            return True
    return False


def _is_rune_socketed_item(si: dict[str, Any]) -> bool:
    if si.get("frameType") == 5:
        return True
    ft_id = si.get("frameTypeId")
    if isinstance(ft_id, str) and ft_id.strip().lower() == "currency":
        return True
    props = si.get("properties")
    if isinstance(props, list):
        for prop in props:
            if not isinstance(prop, dict):
                continue
            pname = prop.get("name")
            if isinstance(pname, str) and _strip_poe2_markup(pname).lower() in ("rune", "augment"):
                return True
    raw_name = str(si.get("name") or si.get("typeLine") or si.get("baseType") or "").lower()
    if any(hint in raw_name for hint in _RUNE_NAME_HINTS):
        return True
    sock_idx = si.get("socket")
    if isinstance(sock_idx, int) and not isinstance(sock_idx, bool):
        return True
    return False


def _collect_innate_skills(
    item: dict[str, Any],
    hashes_root: dict[str, Any],
) -> tuple[set[str], set[str]]:
    innate_names: set[str] = set()
    innate_slugs: set[str] = set()

    granted = item.get("grantedSkills")
    if isinstance(granted, list):
        for gs in granted:
            if not isinstance(gs, dict):
                continue
            values = gs.get("values")
            if isinstance(values, list):
                for v in values:
                    text = v[0] if isinstance(v, (list, tuple)) and v else v
                    if isinstance(text, str):
                        m = _LEVEL_SKILL_NAME_RE.search(_strip_poe2_markup(text))
                        if m:
                            sname = m.group(1).strip()
                            innate_names.add(sname.lower())
                            innate_slugs.add(_slugify(sname))
            gname = gs.get("name")
            if isinstance(gname, str):
                cleaned = _strip_poe2_markup(gname)
                m = _LEVEL_SKILL_NAME_RE.search(cleaned)
                if m:
                    sname = m.group(1).strip()
                    innate_names.add(sname.lower())
                    innate_slugs.add(_slugify(sname))
                elif cleaned and cleaned.lower() != "grants skill":
                    innate_names.add(cleaned.lower())
                    innate_slugs.add(_slugify(cleaned))
            ghash = gs.get("hash")
            if isinstance(ghash, str) and "." in ghash:
                slug = _slugify(ghash.rsplit(".", 1)[1])
                if slug:
                    innate_slugs.add(slug)

    for sh, _ in _parse_hash_entries(hashes_root.get("skill")):
        if "." in sh:
            slug = _slugify(sh.rsplit(".", 1)[1])
            if slug:
                innate_slugs.add(slug)

    return innate_names, innate_slugs


def _parse_gem_level(gem: dict[str, Any]) -> int:
    props = gem.get("properties")
    if isinstance(props, list):
        for prop in props:
            if not isinstance(prop, dict):
                continue
            pname = prop.get("name")
            if not isinstance(pname, str) or _strip_poe2_markup(pname).lower() != "level":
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
    return _extract_skill_level_from_entries([gem])


def _extract_rune_mods(
    rune_mods: Any,
    hashes_root: dict[str, Any],
) -> tuple[list[str], list[str]]:
    rune_mod_hashes: list[str] = []
    rune_mod_labels: list[str] = []
    seen_rune: set[str] = set()

    for h, _ in _parse_hash_entries(hashes_root.get("rune")):
        if h not in seen_rune:
            seen_rune.add(h)
            rune_mod_hashes.append(h)

    if isinstance(rune_mods, list):
        for rm in rune_mods:
            if isinstance(rm, dict):
                if isinstance(rm.get("hash"), str) and rm["hash"].strip():
                    nh = _normalize_stat_hash(rm["hash"])
                    if nh and nh not in seen_rune:
                        seen_rune.add(nh)
                        rune_mod_hashes.append(nh)
                rdesc = rm.get("description")
                if not isinstance(rdesc, str) or not rdesc.strip():
                    rdesc = rm.get("text")
                if isinstance(rdesc, str) and rdesc.strip():
                    cleaned_r = _strip_poe2_markup(rdesc)
                    if cleaned_r:
                        rune_mod_labels.append(cleaned_r)
            elif isinstance(rm, str) and rm.strip():
                cleaned_r = _strip_poe2_markup(rm)
                if cleaned_r:
                    rune_mod_labels.append(cleaned_r)

    return rune_mod_hashes, rune_mod_labels


def extract_socket_info(
    item: dict[str, Any],
    hashes_root: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract augment socket counts, rune metadata, and innate-vs-socketed gem details."""
    hroot = hashes_root if isinstance(hashes_root, dict) else {}
    sockets = item.get("sockets")
    socket_count = len(sockets) if isinstance(sockets, list) else 0
    socketed_items = item.get("socketedItems")
    rune_mods = item.get("runeMods")

    innate_names, innate_slugs = _collect_innate_skills(item, hroot)
    non_gem_socketed = 0
    socketed_rune_names: list[str] = []
    socketed_gem_details: list[dict[str, Any]] = []

    if isinstance(socketed_items, list):
        for si in socketed_items:
            if not isinstance(si, dict):
                continue
            if _is_skill_gem_socketed_item(si):
                gem_name = str(si.get("name") or si.get("typeLine") or si.get("baseType") or "").strip()
                gem_slug = _slugify(gem_name)
                is_support = bool(si.get("support", False))
                is_innate = (not is_support) and (
                    gem_name.lower() in innate_names
                    or (bool(gem_slug) and gem_slug in innate_slugs)
                )
                if isinstance(si.get("gemSockets"), list):
                    gem_sockets = len(si["gemSockets"])
                elif isinstance(si.get("sockets"), list):
                    gem_sockets = len(si["sockets"])
                else:
                    gem_sockets = 0
                socketed_gem_details.append(
                    {
                        "name": gem_name,
                        "level": _parse_gem_level(si),
                        "is_innate": is_innate,
                        "is_support": is_support,
                        "gem_sockets": gem_sockets,
                        "kind": "innate_skill" if is_innate else "socketed_gem",
                    }
                )
            else:
                non_gem_socketed += 1
                if _is_rune_socketed_item(si):
                    rname = str(si.get("name") or si.get("typeLine") or si.get("baseType") or "").strip()
                    if rname:
                        socketed_rune_names.append(rname)

    rune_mod_count = len(rune_mods) if isinstance(rune_mods, list) else 0
    socketed_rune_count = max(non_gem_socketed, rune_mod_count)

    if non_gem_socketed > 0:
        filled_socket_count = min(socket_count, non_gem_socketed)
    elif socketed_rune_count > 0:
        filled_socket_count = min(socket_count, socketed_rune_count)
    else:
        filled_socket_count = 0
    empty_socket_count = max(0, socket_count - filled_socket_count)

    rune_mod_hashes, rune_mod_labels = _extract_rune_mods(rune_mods, hroot)

    return {
        "socket_count": socket_count,
        "socketed_rune_count": socketed_rune_count,
        "rune_mod_hashes": rune_mod_hashes,
        "rune_mod_labels": rune_mod_labels,
        "empty_socket_count": empty_socket_count,
        "filled_socket_count": filled_socket_count,
        "socketed_rune_names": socketed_rune_names,
        "socketed_gem_details": socketed_gem_details,
    }
