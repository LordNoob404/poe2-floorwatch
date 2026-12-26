"""Tests and cross-search CV benchmark for P3 #23 (Rare-Item Sparsity & Slot-Level Composite Pooling)."""

from __future__ import annotations

import math
import random
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.features.corruption import compute_item_group, is_shared_item_group, pool_model_key
from app.features.extractor import PoE2FeatureExtractor
from app.features.rare_slots import classify_item_slot, is_rare_slot_group
from app.main import create_app
from app.ml.quantile_model import train_quantile_model
from app.schemas import ExtractedItem


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def test_classify_item_slot_and_group_helpers() -> None:
    assert classify_item_slot("Gold Ring") == "ring"
    assert classify_item_slot("Solar Amulet") == "amulet"
    assert classify_item_slot("Heavy Belt") == "belt"
    assert classify_item_slot("Woven Focus") == "focus"
    assert classify_item_slot("Plumed Cap") == "helmet"
    assert classify_item_slot("Expert Silk Slippers") == "boots"
    assert classify_item_slot("Expert Dualstring Bow") == "bow"
    assert classify_item_slot("Bombard Crossbow") == "crossbow"
    assert classify_item_slot("Twisted Wand") == "wand"
    assert classify_item_slot("Vaal Regalia") == "body_armour"
    assert classify_item_slot("Mystery Relic", local_stats={"pdps": 420.0}) == "weapon"
    assert classify_item_slot("Mystery Relic", local_stats={"es": 310.0}) == "armour"

    # Default keeps rares isolated by search_id (backward compatible).
    assert compute_item_group("Dread Band", "Gold Ring", "Rare", True, "s1") == ("search:s1", "Gold Ring")
    # Opt-in slot pooling groups rares cleanly under rare_slot:<slot>.
    ig, disp = compute_item_group("Dread Band", "Gold Ring", "Rare", True, "s1", pool_rare_by_slot=True)
    assert ig == "rare_slot:ring"
    assert disp == "Rare Ring"
    assert is_rare_slot_group(ig) is True
    assert is_shared_item_group(ig) is True
    assert pool_model_key("Conquerors", ig, "s1") == "conquerors|rare_slot:ring"


def test_extractor_populates_dense_rare_composites() -> None:
    entry = {
        "id": "rare_boots_1",
        "listing": {
            "indexed": _now_iso(),
            "price": {"amount": 45, "currency": "exalted"},
            "fee": 4200,
        },
        "item": {
            "name": "Gale Stride",
            "baseType": "Expert Silk Slippers",
            "rarity": "Rare",
            "frameType": 2,
            "ilvl": 82,
            "identified": True,
            "explicitMods": [
                "+75 to maximum Life",
                "30% increased Movement Speed",
                "+38% to Fire Resistance",
                "+34% to Cold Resistance",
            ],
            "extended": {
                "es": 140,
                "hashes": {
                    "explicit": [
                        ["explicit.stat_life", [0]],
                        ["explicit.stat_ms", [1]],
                        ["explicit.stat_fire", [2]],
                        ["explicit.stat_cold", [3]],
                    ]
                },
            },
        },
    }
    ext = PoE2FeatureExtractor().extract(entry)
    assert ext.rarity == "rare"
    assert ext.pseudo_stats["total_life"] == pytest.approx(75.0)
    assert ext.pseudo_stats["effective_life_es"] == pytest.approx(215.0)
    assert ext.pseudo_stats["move_speed"] == pytest.approx(30.0)
    assert ext.pseudo_stats["defense_total"] == pytest.approx(140.0)
    assert ext.pseudo_stats["total_ele_res"] == pytest.approx(72.0)


def _synth_rare_ring(rng: random.Random, idx: int, tier_bias: float = 0.0) -> dict[str, Any]:
    res = rng.uniform(20.0, 115.0) + tier_bias * 20.0
    life_es = rng.uniform(30.0, 160.0) + tier_bias * 15.0
    attrs = rng.uniform(10.0, 90.0)
    open_p = rng.choice([0, 1, 2])
    open_s = rng.choice([0, 1])
    ilvl = rng.choice([76, 80, 82, 84])
    corrupted = rng.random() < 0.15
    # Price driven smoothly by dense composite features + mild noise.
    log_px = (
        1.2
        + 0.018 * res
        + 0.012 * life_es
        + 0.008 * attrs
        + 0.25 * open_p
        + (0.15 if ilvl >= 82 else 0.0)
        - (0.35 if corrupted else 0.0)
        + rng.gauss(0.0, 0.16)
    )
    price = max(1.0, math.exp(log_px))
    # Inject realistic rare sparsity: 2 random 1-off affixes out of 40 possible stat hashes.
    sparse_hashes = rng.sample([f"explicit.rare_noise_{k}" for k in range(40)], 2)
    mod_values = {h: rng.uniform(5.0, 30.0) for h in sparse_hashes}
    mod_values["explicit.stat_life_core"] = life_es * 0.6
    mod_labels = {h: f"+# to Random Mod {h}" for h in sparse_hashes}
    mod_labels["explicit.stat_life_core"] = "+# to maximum Life"

    ext = ExtractedItem(
        listing_id=f"ring_{idx}",
        item_name=f"Dread Loop {idx}",
        base_type="Gold Ring",
        rarity="rare",
        indexed_at=_now_iso(),
        age_hours=rng.uniform(0.5, 24.0),
        price_amount=price,
        price_currency="exalted",
        has_buyout_fee=True,
        identified=True,
        corrupted=corrupted,
        socket_count=0,
        ilvl=ilvl,
        mod_values=mod_values,
        mod_labels=mod_labels,
        explicit_stat_hashes=list(mod_values.keys()),
        account_name=f"seller_{idx}",
        local_stats={"es": round(life_es * 0.4, 1)},
        affix_counts={"open_prefixes": open_p, "open_suffixes": open_s},
        pseudo_stats={
            "total_ele_res": round(res, 1),
            "total_all_res": round(res, 1),
            "total_attributes": round(attrs, 1),
            "effective_life_es": round(life_es, 1),
            "total_life": round(life_es * 0.6, 1),
        },
    )
    return {
        "listing_id": ext.listing_id,
        "indexed_at": ext.indexed_at,
        "price_amount": price,
        "price_currency": "exalted",
        "price_exalt": price,
        "fx_status": "ok",
        "has_buyout_fee": True,
        "features": ext.model_dump(),
    }


