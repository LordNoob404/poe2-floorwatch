"""Regression tests for multi-number mod parsing and dict-mod hash pairing bugs."""

from __future__ import annotations

import pytest

from app.features.corruption import classify_corrupted_rolls
from app.features.extractor import PoE2FeatureExtractor
from app.features.markup import _parse_mod_line


@pytest.mark.parametrize(
    ("line", "bounds", "corrupted", "template", "expected"),
    [
        # Threaded Light exact cases — previously returned 10.0 from "per 10 Spirit".
        ("12% increased [Spell] Damage per 10 [Spirit]", (8.0, 12.0), False, None, 12.0),
        ("12% increased [Spell] Damage per 10 [Spirit]", (8.0, 12.0), True, None, 12.0),
        ("12% increased [Spell] Damage per 10 [Spirit]", (8.0, 12.0), True, "#% increased Spell Damage per 10 Spirit", 12.0),
        ("15% increased [Spell] Damage per 10 [Spirit]", (8.0, 12.0), True, None, 15.0),
        ("15% increased [Spell] Damage per 10 [Spirit]", (8.0, 12.0), True, "#% increased Spell Damage per 10 Spirit", 15.0),
        ("6% increased [Spell] Damage per 10 [Spirit]", (8.0, 12.0), True, None, 6.0),
        ("6% increased [Spell] Damage per 10 [Spirit]", (8.0, 12.0), True, "#% increased Spell Damage per 10 Spirit", 6.0),
        ("8% increased [Spell] Damage per 10 [Spirit]", (8.0, 12.0), False, None, 8.0),
        # Fixed-clause prefixes.
        ("Every 4 seconds, gain +20% Attack Speed", (15.0, 25.0), False, None, 20.0),
        ("Every 12 seconds, 15% increased Speed", (10.0, 20.0), False, None, 15.0),
        # Rolled value after "per" when leading number is fixed outside bounds.
        ("1% more Unarmed Damage per 15 Strength", (10.0, 20.0), False, None, 15.0),
        ("1% more Unarmed Damage per 15 Strength", (10.0, 20.0), False, "1% more Unarmed Damage per # Strength", 15.0),
        # Negative bounds with corrupted Vaal expansion.
        ("15% reduced Skill Cost", (-12.0, -8.0), True, "#% reduced Skill Cost", -15.0),
    ],
)
def test_parse_mod_line_disambiguates_multi_number_and_vaal_rolls(
    line: str,
    bounds: tuple[float, float],
    corrupted: bool,
    template: str | None,
    expected: float,
) -> None:
    val, label = _parse_mod_line(line, bounds=bounds, corrupted=corrupted, stat_template=template)
    assert val == pytest.approx(expected)
    assert isinstance(label, str) and len(label) > 0


def test_dict_mod_hash_pairing_prefers_own_hash_over_reversed_indices() -> None:
    """Reproduces listing 98d2eecb9fae where extended.hashes.enchant indices were [1], [0]."""
    entry = {
        "id": "98d2eecb9fae_repro",
        "listing": {"indexed": "2026-12-26T00:00:00Z", "price": {"amount": 5, "currency": "divine"}, "fee": {"amount": 5000}},
        "item": {
            "name": "Liminal Coil",
            "typeLine": "Twisted Wand",
            "baseType": "Twisted Wand",
            "rarity": "Unique",
            "corrupted": True,
            "enchantMods": [
                {
                    "description": "Gain 15 Mana per enemy killed",
                    "domain": "enchant",
                    "hash": "stat.enchant.stat_1368271171",
                    "mods": [{"magnitudes": [{"min": "10", "max": "15"}]}],
                },
                {
                    "description": "21% increased [Freeze|Freeze] Buildup",
                    "domain": "enchant",
                    "hash": "stat.enchant.stat_473429811",
                    "mods": [{"magnitudes": [{"min": "20", "max": "30"}]}],
                },
            ],
            "extended": {
                "hashes": {
                    "enchant": [
                        ["enchant.stat_1368271171", [1]],
                        ["enchant.stat_473429811", [0]],
                    ]
                }
            },
        },
    }
    ext = PoE2FeatureExtractor().extract(entry)
    assert ext.mod_values["enchant.stat_1368271171"] == pytest.approx(15.0)
    assert ext.mod_values["enchant.stat_473429811"] == pytest.approx(21.0)


def test_extractor_threaded_light_corrupted_15_spell_per_spirit() -> None:
    entry = {
        "id": "eb9112a28633_repro",
        "listing": {"indexed": "2026-12-26T00:00:00Z", "price": {"amount": 18, "currency": "divine"}, "fee": {"amount": 9000}},
        "item": {
            "name": "Threaded Light",
            "typeLine": "Woven Focus",
            "baseType": "Woven Focus",
            "rarity": "Unique",
            "corrupted": True,
            "explicitMods": [
                {
                    "description": "53% increased [EnergyShield|Energy Shield]",
                    "domain": "explicit",
                    "hash": "stat.explicit.stat_4015621042",
                    "mods": [{"magnitudes": [{"min": "50", "max": "70"}]}],
                },
                {
                    "description": "15% increased [Spell] Damage per 10 [Spirit]",
                    "domain": "explicit",
                    "hash": "stat.explicit.stat_2412053423",
                    "mods": [{"magnitudes": [{"min": "8", "max": "12"}]}],
                },
            ],
            "extended": {
                "hashes": {
                    "explicit": [
                        ["explicit.stat_4015621042", [0]],
                        ["explicit.stat_2412053423", [1]],
                    ]
                }
            },
        },
    }
    templates = {"explicit.stat_2412053423": "#% increased Spell Damage per 10 Spirit"}
    ext = PoE2FeatureExtractor(stat_label_lookup=templates.get).extract(entry)
    assert ext.mod_values["explicit.stat_2412053423"] == pytest.approx(15.0)
    assert ext.mod_values["explicit.stat_4015621042"] == pytest.approx(53.0)
    over, under, regime = classify_corrupted_rolls(
        ext.corrupted, ext.mod_values, ext.mod_bounds, ext.explicit_stat_hashes
    )
    assert over == 1
    assert under == 0
    assert regime == "over"
