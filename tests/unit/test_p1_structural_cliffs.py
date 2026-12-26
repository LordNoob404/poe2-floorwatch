"""Unit tests for P1 #9 PoE2 structural price cliffs, canonical multi-enchant, and net-price floor guard."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from app.features.extractor import PoE2FeatureExtractor
from app.ml.features_matrix import _candidate_to_vector, compute_feature_schema_and_weights
from app.ml.hierarchy import _bucket_hierarchy, canonical_enchant_key as hier_canonical_enchant_key
from app.ml.pareto_parse import canonical_enchant_key, make_bucket_key, parse_listing_for_pareto
from app.ml.quantile_model import (
    _filter_clean_rows_with_weights,
    predict_model_details,
    train_quantile_model,
)
from app.schemas import ExtractedItem

NOW = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)
NOW_ISO = "2026-12-25T22:00:00Z"


def _make_base_entry(entry_id: str, item_overrides: dict[str, Any]) -> dict[str, Any]:
    item: dict[str, Any] = {
        "name": "Astramentis",
        "baseType": "Stellar Amulet",
        "rarity": "unique",
        "ilvl": 82,
        "identified": True,
        "corrupted": False,
        "extended": {"hashes": {}},
    }
    item.update(item_overrides)
    return {
        "id": entry_id,
        "listing": {
            "indexed": NOW_ISO,
            "price": {"amount": 10.0, "currency": "divine"},
            "fee": {"amount": 15000, "currency": "gold"},
        },
        "item": item,
    }


def test_extractor_structural_cliffs_and_clean_vs_corrupted_implicit() -> None:
    ext = PoE2FeatureExtractor()

    clean_item = ext.extract(
        _make_base_entry(
            "clean_imp",
            {
                "corrupted": False,
                "implicitMods": ["+10 to all Attributes"],
                "extended": {"hashes": {"implicit": [["implicit.stat_all_attr", [0]]]}},
            },
        ),
        now=NOW,
    )
    assert clean_item.special_mod_counts["sanctified"] == 0
    assert clean_item.special_mod_counts["twice_corrupted"] == 0
    assert clean_item.special_mod_counts["mutated"] == 0
    assert clean_item.special_mod_counts["corrupted_implicit"] == 0

    sanct_flag = ext.extract(_make_base_entry("sanct_1", {"sanctified": True}), now=NOW)
    assert sanct_flag.special_mod_counts["sanctified"] == 1

    sanct_prop = ext.extract(
        _make_base_entry("sanct_2", {"properties": [{"name": "[Sanctified]", "values": []}]}),
        now=NOW,
    )
    assert sanct_prop.special_mod_counts["sanctified"] == 1

    twice_camel = ext.extract(_make_base_entry("tc_1", {"twiceCorrupted": True}), now=NOW)
    twice_snake = ext.extract(_make_base_entry("tc_2", {"twice_corrupted": True}), now=NOW)
    assert twice_camel.special_mod_counts["twice_corrupted"] == 1
    assert twice_snake.special_mod_counts["twice_corrupted"] == 1

    mut_flag = ext.extract(_make_base_entry("mut_1", {"mutated": True}), now=NOW)
    assert mut_flag.special_mod_counts["mutated"] == 1

    mut_both = ext.extract(
        _make_base_entry(
            "mut_2",
            {
                "mutated": True,
                "extended": {
                    "hashes": {
                        "mutated": [["mutated.stat_a", [0]], ["mutated.stat_b", [1]]],
                    }
                },
            },
        ),
        now=NOW,
    )
    assert mut_both.special_mod_counts["mutated"] == 2

    corr_imp_hashes = ext.extract(
        _make_base_entry(
            "ci_1",
            {
                "corrupted": True,
                "implicitMods": ["+15 to Spirit", "+5% to Fire Resistance"],
                "extended": {
                    "hashes": {
                        "implicit": [
                            ["implicit.stat_spirit", [0]],
                            ["implicit.stat_fire", [1]],
                        ]
                    }
                },
            },
        ),
        now=NOW,
    )
    assert corr_imp_hashes.special_mod_counts["corrupted_implicit"] == 2

    corr_imp_mods_fallback = ext.extract(
        _make_base_entry(
            "ci_2",
            {
                "corrupted": True,
                "implicitMods": ["+15 to Spirit"],
                "extended": {"hashes": {}},
            },
        ),
        now=NOW,
    )
    assert corr_imp_mods_fallback.special_mod_counts["corrupted_implicit"] == 1


def test_extractor_deduplicates_and_sorts_enchant_hashes() -> None:
    ext = PoE2FeatureExtractor()

    str_a = ext.extract(
        _make_base_entry(
            "enc_str_a",
            {
                "enchantMods": ["Mod Z", "Mod A", "Mod Z dup"],
                "extended": {
                    "hashes": {
                        "enchant": [
                            ["enchant.stat_z", [0]],
                            ["enchant.stat_a", [1]],
                            ["enchant.stat_z", [2]],
                        ]
                    }
                },
            },
        ),
        now=NOW,
    )
    str_b = ext.extract(
        _make_base_entry(
            "enc_str_b",
            {
                "enchantMods": ["Mod A", "Mod Z"],
                "extended": {
                    "hashes": {
                        "enchant": [
                            ["enchant.stat_a", [0]],
                            ["enchant.stat_z", [1]],
                        ]
                    }
                },
            },
        ),
        now=NOW,
    )
    assert str_a.enchant_hashes == ["enchant.stat_a", "enchant.stat_z"]
    assert str_a.enchant_hashes == str_b.enchant_hashes

    dict_item = ext.extract(
        _make_base_entry(
            "enc_dict",
            {
                "enchantMods": [
                    {"description": "25% increased Spell Damage", "hash": "stat.enchant.stat_z"},
                    {"description": "10% increased Cast Speed", "hash": "stat.enchant.stat_a"},
                    {"description": "5% increased Area", "hash": "stat.enchant.stat_m"},
                ],
                "extended": {"hashes": {"enchant": []}},
            },
        ),
        now=NOW,
    )
    assert dict_item.enchant_hashes == ["enchant.stat_a", "enchant.stat_m", "enchant.stat_z"]


def test_canonical_enchant_key_order_independence_across_modules(tmp_path: Path) -> None:
    assert hier_canonical_enchant_key is canonical_enchant_key
    assert canonical_enchant_key(None) == "none"
    assert canonical_enchant_key([]) == "none"
    assert canonical_enchant_key(["", ""]) == "none"
    assert canonical_enchant_key(["enc.a"]) == "enc.a"
    assert canonical_enchant_key(["enc.a", "enc.a"]) == "enc.a"
    assert canonical_enchant_key(["enc.b", "enc.a"]) == "enc.a+enc.b"
    assert canonical_enchant_key(["enc.a", "enc.b"]) == "enc.a+enc.b"
    assert canonical_enchant_key(["enc.c", "enc.a", "enc.b"]) == "enc.a+enc.b"

    # Single-enchant bucket key format stays 100% unchanged.
    assert make_bucket_key(20, 1, True, ["enc.a"]) == "skill20|sock1|corr1|enc:enc.a"
    assert make_bucket_key(0, 2, False, []) == "skill0|sock2|corr0|enc:none"

    # Multi-enchant bucket key is order-independent.
    k1 = make_bucket_key(0, 2, True, ["enc.h2", "enc.h1"])
    k2 = make_bucket_key(0, 2, True, ["enc.h1", "enc.h2"])
    assert k1 == k2 == "skill0|sock2|corr1|enc:enc.h1+enc.h2"

    # pareto_parse uses canonical_enchant_key.
    row1 = {
        "listing_id": "p1",
        "price_exalt": 100.0,
        "fx_status": "ok",
        "features": {"corrupted": True, "socket_count": 2, "enchant_hashes": ["enc.h2", "enc.h1"]},
    }
    row2 = {
        "listing_id": "p2",
        "price_exalt": 100.0,
        "fx_status": "ok",
        "features": {"corrupted": True, "socket_count": 2, "enchant_hashes": ["enc.h1", "enc.h2"]},
    }
    p1 = parse_listing_for_pareto(row1)
    p2 = parse_listing_for_pareto(row2)
    assert p1 is not None and p2 is not None
    assert p1.primary_enc == p2.primary_enc == "enc.h1+enc.h2"

    # _bucket_hierarchy keeps multi-enchant composite key intact.
    chain = _bucket_hierarchy(0, 2, True, "enc.h1+enc.h2", vaal_regime="over")
    assert chain[0] == "skill0|sock2|corr1|enc:enc.h1+enc.h2|vaal:over"
    assert chain[1] == "skill0|sock2|corr1|enc:enc.h1+enc.h2"

    # quantile_model predicts identically regardless of enchant order.
    dataset: list[dict[str, Any]] = []
    for i in range(30):
        encs = ["enc.h2", "enc.h1"] if i % 2 == 0 else ["enc.h1", "enc.h2"]
        price = 500.0 + (i % 5) * 50.0
        dataset.append(
            {
                "listing_id": f"qm_{i}",
                "indexed_at": NOW_ISO,
                "price_exalt": price,
                "fx_status": "ok",
                "has_buyout_fee": True,
                "features": {
                    "listing_id": f"qm_{i}",
                    "indexed_at": NOW_ISO,
                    "age_hours": 1.0,
                    "identified": True,
                    "has_buyout_fee": True,
                    "corrupted": True,
                    "socket_count": 2,
                    "granted_skill_level": 0,
                    "enchant_hashes": encs,
                    "mod_values": {"explicit.stat_a": 10.0 + (i % 5)},
                },
            }
        )
    diag, bundle = train_quantile_model("multi_enc", dataset, models_dir=tmp_path, now=NOW)
    assert diag.mode == "dual"
    assert bundle is not None
    assert "enc.h1+enc.h2" in bundle["frequent_enchants"]

    c_ab = ExtractedItem(
        listing_id="c_ab",
        item_name="X",
        base_type="Y",
        rarity="unique",
        indexed_at=NOW_ISO,
        age_hours=0.1,
        corrupted=True,
        socket_count=2,
        enchant_hashes=["enc.h1", "enc.h2"],
        mod_values={"explicit.stat_a": 12.0},
    )
    c_ba = c_ab.model_copy(update={"listing_id": "c_ba", "enchant_hashes": ["enc.h2", "enc.h1"]})
    assert predict_model_details(bundle, c_ab) == pytest.approx(predict_model_details(bundle, c_ba))


def test_features_matrix_includes_structural_cliff_columns_and_monotonic_zero() -> None:
    cliff_keys = [
        "sanctified",
        "twice_corrupted",
        "mutated",
        "corrupted_implicit",
        "fractured",
        "desecrated",
    ]
    clean_rows: list[tuple[dict[str, Any], float, float, str, list[str], bool, str | None]] = []
    for i in range(12):
        smc = {k: (1 if i % 2 == 0 else 0) for k in cliff_keys}
        if i % 3 == 0:
            smc["corrupted_implicit"] = 2
        feats = {
            "corrupted": bool(i % 2 == 0),
            "socket_count": 1,
            "quality": 20,
            "ilvl": 82,
            "granted_skill_level": 0,
            "enchant_hashes": ["enc.h2", "enc.h1"] if i < 6 else ["enc.h1", "enc.h2"],
            "special_mod_counts": smc,
            "mod_values": {"explicit.stat_x": float(10 + i)},
            "mod_labels": {"explicit.stat_x": "+# to X"},
        }
        bkey = make_bucket_key(0, 1, feats["corrupted"], feats["enchant_hashes"])
        clean_rows.append((feats, 100.0 + i * 20.0, 2.0, bkey, [bkey, "__global__"], False, f"s_{i}"))

    prep = compute_feature_schema_and_weights(clean_rows, {})
    extra_keys: list[str] = prep["extra_feature_keys"]
    monotonic_cst: list[int] = prep["monotonic_cst"]

    for ck in cliff_keys:
        assert ck in extra_keys

    # Every cliff feature must have monotonic_cst == 0 so trees learn lift/penalty freely.
    n_stats = len(prep["stat_hashes"])
    n_enchants = len(prep["frequent_enchants"])
    extra_offset = n_stats + 5 + n_enchants + 1
    for ck in cliff_keys:
        col_idx = extra_offset + extra_keys.index(ck)
        assert monotonic_cst[col_idx] == 0

    # log1p(age_hours) remains strictly last with monotonic_cst == 1.
    assert len(monotonic_cst) == prep["n_features"]
    assert monotonic_cst[-1] == 1

    # Composite multi-enchant key is present and does not trigger enc:other.
    assert "enc.h1+enc.h2" in prep["frequent_enchants"]
    other_idx = n_stats + 5 + n_enchants
    assert np.all(prep["X"][:, other_idx] == 0.0)

    # _candidate_to_vector encodes special_mod_counts properly.
    cand = ExtractedItem(
        listing_id="cand_cliff",
        item_name="T",
        base_type="B",
        rarity="unique",
        indexed_at=NOW_ISO,
        age_hours=0.1,
        corrupted=True,
        socket_count=1,
        quality=20,
        ilvl=82,
        enchant_hashes=["enc.h1", "enc.h2"],
        special_mod_counts={
            "sanctified": 1,
            "twice_corrupted": 1,
            "mutated": 2,
            "corrupted_implicit": 1,
            "fractured": 1,
            "desecrated": 1,
        },
        mod_values={"explicit.stat_x": 15.0},
    )
    bundle_stub = {
        "n_stats": n_stats,
        "n_enchants": n_enchants,
        "n_features": prep["n_features"],
        "stat_hash_index": prep["stat_hash_index"],
        "enchant_index": prep["enchant_index"],
        "frequent_enchant_set": prep["frequent_enchant_set"],
        "extra_feature_keys": extra_keys,
        "polarity_overrides": {},
    }
    vec = _candidate_to_vector(bundle_stub, cand)[0]
    assert vec[extra_offset + extra_keys.index("sanctified")] == 1.0
    assert vec[extra_offset + extra_keys.index("twice_corrupted")] == 1.0
    assert vec[extra_offset + extra_keys.index("mutated")] == 2.0
    assert vec[extra_offset + extra_keys.index("corrupted_implicit")] == 1.0
    assert vec[extra_offset + extra_keys.index("fractured")] == 1.0
    assert vec[extra_offset + extra_keys.index("desecrated")] == 1.0
    assert vec[other_idx] == 0.0
    assert vec[-1] == 0.0


def test_net_price_floor_guard_prevents_log_target_collapse(tmp_path: Path) -> None:
    def mk_row(
        lid: str,
        gross: float,
        net: float | None = None,
        sock_val: float | None = None,
    ) -> dict[str, Any]:
        row: dict[str, Any] = {
            "listing_id": lid,
            "indexed_at": NOW_ISO,
            "price_exalt": gross,
            "fx_status": "ok",
            "has_buyout_fee": True,
            "features": {
                "listing_id": lid,
                "indexed_at": NOW_ISO,
                "age_hours": 1.0,
                "identified": True,
                "has_buyout_fee": True,
                "corrupted": False,
                "socket_count": 2,
                "granted_skill_level": 0,
                "enchant_hashes": [],
                "mod_values": {"explicit.stat_a": 10.0},
            },
        }
        if net is not None:
            row["net_price_exalt"] = net
        if sock_val is not None:
            row["socketed_value_exalt"] = sock_val
        return row

    rows = [
        mk_row("tiny_net", 100.0, net=0.5),
        mk_row("zero_net", 100.0, net=0.0),
        mk_row("neg_net", 100.0, net=-5.0),
        mk_row("normal_net", 100.0, net=80.0),
        mk_row("derived_collapse", 100.0, sock_val=200.0),
        mk_row("derived_normal", 100.0, sock_val=20.0),
        mk_row("anchor_1", 100.0, net=90.0),
        mk_row("anchor_2", 100.0, net=95.0),
    ]
    kept_net, _ = _filter_clean_rows_with_weights(rows, True, {}, NOW, use_net_rune_price=True)
    by_id_net = {r[0]["listing_id"]: r[1] for r in kept_net}
    assert by_id_net["tiny_net"] == pytest.approx(25.0)
    assert by_id_net["zero_net"] == pytest.approx(25.0)
    assert by_id_net["neg_net"] == pytest.approx(25.0)
    assert by_id_net["normal_net"] == pytest.approx(80.0)
    assert by_id_net["derived_collapse"] == pytest.approx(25.0)
    assert by_id_net["derived_normal"] == pytest.approx(84.0)

    # Disabled flag uses gross prices unmodified.
    kept_gross, _ = _filter_clean_rows_with_weights(rows, True, {}, NOW, use_net_rune_price=False)
    assert all(r[1] == pytest.approx(100.0) for r in kept_gross)

    # End-to-end training: floor guard keeps predicted floor well above 1 ex even when runes exceed gross.
    train_rows = [
        mk_row(f"tr_{i}", 100.0 + (i % 4) * 10.0, net=(0.5 if i % 2 == 0 else 80.0))
        for i in range(30)
    ]
    diag, bundle = train_quantile_model(
        "net_floor_test", train_rows, models_dir=tmp_path, now=NOW, use_net_rune_price=True
    )
    assert diag.mode == "dual"
    assert bundle is not None
    assert math.exp(bundle["global_q20"]) >= 25.0 - 1e-9