def test_rare_slot_pooling_beats_isolated_sparse_models_on_cv_pinball(tmp_path: Path) -> None:
    rng = random.Random(2026)
    search_a = [_synth_rare_ring(rng, i, tier_bias=-0.2) for i in range(25)]
    search_b = [_synth_rare_ring(rng, 100 + i, tier_bias=0.0) for i in range(25)]
    search_c = [_synth_rare_ring(rng, 200 + i, tier_bias=0.3) for i in range(25)]
    pooled = search_a + search_b + search_c

    iso_losses: list[float] = []
    for tag, rows in (("iso_a", search_a), ("iso_b", search_b), ("iso_c", search_c)):
        d, _ = train_quantile_model(tag, rows, models_dir=tmp_path)
        assert d.mode == "dual" and d.cv_pinball_loss is not None
        iso_losses.append(d.cv_pinball_loss)

    pooled_diag, pooled_bundle = train_quantile_model("conquerors|rare_slot:ring", pooled, models_dir=tmp_path)
    assert pooled_diag.mode == "dual" and pooled_bundle is not None
    assert pooled_diag.cv_pinball_loss is not None

    # Sparse rare-hash pruning should drop 1-off noise columns while retaining dense composites!
    assert len(pooled_bundle["stat_hashes"]) < 41
    extras = pooled_bundle["extra_feature_keys"]
    for req_key in ("effective_life_es", "total_ele_res", "open_prefixes"):
        assert req_key in extras

    mean_iso_pinball = sum(iso_losses) / len(iso_losses)
    assert pooled_diag.cv_pinball_loss < mean_iso_pinball


def test_api_pool_rare_by_slot_toggle_merges_and_splits_rare_watchlists(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "rare.db",
        models_dir=tmp_path / "models",
        enable_startup_fx_refresh=False,
    )
    with TestClient(app) as client:
        for sid, offset in (("Rare_A", 0), ("Rare_B", 10)):
            items = [
                {
                    "id": f"r_{sid}_{i}",
                    "listing": {
                        "indexed": _now_iso(),
                        "price": {"amount": 25 + offset + i, "currency": "exalted"},
                        "fee": 2000,
                    },
                    "item": {
                        "name": f"Storm Band {i}",
                        "baseType": "Gold Ring",
                        "rarity": "Rare",
                        "frameType": 2,
                        "ilvl": 82,
                        "identified": True,
                    },
                }
                for i in range(3)
            ]
            r = client.post(
                "/api/watchlists/bootstrap",
                json={
                    "search_id": sid,
                    "label": f"Ring Search {sid}",
                    "league": "Standard",
                    "search_url": f"https://pathofexile2.com/trade/search/poe2/Standard/{sid}",
                    "items": items,
                },
            )
            assert r.status_code == 200

        # Initially isolated by search_id.
        wls0 = {w["search_id"]: w for w in client.get("/api/watchlists").json()}
        assert wls0["Rare_A"]["item_group"] == "search:Rare_A"
        assert wls0["Rare_B"]["item_group"] == "search:Rare_B"

        # Opt both into slot-level pooling -> merge under rare_slot:ring with combined pool count = 6.
        pa = client.patch("/api/watchlists/Rare_A/config", json={"pool_rare_by_slot": True})
        pb = client.patch("/api/watchlists/Rare_B/config", json={"pool_rare_by_slot": True})
        assert pa.status_code == 200 and pb.status_code == 200
        assert pa.json()["item_group"] == "rare_slot:ring"
        assert pb.json()["item_group"] == "rare_slot:ring"
        assert pb.json()["pool_listing_count"] == 6

        # Toggling off returns Rare_B to isolated search:Rare_B cleanly.
        off_b = client.patch("/api/watchlists/Rare_B/config", json={"pool_rare_by_slot": False})
        assert off_b.status_code == 200
        assert off_b.json()["item_group"] == "search:Rare_B"
        assert off_b.json()["pool_listing_count"] == 3
