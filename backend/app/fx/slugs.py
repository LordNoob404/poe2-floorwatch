"""Bidirectional currency slug canonicalization for PoE2 trade and FX feeds."""

from __future__ import annotations

import re

# Canonical PoE2 trade slugs mapped to their standard display names.
CANONICAL_DISPLAY_NAMES: dict[str, str] = {
    # Core PoE2 trade slugs
    "exalted": "Exalted Orb",
    "divine": "Divine Orb",
    "chaos": "Chaos Orb",
    "alch": "Orb of Alchemy",
    "regal": "Regal Orb",
    "vaal": "Vaal Orb",
    "annul": "Orb of Annulment",
    "chance": "Orb of Chance",
    "mirror": "Mirror of Kalandra",
    "aug": "Orb of Augmentation",
    "transmute": "Orb of Transmutation",
    "artificers": "Artificer's Orb",
    "gcp": "Gemcutter's Prism",
    "mirror-shard": "Mirror Shard",
    # Additional common PoE2 currencies (from live poe.ninja captures)
    "scrap": "Armourer's Scrap",
    "whetstone": "Blacksmith's Whetstone",
    "bauble": "Glassblower's Bauble",
    "etcher": "Arcanist's Etcher",
    "wisdom": "Scroll of Wisdom",
    "fracturing-orb": "Fracturing Orb",
    "hinekoras-lock": "Hinekora's Lock",
    "greater-exalted-orb": "Greater Exalted Orb",
    "perfect-exalted-orb": "Perfect Exalted Orb",
    "greater-chaos-orb": "Greater Chaos Orb",
    "perfect-chaos-orb": "Perfect Chaos Orb",
    "greater-regal-orb": "Greater Regal Orb",
    "perfect-regal-orb": "Perfect Regal Orb",
    "lesser-jewellers-orb": "Lesser Jeweller's Orb",
    "greater-jewellers-orb": "Greater Jeweller's Orb",
    "perfect-jewellers-orb": "Perfect Jeweller's Orb",
    "greater-orb-of-augmentation": "Greater Orb of Augmentation",
    "perfect-orb-of-augmentation": "Perfect Orb of Augmentation",
    "greater-orb-of-transmutation": "Greater Orb of Transmutation",
    "perfect-orb-of-transmutation": "Perfect Orb of Transmutation",
    "artificers-shard": "Artificer's Shard",
    "chance-shard": "Chance Shard",
    "regal-shard": "Regal Shard",
    "transmutation-shard": "Transmutation Shard",
}

_EXTRA_ALIASES: dict[str, str] = {
    "exalt": "exalted",
    "exalts": "exalted",
    "ex": "exalted",
    "exa": "exalted",
    "exalted-orb": "exalted",
    "exalted-orbs": "exalted",
    "greater-exalt": "greater-exalted-orb",
    "perfect-exalt": "perfect-exalted-orb",
    "div": "divine",
    "divs": "divine",
    "divine-orb": "divine",
    "divine-orbs": "divine",
    "c": "chaos",
    "chaos-orb": "chaos",
    "chaos-orbs": "chaos",
    "greater-chaos": "greater-chaos-orb",
    "perfect-chaos": "perfect-chaos-orb",
    "alchemy": "alch",
    "alchs": "alch",
    "alchemy-orb": "alch",
    "orb-of-alchemy": "alch",
    "regal-orb": "regal",
    "regals": "regal",
    "greater-regal": "greater-regal-orb",
    "perfect-regal": "perfect-regal-orb",
    "vaal-orb": "vaal",
    "vaal-orbs": "vaal",
    "annulment": "annul",
    "orb-of-annulment": "annul",
    "chance-orb": "chance",
    "orb-of-chance": "chance",
    "mirror-of-kalandra": "mirror",
    "augmentation": "aug",
    "orb-of-augmentation": "aug",
    "transmutation": "transmute",
    "orb-of-transmutation": "transmute",
    "artificer": "artificers",
    "artificers-orb": "artificers",
    "gemcutter": "gcp",
    "gemcutters-prism": "gcp",
    "armourers-scrap": "scrap",
    "blacksmiths-whetstone": "whetstone",
    "glassblowers-bauble": "bauble",
    "arcanists-etcher": "etcher",
    "scroll-of-wisdom": "wisdom",
}


def _normalize_key(raw: str) -> str:
    text = raw.strip().lower()
    text = text.replace("’", "").replace("'", "")
    text = re.sub(r"[\s_]+", "-", text)
    text = re.sub(r"-+", "-", text)
    return text.strip("-")


def _build_alias_map() -> dict[str, str]:
    mapping: dict[str, str] = {}
    for slug, display in CANONICAL_DISPLAY_NAMES.items():
        mapping[_normalize_key(slug)] = slug
        mapping[_normalize_key(display)] = slug
    for alias, slug in _EXTRA_ALIASES.items():
        mapping[_normalize_key(alias)] = slug
    return mapping


_ALIAS_TO_SLUG: dict[str, str] = _build_alias_map()


def canonicalize_slug(raw: str | None) -> str | None:
    """Map a trade slug, API id, alias, or display name to its canonical slug.

    Returns None when input is empty or not recognized.
    """
    if not raw or not isinstance(raw, str):
        return None
    key = _normalize_key(raw)
    if not key:
        return None
    return _ALIAS_TO_SLUG.get(key)


def is_known_slug(slug: str) -> bool:
    """Return True if slug is a known canonical PoE2 currency slug."""
    return slug in CANONICAL_DISPLAY_NAMES


def display_name_for_slug(slug: str) -> str | None:
    """Return the human-readable display name for a canonical slug."""
    return CANONICAL_DISPLAY_NAMES.get(slug)
