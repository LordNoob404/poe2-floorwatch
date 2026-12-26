"""Unit tests for PoE2 feature extraction, roll percentiles, Pareto floor, quantile model, and scorer."""

from __future__ import annotations

import json
import math
import random
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from scipy.stats import chi2

ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.features.corruption import build_broad_seller_url, build_direct_trade_url
from app.features.extractor import PoE2FeatureExtractor
from app.features.percentiles import compute_roll_percentiles, compute_weighted_roll_percentile
from app.features.sockets import extract_socket_info
from app.ml.pareto import _parse_age_hours, find_pareto_floor, make_bucket_key
from app.ml.quantile_model import (
    MIN_DUAL_SAMPLES,
    _extract_age_hours,
    predict_model_details,
    predict_model_floor,
    predict_model_floors,
    train_quantile_model,
)
from app.ml.scorer import FloorScorer
from app.schemas import ExtractedItem, ExtractorProtocol, ScorerProtocol, WatchlistConfig

FIXTURES_DIR = ROOT / "tests" / "fixtures"
DIVINE_TO_EXALT = 351.0
NOW = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)


def _load_fixture(name: str) -> list[dict[str, Any]]:
    data = json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))
    return data["result"]


def _make_listing_row(
    extracted: ExtractedItem,
    price_exalt: float | None,
    fx_status: str = "ok",
    has_buyout_fee: bool | None = None,
) -> dict[str, Any]:
    return {
        "listing_id": extracted.listing_id,
        "indexed_at": extracted.indexed_at,
        "price_amount": extracted.price_amount,
        "price_currency": extracted.price_currency,
        "price_exalt": price_exalt,
        "fx_status": fx_status,
        "has_buyout_fee": extracted.has_buyout_fee if has_buyout_fee is None else has_buyout_fee,
        "features_json": extracted.model_dump_json(),
    }


def test_protocols_conform() -> None:
    extractor = PoE2FeatureExtractor()
    scorer = FloorScorer()
    assert isinstance(extractor, ExtractorProtocol)
    assert isinstance(scorer, ScorerProtocol)


def test_extractor_liminal_coil_fixture() -> None:
    entries = _load_fixture("liminal_coil_fetch.json")
    extractor = PoE2FeatureExtractor()
    items = {e["id"]: extractor.extract(e, now=NOW) for e in entries}

    # lc_001: level 20, instant buyout with fee, quality 20, string magnitudes
    lc1 = items["lc_001_lvl20_plain_high"]
    assert lc1.item_name == "Liminal Coil"
    assert lc1.base_type == "Twisted Wand"
    assert lc1.rarity == "unique"
    assert lc1.granted_skill_level == 20
    assert lc1.corrupted is False
    assert lc1.socket_count == 0
    assert lc1.quality == 20
    assert lc1.ilvl == 82
    assert lc1.price_amount == 22.0
    assert lc1.price_currency == "divine"
    assert lc1.has_buyout_fee is True
    assert lc1.age_hours == pytest.approx(4.0)
    assert lc1.mod_values["explicit.stat_chaos_per_curse"] == 31.0
    assert lc1.mod_bounds["explicit.stat_chaos_per_curse"] == (23.0, 31.0)
    assert lc1.mod_values["explicit.stat_cast_speed"] == 24.0
    assert lc1.mod_bounds["explicit.stat_cast_speed"] == (15.0, 25.0)
    assert "#" in lc1.mod_labels["explicit.stat_cast_speed"]
    assert lc1.explicit_stat_hashes == [
        "explicit.stat_chaos_per_curse",
        "explicit.stat_phys_per_curse",
        "explicit.stat_cast_speed",
        "explicit.stat_more_spell_dmg",
    ]

    # lc_003: numeric magnitudes, enchant, socket, corrupted, mutated count
    lc3 = items["lc_003_lvl20_enc_spell"]
    assert lc3.corrupted is True
    assert lc3.socket_count == 1
    assert lc3.enchant_hashes == ["enchant.stat_124131830"]
    assert lc3.special_mod_counts["mutated"] == 1
    assert lc3.mod_values["enchant.stat_124131830"] == 1.0
    assert lc3.mod_bounds["enchant.stat_124131830"] == (1.0, 1.0)
    assert lc3.mod_bounds["explicit.stat_chaos_per_curse"] == (23.0, 31.0)

    # lc_008: level 18
    lc8 = items["lc_008_lvl18_low"]
    assert lc8.granted_skill_level == 18
    assert lc8.quality == 0

    # lc_009: non-buyout listing (method=psapi, no fee)
    lc9 = items["lc_009_lvl20_no_fee"]
    assert lc9.granted_skill_level == 20
    assert lc9.has_buyout_fee is False
    assert lc9.price_amount == 10.0
    assert lc9.price_currency == "divine"


def test_extractor_alphas_howl_fixture() -> None:
    entries = _load_fixture("alphas_howl_fetch.json")
    extractor = PoE2FeatureExtractor()
    items = {e["id"]: extractor.extract(e, now=NOW) for e in entries}

    ah1 = items["ah_001_1sock_plain"]
    assert ah1.socket_count == 1
    assert ah1.corrupted is False
    assert ah1.enchant_hashes == []
    assert ah1.granted_skill_level == 0
    assert ah1.mod_values["explicit.stat_spirit"] == 85.0
    assert ah1.mod_bounds["explicit.stat_spirit"] == (80.0, 100.0)

    ah4 = items["ah_004_2sock_spirit_enc"]
    assert ah4.socket_count == 2
    assert ah4.corrupted is True
    assert ah4.enchant_hashes == ["enchant.stat_3981240776"]
    assert ah4.mod_values["enchant.stat_3981240776"] == 28.0
    assert ah4.mod_bounds["enchant.stat_3981240776"] == (20.0, 30.0)


def test_extractor_resilience_edge_cases() -> None:
    extractor = PoE2FeatureExtractor()
    entry = {
        "id": "edge_01",
        "listing": {
            "fee": 500,
        },
        "item": {
            "name": "Runic Edge",
            "baseType": "Longsword",
            "rarity": "runic-unique",
            "frameType": 3,
            "ilvl": 83,
            "properties": [
                {"name": "Granted Skill", "values": [["Level 19 Slash", 0]]},
                {"name": "Quality", "values": [["+15%", 1]]},
            ],
            "explicitMods": [
                "Adds 10 to 20 Fire Damage to Attacks",
                "12% reduced Attribute Requirements",
            ],
            "mods": {
                "explicit": [
                    {"magnitudes": [{"hash": "explicit.stat_fire_dmg", "min": "8", "max": "12"}, {"hash": "explicit.stat_fire_dmg", "min": "16", "max": "24"}]},
                    {"magnitudes": [{"hash": "explicit.stat_attr_req", "min": 10, "max": 20}]},
                ]
            },
            "extended": {
                "hashes": {
                    # Test scalar index format [hash, idx]
                    "explicit": [
                        ["explicit.stat_fire_dmg", 0],
                        ["explicit.stat_attr_req", 1],
                    ]
                }
            },
        },
    }
    ext = extractor.extract(entry, now=NOW)
    assert ext.rarity == "runic-unique"
    assert ext.price_amount is None
    assert ext.price_currency is None
    assert ext.has_buyout_fee is True
    assert ext.granted_skill_level == 19
    assert ext.quality == 15
    assert ext.mod_values["explicit.stat_fire_dmg"] == pytest.approx(15.0)
    assert ext.mod_bounds["explicit.stat_fire_dmg"] == pytest.approx((12.0, 18.0))
    assert ext.mod_labels["explicit.stat_fire_dmg"] == "Adds # to # Fire Damage to Attacks"
    assert ext.mod_values["explicit.stat_attr_req"] == pytest.approx(12.0)

    # Frame type fallback when rarity absent + numeric level key in grantedSkills
    entry2 = {
        "id": "edge_02",
        "listing": {"method": "psapi", "fee": {}},
        "item": {
            "typeLine": "Gold Ring",
            "frameType": 2,
            "grantedSkills": [{"name": "Aura", "level": 17}],
        },
    }
    ext2 = extractor.extract(entry2, now=NOW)
    assert ext2.rarity == "rare"
    assert ext2.has_buyout_fee is False
    assert ext2.granted_skill_level == 17


def _iso_hours_ago(hours: float, ref: datetime | None = None) -> str:
    base = ref if ref is not None else datetime.now(timezone.utc)
    return (base - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def test_roll_percentiles_exact_polarity_and_empirical() -> None:
    entries = _load_fixture("liminal_coil_fetch.json")
    extractor = PoE2FeatureExtractor()
    items = {e["id"]: extractor.extract(e, now=NOW) for e in entries}

    # lc_006 has perfect max rolls: 31 in [23,31], 31 in [23,31], 25 in [15,25], 30 in [20,30]
    lc6 = items["lc_006_lvl19_high"]
    pct, summaries = compute_roll_percentiles(lc6, [])
    expected_pct = 100.0 / (9.0 * 9.0 * 11.0 * 11.0)  # Exact discrete DP: 0.010203%
    assert pct == pytest.approx(expected_pct, rel=1e-4)
    assert pct <= 1.0
    assert len(summaries) == 4
    assert all(s.range is not None and s.top_pct is not None for s in summaries)

    # lc_008 has perfect min rolls: default higher -> 100%
    lc8 = items["lc_008_lvl18_low"]
    pct_min, _ = compute_roll_percentiles(lc8, [])
    assert pct_min == pytest.approx(100.0)

    # Lower-is-better polarity flip makes min rolls top-1%
    flip = {h: "lower" for h in lc8.explicit_stat_hashes}
    pct_flipped, _ = compute_roll_percentiles(lc8, [], polarity_overrides=flip)
    assert pct_flipped == pytest.approx(expected_pct, rel=1e-4)

    # Empirical fallback for rares without bounds
    cand = ExtractedItem(
        listing_id="rare_cand",
        item_name="Dread Band",
        base_type="Gold Ring",
        rarity="rare",
        indexed_at="2026-12-25T20:00:00Z",
        age_hours=4.0,
        mod_values={"explicit.stat_life": 90.0, "explicit.stat_res": 40.0},
        mod_bounds={},
        mod_labels={"explicit.stat_life": "+# to maximum Life", "explicit.stat_res": "+#% to Fire Resistance"},
        explicit_stat_hashes=["explicit.stat_life", "explicit.stat_res"],
    )
    pool = []
    for i, (life, res) in enumerate([(50, 20), (60, 25), (70, 30), (80, 35), (90, 45)]):
        p = ExtractedItem(
            listing_id=f"r_{i}",
            item_name="Ring",
            base_type="Gold Ring",
            rarity="rare",
            indexed_at="2026-12-25T20:00:00Z",
            age_hours=4.0,
            mod_values={"explicit.stat_life": float(life), "explicit.stat_res": float(res)},
            explicit_stat_hashes=["explicit.stat_life", "explicit.stat_res"],
        )
        pool.append(_make_listing_row(p, 100.0))

    emp_pct, emp_summaries = compute_roll_percentiles(cand, pool)
    # life >= 90 -> 1/5 = 0.2; res >= 40 -> 1/5 = 0.2; geom mean = 0.2 -> 20%
    assert emp_pct == pytest.approx(20.0, rel=1e-4)
    assert emp_summaries[0].range is None
    assert emp_summaries[0].top_pct == pytest.approx(20.0)


def test_pareto_floor_fallbacks_recency_and_high_roll() -> None:
    def mk(lid: str, corr: bool, enc: list[str], roll: float, price: float, age: float = 10.0, fee: bool = True) -> dict[str, Any]:
        item = ExtractedItem(
            listing_id=lid,
            item_name="Test",
            base_type="Base",
            rarity="unique",
            indexed_at=_iso_hours_ago(age, NOW),
            age_hours=age,
            has_buyout_fee=fee,
            corrupted=corr,
            socket_count=2,
            granted_skill_level=20,
            enchant_hashes=enc,
            mod_values={"explicit.stat_a": roll},
            mod_bounds={"explicit.stat_a": (0.0, 100.0)},
            explicit_stat_hashes=["explicit.stat_a"],
        )
        return _make_listing_row(item, price_exalt=price)

    cand = ExtractedItem(
        listing_id="cand",
        item_name="Test",
        base_type="Base",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.1, NOW),
        age_hours=0.1,
        has_buyout_fee=True,
        corrupted=True,
        socket_count=2,
        granted_skill_level=20,
        enchant_hashes=["enc.rare"],
        mod_values={"explicit.stat_a": 50.0},
        mod_bounds={"explicit.stat_a": (0.0, 100.0)},
        explicit_stat_hashes=["explicit.stat_a"],
    )

    # Exact has only 1, Fallback 1 (relax corr) has 3 -> triggers bucket_fallback=True
    pool_fb1 = [
        mk("e1", True, ["enc.rare"], 60.0, 900.0, age=100.0),  # old
        mk("e2", False, ["enc.rare"], 55.0, 1000.0, age=5.0),  # recent
        mk("e3", False, ["enc.rare"], 65.0, 1200.0, age=5.0),  # recent
    ]
    res1 = find_pareto_floor(cand, pool_fb1, now=NOW)
    assert res1["bucket_fallback"] is True
    assert "corr*" in res1["bucket_key"]
    assert res1["pareto_floor_exalt"] == 1000.0  # prefers <=72h over cheaper 100h listing
    assert res1["new_market_high_roll"] is False

    # Fallback 2 (relax primary enchant) when fb1 < 3
    pool_fb2 = [
        mk("e1", True, ["enc.rare"], 60.0, 900.0),
        mk("e2", False, ["enc.other1"], 70.0, 1100.0),
        mk("e3", False, ["enc.other2"], 80.0, 1300.0),
    ]
    res2 = find_pareto_floor(cand, pool_fb2, now=NOW)
    assert res2["bucket_fallback"] is True
    assert "enc:*" in res2["bucket_key"]
    assert res2["pareto_floor_exalt"] == 900.0

    # New market high roll: bucket has comparables but none dominate candidate
    cand_perfect = cand.model_copy(update={"mod_values": {"explicit.stat_a": 99.0}})
    res_high = find_pareto_floor(cand_perfect, pool_fb1, now=NOW)
    assert res_high["pareto_floor_exalt"] is None
    assert res_high["new_market_high_roll"] is True

    # Instant buyout filter excludes cheaper no-fee listing
    pool_fee = [
        mk("f1", True, ["enc.rare"], 60.0, 200.0, fee=False),
        mk("f2", True, ["enc.rare"], 60.0, 1000.0, fee=True),
        mk("f3", True, ["enc.rare"], 65.0, 1100.0, fee=True),
        mk("f4", True, ["enc.rare"], 70.0, 1200.0, fee=True),
    ]
    res_fee_on = find_pareto_floor(cand, pool_fee, instant_buyout_only=True, now=NOW)
    assert res_fee_on["pareto_floor_exalt"] == 1000.0
    res_fee_off = find_pareto_floor(cand, pool_fee, instant_buyout_only=False, now=NOW)
    assert res_fee_off["pareto_floor_exalt"] == 200.0

    # Lower-is-better polarity override: lower roll dominates higher roll
    pool_pol = [
        mk("p1", True, ["enc.rare"], 30.0, 800.0),
        mk("p2", True, ["enc.rare"], 40.0, 900.0),
        mk("p3", True, ["enc.rare"], 80.0, 400.0),
    ]
    res_pol = find_pareto_floor(cand, pool_pol, polarity_overrides={"explicit.stat_a": "lower"}, now=NOW)
    assert res_pol["pareto_floor_exalt"] == 800.0


def _build_liminal_coil_dataset(n: int = 200, seed: int = 7) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    rows: list[dict[str, Any]] = []
    for i in range(n):
        lvl = 20 if i < n // 2 else (19 if i < (3 * n) // 4 else 18)
        chaos = rng.randint(23, 31)
        phys = rng.randint(23, 31)
        cast = rng.randint(15, 25)
        more_spell = rng.randint(20, 30)
        roll_frac = (
            (chaos - 23) / 8.0 + (phys - 23) / 8.0 + (cast - 15) / 10.0 + (more_spell - 20) / 10.0
        ) / 4.0
        if lvl == 20:
            div_price = 12.0 + 13.0 * roll_frac + rng.uniform(-0.8, 0.8)
            div_price = max(12.0, min(25.0, div_price))
        else:
            div_price = 1.0 + 3.0 * roll_frac + rng.uniform(-0.2, 0.2)
            div_price = max(1.0, min(4.0, div_price))

        age_h = rng.uniform(0.5, 60.0)
        item = ExtractedItem(
            listing_id=f"lc_syn_{i}",
            item_name="Liminal Coil",
            base_type="Twisted Wand",
            rarity="unique",
            indexed_at=_iso_hours_ago(age_h, NOW),
            age_hours=age_h,
            price_amount=round(div_price, 2),
            price_currency="divine",
            has_buyout_fee=True,
            corrupted=False,
            socket_count=0,
            quality=20,
            ilvl=82 if lvl == 20 else 79,
            granted_skill_level=lvl,
            enchant_hashes=[],
            mod_values={
                "explicit.stat_chaos_per_curse": float(chaos),
                "explicit.stat_phys_per_curse": float(phys),
                "explicit.stat_cast_speed": float(cast),
                "explicit.stat_more_spell_dmg": float(more_spell),
            },
            mod_bounds={
                "explicit.stat_chaos_per_curse": (23.0, 31.0),
                "explicit.stat_phys_per_curse": (23.0, 31.0),
                "explicit.stat_cast_speed": (15.0, 25.0),
                "explicit.stat_more_spell_dmg": (20.0, 30.0),
            },
            mod_labels={
                "explicit.stat_chaos_per_curse": "Extra Chaos #%",
                "explicit.stat_phys_per_curse": "Extra Phys #%",
                "explicit.stat_cast_speed": "Cast Speed #%",
                "explicit.stat_more_spell_dmg": "More Spell #%",
            },
            explicit_stat_hashes=[
                "explicit.stat_chaos_per_curse",
                "explicit.stat_phys_per_curse",
                "explicit.stat_cast_speed",
                "explicit.stat_more_spell_dmg",
            ],
        )
        rows.append(_make_listing_row(item, price_exalt=div_price * DIVINE_TO_EXALT))
    return rows


def test_liminal_coil_cliff_separation_and_latency(tmp_path: Path) -> None:
    dataset = _build_liminal_coil_dataset(200)
    scorer = FloorScorer(models_dir=tmp_path)
    cfg = WatchlistConfig()

    diag = scorer.train("liminal_coil", dataset, cfg, instant_buyout_only=True)
    assert diag.mode == "dual"
    assert diag.artifact_path is not None and Path(diag.artifact_path).is_file()
    assert diag.cv_pinball_loss is not None and math.isfinite(diag.cv_pinball_loss)
    assert diag.cv_mdape is not None and diag.cv_mdape < 0.35

    # Level 19 top-1% roll @ 3 div must NOT trigger Tier 2/3
    cand_lvl19 = ExtractedItem(
        listing_id="cand_lvl19",
        item_name="Liminal Coil",
        base_type="Twisted Wand",
        rarity="unique",
        indexed_at="2026-12-25T23:55:00Z",
        age_hours=0.1,
        price_amount=3.0,
        price_currency="divine",
        has_buyout_fee=True,
        corrupted=False,
        socket_count=0,
        quality=20,
        ilvl=79,
        granted_skill_level=19,
        mod_values={
            "explicit.stat_chaos_per_curse": 31.0,
            "explicit.stat_phys_per_curse": 31.0,
            "explicit.stat_cast_speed": 25.0,
            "explicit.stat_more_spell_dmg": 30.0,
        },
        mod_bounds={
            "explicit.stat_chaos_per_curse": (23.0, 31.0),
            "explicit.stat_phys_per_curse": (23.0, 31.0),
            "explicit.stat_cast_speed": (15.0, 25.0),
            "explicit.stat_more_spell_dmg": (20.0, 30.0),
        },
        explicit_stat_hashes=[
            "explicit.stat_chaos_per_curse",
            "explicit.stat_phys_per_curse",
            "explicit.stat_cast_speed",
            "explicit.stat_more_spell_dmg",
        ],
    )
    hit19 = scorer.score("liminal_coil", cand_lvl19, 3.0 * DIVINE_TO_EXALT, "3 divine", "ok", cfg, dataset)
    assert hit19.bucket_key == "skill19|sock0|corr0|enc:none"
    assert hit19.roll_top_pct is not None and hit19.roll_top_pct < 5.0
    assert hit19.tier < 2

    # Level 20 top-roll @ 7 div MUST trigger Tier 3
    cand_lvl20 = cand_lvl19.model_copy(
        update={
            "listing_id": "cand_lvl20",
            "price_amount": 7.0,
            "ilvl": 82,
            "granted_skill_level": 20,
        }
    )
    hit20 = scorer.score("liminal_coil", cand_lvl20, 7.0 * DIVINE_TO_EXALT, "7 divine", "ok", cfg, dataset)
    assert hit20.bucket_key == "skill20|sock0|corr0|enc:none"
    assert hit20.roll_top_pct is not None and hit20.roll_top_pct < 5.0
    assert hit20.effective_floor_exalt is not None and hit20.effective_floor_exalt > 12.0 * DIVINE_TO_EXALT
    assert hit20.tier == 3

    # Warm scoring latency well under 50 ms
    t0 = time.perf_counter()
    for _ in range(10):
        scorer.score("liminal_coil", cand_lvl20, 7.0 * DIVINE_TO_EXALT, "7 divine", "ok", cfg, dataset)
    avg_ms = ((time.perf_counter() - t0) / 10.0) * 1000.0
    assert avg_ms < 50.0, f"Average warm score() took {avg_ms:.2f} ms (limit 50 ms)"

    # Lazy-load from disk in a brand new FloorScorer instance
    reloaded = FloorScorer(models_dir=tmp_path)
    hit_reloaded = reloaded.score("liminal_coil", cand_lvl20, 7.0 * DIVINE_TO_EXALT, "7 divine", "ok", cfg, dataset)
    assert hit_reloaded.mode == "dual"
    assert hit_reloaded.tier == 3


def test_alphas_howl_socket_enchant_bucketing(tmp_path: Path) -> None:
    rng = random.Random(13)
    dataset: list[dict[str, Any]] = []
    for i in range(200):
        if i < 90:
            sock, corr, enc, base_div = 1, False, [], 1.0
        elif i < 155:
            sock, corr, enc, base_div = 2, False, [], 5.0
        else:
            sock, corr, enc, base_div = 2, True, ["enchant.stat_3981240776"], 18.0

        spirit = rng.randint(80, 100)
        eva = rng.randint(100, 140)
        cold = rng.randint(25, 40)
        div_price = max(0.5, base_div + rng.uniform(-0.12 * base_div, 0.20 * base_div))

        mvals = {
            "explicit.stat_spirit": float(spirit),
            "explicit.stat_evasion_pct": float(eva),
            "explicit.stat_cold_res": float(cold),
        }
        mbounds = {
            "explicit.stat_spirit": (80.0, 100.0),
            "explicit.stat_evasion_pct": (100.0, 140.0),
            "explicit.stat_cold_res": (25.0, 40.0),
        }
        if enc:
            mvals["enchant.stat_3981240776"] = float(rng.randint(20, 30))
            mbounds["enchant.stat_3981240776"] = (20.0, 30.0)

        age_h = rng.uniform(0.5, 48.0)
        item = ExtractedItem(
            listing_id=f"ah_syn_{i}",
            item_name="Alpha's Howl",
            base_type="Plumed Cap",
            rarity="unique",
            indexed_at=_iso_hours_ago(age_h, NOW),
            age_hours=age_h,
            price_amount=round(div_price, 2),
            price_currency="divine",
            has_buyout_fee=True,
            corrupted=corr,
            socket_count=sock,
            quality=20,
            ilvl=82 if enc else 80,
            granted_skill_level=0,
            enchant_hashes=enc,
            mod_values=mvals,
            mod_bounds=mbounds,
            explicit_stat_hashes=[
                "explicit.stat_spirit",
                "explicit.stat_evasion_pct",
                "explicit.stat_cold_res",
            ],
        )
        dataset.append(_make_listing_row(item, price_exalt=div_price * DIVINE_TO_EXALT))

    scorer = FloorScorer(models_dir=tmp_path)
    cfg = WatchlistConfig()
    diag = scorer.train("alphas_howl", dataset, cfg, instant_buyout_only=True)
    assert diag.mode == "dual"

    # 2-sock +Spirit corrupted @ 10 div MUST bucket into Spirit-enchanted 2-sock tier and trigger Tier 2 or 3
    cand = ExtractedItem(
        listing_id="ah_deal",
        item_name="Alpha's Howl",
        base_type="Plumed Cap",
        rarity="unique",
        indexed_at="2026-12-25T23:59:00Z",
        age_hours=0.1,
        price_amount=10.0,
        price_currency="divine",
        has_buyout_fee=True,
        corrupted=True,
        socket_count=2,
        quality=20,
        ilvl=82,
        granted_skill_level=0,
        enchant_hashes=["enchant.stat_3981240776"],
        mod_values={
            "explicit.stat_spirit": 94.0,
            "explicit.stat_evasion_pct": 125.0,
            "explicit.stat_cold_res": 35.0,
            "enchant.stat_3981240776": 27.0,
        },
        mod_bounds={
            "explicit.stat_spirit": (80.0, 100.0),
            "explicit.stat_evasion_pct": (100.0, 140.0),
            "explicit.stat_cold_res": (25.0, 40.0),
            "enchant.stat_3981240776": (20.0, 30.0),
        },
        explicit_stat_hashes=[
            "explicit.stat_spirit",
            "explicit.stat_evasion_pct",
            "explicit.stat_cold_res",
        ],
    )
    hit = scorer.score("alphas_howl", cand, 10.0 * DIVINE_TO_EXALT, "10 divine", "ok", cfg, dataset)
    assert hit.bucket_key == make_bucket_key(0, 2, True, ["enchant.stat_3981240776"])
    assert hit.bucket_fallback is False
    assert hit.effective_floor_exalt is not None and hit.effective_floor_exalt >= 15.0 * DIVINE_TO_EXALT
    assert hit.tier in (2, 3)


def test_low_sample_graceful_degradation_and_quarantined(tmp_path: Path) -> None:
    dataset = _build_liminal_coil_dataset(10)
    assert len(dataset) < MIN_DUAL_SAMPLES

    scorer = FloorScorer(models_dir=tmp_path)
    cfg = WatchlistConfig()
    diag = scorer.train("small_watch", dataset, cfg, instant_buyout_only=True)
    assert diag.mode == "pareto_only"
    assert diag.artifact_path is None
    assert diag.sample_count == 10  # log-MAD fence preserves normal spread without dropping p95 tail

    entries = _load_fixture("liminal_coil_fetch.json")
    extractor = PoE2FeatureExtractor()
    cand = extractor.extract(entries[0], now=NOW)

    hit = scorer.score("small_watch", cand, 5.0 * DIVINE_TO_EXALT, "5 divine", "ok", cfg, dataset)
    assert hit.mode == "pareto_only"
    assert hit.model_floor_exalt is None

    # Quarantined fx_status returns tier=0 without crashing
    hit_q = scorer.score("small_watch", cand, None, "1 mirror", "quarantined", cfg, dataset)
    assert hit_q.tier == 0
    assert hit_q.fx_status == "quarantined"
    assert hit_q.listed_exalt is None
    assert hit_q.effective_floor_exalt is None


def test_quantile_age_filter_and_fresh_prediction(tmp_path: Path) -> None:
    dataset = _build_liminal_coil_dataset(40, seed=99)
    # Append stale listings (> 336h) with absurdly low prices that would corrupt the model if kept
    stale_items = _build_liminal_coil_dataset(15, seed=101)
    stale_ts = _iso_hours_ago(400.0, NOW)
    for row in stale_items:
        feats = json.loads(row["features_json"])
        feats["age_hours"] = 400.0
        feats["indexed_at"] = stale_ts
        row["indexed_at"] = stale_ts
        row["features_json"] = json.dumps(feats)
        row["price_exalt"] = 5.0
        dataset.append(row)

    diag, bundle = train_quantile_model("hygiene_test", dataset, models_dir=tmp_path, now=NOW)
    assert diag.mode == "dual"
    assert bundle is not None
    assert diag.sample_count <= 40  # all 15 stale rows excluded

    cand_fresh = ExtractedItem(
        listing_id="cf",
        item_name="Liminal Coil",
        base_type="Twisted Wand",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.0, NOW),
        age_hours=0.0,
        granted_skill_level=20,
        quality=20,
        ilvl=82,
        mod_values={"explicit.stat_chaos_per_curse": 28.0},
    )
    cand_old = cand_fresh.model_copy(update={"age_hours": 250.0})
    # predict_model_floor forces age_hours = 0.0
    assert predict_model_floor(bundle, cand_fresh) == pytest.approx(predict_model_floor(bundle, cand_old))
    assert predict_model_floor(bundle, cand_fresh) > 500.0


# ---------------------------------------------------------------------------
# V1.1 Enhancement Tests
# ---------------------------------------------------------------------------


def test_v11_extractor_multi_number_line_and_hybrid_sum() -> None:
    extractor = PoE2FeatureExtractor()
    entry = {
        "id": "v11_multi_num",
        "listing": {"fee": {"amount": 100, "currency": "gold"}, "method": "instant"},
        "item": {
            "name": "Tempest Relic",
            "baseType": "Bronze Ring",
            "rarity": "rare",
            "explicitMods": [
                "Every 4 seconds, gain +20% Attack Speed",
                "+32 to maximum Life",
                "+18 to maximum Life",
            ],
            "extended": {
                "mods": {
                    "explicit": [
                        {"magnitudes": [{"hash": "explicit.stat_atk_speed", "min": "15", "max": "25"}]},
                        {"magnitudes": [{"hash": "explicit.stat_life", "min": "25", "max": "35"}]},
                        {"magnitudes": [{"hash": "explicit.stat_life", "min": "15", "max": "20"}]},
                    ]
                },
                "hashes": {
                    "explicit": [
                        ["explicit.stat_atk_speed", [0]],
                        ["explicit.stat_life", [1, 2]],
                    ]
                },
            },
        },
    }
    ext = extractor.extract(entry, now=NOW)
    assert ext.mod_values["explicit.stat_atk_speed"] == pytest.approx(20.0)
    assert ext.mod_bounds["explicit.stat_atk_speed"] == (15.0, 25.0)
    # Hybrid/split across two SEPARATE mod objects sums both bounds and values.
    assert ext.mod_bounds["explicit.stat_life"] == (40.0, 55.0)
    assert ext.mod_values["explicit.stat_life"] == pytest.approx(50.0)
    assert ext.mod_labels["explicit.stat_life"] == "+# to maximum Life"


def test_v11_fisher_four_mod_calibration() -> None:
    # Each mod: value=71 in [1, 100] -> p_i = (100 - 71 + 1) / 100 = 0.30
    cand = ExtractedItem(
        listing_id="fisher_4",
        item_name="Calibration Test",
        base_type="Ring",
        rarity="unique",
        indexed_at=_iso_hours_ago(1.0, NOW),
        age_hours=1.0,
        mod_values={f"explicit.stat_{i}": 71.0 for i in range(4)},
        mod_bounds={f"explicit.stat_{i}": (1.0, 100.0) for i in range(4)},
        explicit_stat_hashes=[f"explicit.stat_{i}" for i in range(4)],
    )
    pct, _ = compute_roll_percentiles(cand, [])
    assert pct is not None
    # Exact discrete DP combined tail probability for 4 mods at p_i=0.30 is ~27.46% (higher-res dynamic score_scale; Fisher chi2_8 ~29.18%, NOT 0.30^4 = 0.81%!).
    assert pct == pytest.approx(27.46, abs=0.1)
    assert pct > 20.0

    # Single-mod identity: Fisher chi2_2(-2*log(p)) == p.
    cand_1 = ExtractedItem(
        listing_id="fisher_1",
        item_name="Single Mod",
        base_type="Ring",
        rarity="unique",
        indexed_at=_iso_hours_ago(1.0, NOW),
        age_hours=1.0,
        mod_values={"explicit.stat_0": 71.0},
        mod_bounds={"explicit.stat_0": (1.0, 100.0)},
        explicit_stat_hashes=["explicit.stat_0"],
    )
    pct_1, _ = compute_roll_percentiles(cand_1, [])
    assert pct_1 == pytest.approx(30.0, abs=1e-4)


def test_v11_live_age_overrides_frozen_age_hours() -> None:
    stale_ts = _iso_hours_ago(120.0, NOW)
    listing = {"indexed_at": stale_ts}
    feats = {"age_hours": 0.5, "indexed_at": stale_ts}  # frozen stale value claiming 0.5h

    assert _parse_age_hours(listing, feats, now=NOW) == pytest.approx(120.0, abs=0.1)
    assert _extract_age_hours(listing, feats, now=NOW) == pytest.approx(120.0, abs=0.1)

    # Fallback to feats["age_hours"] only when indexed_at is missing or unparseable.
    assert _parse_age_hours({}, {"age_hours": 12.5}, now=NOW) == pytest.approx(12.5)
    assert _extract_age_hours({"indexed_at": "not-a-date"}, {"age_hours": 7.0}, now=NOW) == pytest.approx(7.0)


def test_v11_pareto_enchant_rare_coverage_outlier_trim_and_soft_fallback() -> None:
    def mk_row(
        lid: str,
        price: float,
        mod_values: dict[str, float],
        mod_bounds: dict[str, tuple[float, float]] | None = None,
        enchants: list[str] | None = None,
        rarity: str = "unique",
        explicit: list[str] | None = None,
        age: float = 5.0,
    ) -> dict[str, Any]:
        item = ExtractedItem(
            listing_id=lid,
            item_name="Item",
            base_type="Base",
            rarity=rarity,
            indexed_at=_iso_hours_ago(age, NOW),
            age_hours=age,
            has_buyout_fee=True,
            corrupted=False,
            socket_count=1,
            granted_skill_level=0,
            enchant_hashes=enchants or [],
            mod_values=mod_values,
            mod_bounds=mod_bounds or {},
            explicit_stat_hashes=explicit if explicit is not None else [k for k in mod_values if k.startswith("explicit.")],
        )
        return _make_listing_row(item, price_exalt=price)

    # 1. Variable enchant dominance: comp with weaker enchant MUST NOT dominate candidate.
    enc_h = "enchant.stat_spirit"
    cand_enc = ExtractedItem(
        listing_id="cand_enc",
        item_name="Cap",
        base_type="Cap",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.2, NOW),
        age_hours=0.2,
        has_buyout_fee=True,
        socket_count=1,
        enchant_hashes=[enc_h],
        mod_values={"explicit.stat_spirit": 90.0, enc_h: 28.0},
        mod_bounds={"explicit.stat_spirit": (80.0, 100.0), enc_h: (20.0, 30.0)},
        explicit_stat_hashes=["explicit.stat_spirit"],
    )
    pool_enc = [
        mk_row("low_enc", 500.0, {"explicit.stat_spirit": 95.0, enc_h: 20.0}, {"explicit.stat_spirit": (80.0, 100.0), enc_h: (20.0, 30.0)}, [enc_h]),
        mk_row("high_enc_1", 1500.0, {"explicit.stat_spirit": 92.0, enc_h: 29.0}, {"explicit.stat_spirit": (80.0, 100.0), enc_h: (20.0, 30.0)}, [enc_h]),
        mk_row("high_enc_2", 1600.0, {"explicit.stat_spirit": 94.0, enc_h: 30.0}, {"explicit.stat_spirit": (80.0, 100.0), enc_h: (20.0, 30.0)}, [enc_h]),
    ]
    res_enc = find_pareto_floor(cand_enc, pool_enc, now=NOW)
    assert res_enc["pareto_floor_exalt"] == 1500.0
    assert "low_enc" not in res_enc["comparable_ids"]

    # 2. Rare multi-mod coverage: 5 mods requires ceil(0.8 * 5) = 4 shared mods.
    rare_hashes = [f"explicit.m{i}" for i in range(5)]
    cand_rare = ExtractedItem(
        listing_id="cand_rare",
        item_name="Rare Ring",
        base_type="Gold Ring",
        rarity="rare",
        indexed_at=_iso_hours_ago(0.2, NOW),
        age_hours=0.2,
        has_buyout_fee=True,
        socket_count=1,
        mod_values={h: 50.0 for h in rare_hashes},
        mod_bounds={h: (0.0, 100.0) for h in rare_hashes},
        explicit_stat_hashes=rare_hashes,
    )
    pool_rare = [
        # Only 3/5 mods -> MUST be ignored even though cheaper!
        mk_row("r_3of5", 200.0, {h: 80.0 for h in rare_hashes[:3]}, rarity="rare"),
        # 4/5 mods -> accepted!
        mk_row("r_4of5", 1000.0, {h: 60.0 for h in rare_hashes[:4]}, rarity="rare"),
        # 5/5 mods -> accepted!
        mk_row("r_5of5_a", 1200.0, {h: 65.0 for h in rare_hashes}, rarity="rare"),
        mk_row("r_5of5_b", 1300.0, {h: 70.0 for h in rare_hashes}, rarity="rare"),
    ]
    res_rare = find_pareto_floor(cand_rare, pool_rare, now=NOW)
    assert res_rare["pareto_floor_exalt"] == 1000.0
    assert "r_3of5" not in res_rare["comparable_ids"]
    assert "r_4of5" in res_rare["comparable_ids"]

    # 3. 1-outlier trim when len(selected) >= 5 and selected[0] < 0.65 * selected[1].
    cand_trim = ExtractedItem(
        listing_id="cand_trim",
        item_name="Trim Test",
        base_type="Base",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.2, NOW),
        age_hours=0.2,
        has_buyout_fee=True,
        socket_count=1,
        mod_values={"explicit.stat_a": 50.0},
        mod_bounds={"explicit.stat_a": (0.0, 100.0)},
        explicit_stat_hashes=["explicit.stat_a"],
    )
    pool_trim = [
        mk_row("t_bait", 500.0, {"explicit.stat_a": 60.0}),   # < 0.65 * 1000
        mk_row("t_1", 1000.0, {"explicit.stat_a": 62.0}),
        mk_row("t_2", 1050.0, {"explicit.stat_a": 64.0}),
        mk_row("t_3", 1100.0, {"explicit.stat_a": 66.0}),
        mk_row("t_4", 1200.0, {"explicit.stat_a": 70.0}),
    ]
    res_trim = find_pareto_floor(cand_trim, pool_trim, now=NOW)
    assert res_trim["pareto_outlier_trimmed"] is True
    assert res_trim["pareto_floor_exalt"] == 1000.0

    # 4. Soft utility-ball fallback when no listing strictly dominates all mods.
    cand_soft = ExtractedItem(
        listing_id="cand_soft",
        item_name="Soft Test",
        base_type="Base",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.2, NOW),
        age_hours=0.2,
        has_buyout_fee=True,
        socket_count=1,
        mod_values={"explicit.a": 95.0, "explicit.b": 90.0},
        mod_bounds={"explicit.a": (0.0, 100.0), "explicit.b": (0.0, 100.0)},
        explicit_stat_hashes=["explicit.a", "explicit.b"],
    )
    pool_soft = [
        # Slightly lower on a (90) but higher on b (95) -> utility equals cand (both 92.5)!
        mk_row("s1", 1800.0, {"explicit.a": 90.0, "explicit.b": 95.0}),
        mk_row("s2", 1900.0, {"explicit.a": 88.0, "explicit.b": 98.0}),
        mk_row("s3", 700.0, {"explicit.a": 50.0, "explicit.b": 50.0}),
        mk_row("s4", 800.0, {"explicit.a": 60.0, "explicit.b": 55.0}),
        mk_row("s5", 900.0, {"explicit.a": 40.0, "explicit.b": 70.0}),
    ]
    res_soft = find_pareto_floor(cand_soft, pool_soft, mod_weights={"explicit.a": 1.0, "explicit.b": 1.0}, now=NOW)
    assert res_soft["new_market_high_roll"] is True
    assert res_soft["pareto_soft"] is True
    assert res_soft["pareto_floor_exalt"] == 1800.0
    assert set(res_soft["comparable_ids"]) == {"s1", "s2"}


def test_v11_quantile_monotonic_dual_mad_and_diagnostics(tmp_path: Path) -> None:
    rng = random.Random(2026)
    dataset: list[dict[str, Any]] = []
    for i in range(120):
        spirit = rng.randint(80, 100)
        age_h = rng.uniform(0.5, 96.0)
        # Strong positive relationship with spirit so GBDT learns positive slope and high skill.
        roll_frac = (spirit - 80) / 20.0
        div_price = 2.0 + 4.0 * roll_frac + rng.uniform(-0.2, 0.2)
        if i == 0:
            # High-roll legitimate premium (should be preserved by MAD fence)
            spirit = 100
            div_price = 7.2
        item = ExtractedItem(
            listing_id=f"sp_{i}",
            item_name="Alpha's Howl",
            base_type="Plumed Cap",
            rarity="unique",
            indexed_at=_iso_hours_ago(age_h, NOW),
            age_hours=age_h,
            has_buyout_fee=True,
            socket_count=2,
            granted_skill_level=0,
            mod_values={"explicit.stat_spirit": float(spirit)},
            mod_bounds={"explicit.stat_spirit": (80.0, 100.0)},
            explicit_stat_hashes=["explicit.stat_spirit"],
        )
        dataset.append(_make_listing_row(item, price_exalt=div_price * DIVINE_TO_EXALT))

    # Append obvious troll ask (1000 div) that MAD MUST drop.
    troll = ExtractedItem(
        listing_id="troll_ask",
        item_name="Alpha's Howl",
        base_type="Plumed Cap",
        rarity="unique",
        indexed_at=_iso_hours_ago(1.0, NOW),
        age_hours=1.0,
        has_buyout_fee=True,
        socket_count=2,
        granted_skill_level=0,
        mod_values={"explicit.stat_spirit": 90.0},
        mod_bounds={"explicit.stat_spirit": (80.0, 100.0)},
        explicit_stat_hashes=["explicit.stat_spirit"],
    )
    dataset.append(_make_listing_row(troll, price_exalt=1000.0 * DIVINE_TO_EXALT))

    diag, bundle = train_quantile_model("v11_mono", dataset, models_dir=tmp_path, now=NOW)
    assert diag.mode == "dual"
    assert bundle is not None
    # Troll dropped, legitimate premium preserved (sample_count == 120).
    assert diag.sample_count == 120
    assert diag.cv_coverage is not None and 0.05 <= diag.cv_coverage <= 0.45
    assert diag.cv_skill_score is not None and math.isfinite(diag.cv_skill_score)
    assert diag.oof_sigma is not None and diag.oof_sigma >= 0.03
    assert diag.cal_shift_log is not None and -0.25 <= diag.cal_shift_log <= 0.25
    assert "diagnostics_extra" in diag.feature_schema

    # Dual-quantile ordering: P_50 >= P_20.
    cand_90 = ExtractedItem(
        listing_id="c90",
        item_name="Alpha's Howl",
        base_type="Plumed Cap",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.1, NOW),
        age_hours=0.1,
        socket_count=2,
        mod_values={"explicit.stat_spirit": 90.0},
    )
    cand_96 = cand_90.model_copy(update={"listing_id": "c96", "mod_values": {"explicit.stat_spirit": 96.0}})
    p20_90, p50_90 = predict_model_floors(bundle, cand_90)
    p20_96, p50_96 = predict_model_floors(bundle, cand_96)
    assert p50_90 >= p20_90
    assert p50_96 >= p20_96

    # Monotonic constraint on mod value: +96 Spirit >= +90 Spirit.
    assert p20_96 >= p20_90 - 1e-6
    assert p50_96 >= p50_90 - 1e-6

    # Monotonic constraint on log1p(age_hours): age=100h >= age=0h.
    n_features = bundle["n_features"]
    sp_idx = bundle["stat_hash_index"]["explicit.stat_spirit"]
    x_age0 = np.zeros((1, n_features), dtype=np.float64)
    x_age0[0, sp_idx] = 90.0
    x_age0[0, bundle["n_stats"] + 1] = 2.0  # socket_count
    x_age100 = x_age0.copy()
    x_age100[0, -1] = math.log1p(100.0)
    assert float(bundle["model_q20"].predict(x_age100)[0]) >= float(bundle["model_q20"].predict(x_age0)[0]) - 1e-9


def test_v11_scorer_min_savings_and_snr_guard(tmp_path: Path) -> None:
    dataset = _build_liminal_coil_dataset(60, seed=42)
    scorer = FloorScorer(models_dir=tmp_path)
    cfg = WatchlistConfig(min_savings_exalt=10_000.0)  # impossibly high savings gate
    scorer.train("gate_test", dataset, cfg, instant_buyout_only=True)

    cand = ExtractedItem(
        listing_id="gate_cand",
        item_name="Liminal Coil",
        base_type="Twisted Wand",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.1, NOW),
        age_hours=0.1,
        has_buyout_fee=True,
        socket_count=0,
        quality=20,
        ilvl=82,
        granted_skill_level=20,
        mod_values={
            "explicit.stat_chaos_per_curse": 31.0,
            "explicit.stat_phys_per_curse": 31.0,
            "explicit.stat_cast_speed": 25.0,
            "explicit.stat_more_spell_dmg": 30.0,
        },
        mod_bounds={
            "explicit.stat_chaos_per_curse": (23.0, 31.0),
            "explicit.stat_phys_per_curse": (23.0, 31.0),
            "explicit.stat_cast_speed": (15.0, 25.0),
            "explicit.stat_more_spell_dmg": (20.0, 30.0),
        },
        explicit_stat_hashes=[
            "explicit.stat_chaos_per_curse",
            "explicit.stat_phys_per_curse",
            "explicit.stat_cast_speed",
            "explicit.stat_more_spell_dmg",
        ],
    )
    # Huge discount on paper, but below min_savings_exalt=10000 -> forced tier 0.
    hit_min_sav = scorer.score("gate_test", cand, 7.0 * DIVINE_TO_EXALT, "7 divine", "ok", cfg, dataset)
    assert hit_min_sav.tier == 0
    assert hit_min_sav.model_median_exalt is not None
    assert hit_min_sav.spread_ratio is not None and hit_min_sav.spread_ratio >= 0.0
    assert hit_min_sav.snr_sigma is not None

    # SNR guard: empty active_listings -> pareto_floor_exalt is None, huge min_snr_sigma caps tier at <= 1.
    cfg_snr = WatchlistConfig(min_savings_exalt=10.0, min_snr_sigma=999.0)
    hit_snr = scorer.score("gate_test", cand, 7.0 * DIVINE_TO_EXALT, "7 divine", "ok", cfg_snr, [])
    assert hit_snr.mode == "dual"
    assert hit_snr.pareto_floor_exalt is None
    assert hit_snr.tier == 1


# ---------------------------------------------------------------------------
# V1.2 / V1.3 Enhancement Tests
# ---------------------------------------------------------------------------


def test_v12_exact_discrete_dp_and_weighted_roll_rank() -> None:
    # Single-mod exact discrete: [1..10], v=10 -> 10.0%
    cand_1 = ExtractedItem(
        listing_id="dp_1",
        item_name="Single",
        base_type="Ring",
        rarity="unique",
        indexed_at=_iso_hours_ago(1.0, NOW),
        age_hours=1.0,
        mod_values={"explicit.a": 10.0},
        mod_bounds={"explicit.a": (1.0, 10.0)},
        explicit_stat_hashes=["explicit.a"],
    )
    pct_1, _ = compute_roll_percentiles(cand_1, [])
    assert pct_1 == pytest.approx(10.0, abs=1e-6)

    # 4-mod p_i=0.30 (v=71 in [1..100]) -> exact DP ~29% (NOT 0.81%!)
    cand_4 = ExtractedItem(
        listing_id="dp_4",
        item_name="FourMod",
        base_type="Ring",
        rarity="unique",
        indexed_at=_iso_hours_ago(1.0, NOW),
        age_hours=1.0,
        mod_values={f"explicit.m{i}": 71.0 for i in range(4)},
        mod_bounds={f"explicit.m{i}": (1.0, 100.0) for i in range(4)},
        explicit_stat_hashes=[f"explicit.m{i}" for i in range(4)],
    )
    pct_4, _ = compute_roll_percentiles(cand_4, [])
    assert pct_4 is not None
    assert pct_4 == pytest.approx(29.0, abs=2.0)

    # Weighted roll rank: max primary mod (w=1.0) MUST rank better (lower %) than max filler mod (w=0.1)
    weights = {"explicit.primary": 1.0, "explicit.filler": 0.1}
    cand_primary_max = ExtractedItem(
        listing_id="w_prim",
        item_name="Weighted",
        base_type="Ring",
        rarity="unique",
        indexed_at=_iso_hours_ago(1.0, NOW),
        age_hours=1.0,
        mod_values={"explicit.primary": 10.0, "explicit.filler": 1.0},
        mod_bounds={"explicit.primary": (1.0, 10.0), "explicit.filler": (1.0, 10.0)},
        explicit_stat_hashes=["explicit.primary", "explicit.filler"],
    )
    cand_filler_max = cand_primary_max.model_copy(
        update={
            "listing_id": "w_fill",
            "mod_values": {"explicit.primary": 1.0, "explicit.filler": 10.0},
        }
    )
    w_prim = compute_weighted_roll_percentile(cand_primary_max, weights)
    w_fill = compute_weighted_roll_percentile(cand_filler_max, weights)
    assert w_prim is not None and w_fill is not None
    assert w_prim < w_fill
    assert w_prim <= 15.0
    assert w_fill >= 75.0
    assert compute_weighted_roll_percentile(cand_primary_max, None) is None
    assert compute_weighted_roll_percentile(cand_primary_max, {}) is None


def test_v12_extractor_signed_bounds_reduced_line() -> None:
    extractor = PoE2FeatureExtractor()
    entry = {
        "id": "neg_bounds_01",
        "listing": {"fee": {"amount": 25000, "currency": "gold"}},
        "item": {
            "name": "Cursed Charm",
            "baseType": "Ring",
            "rarity": "unique",
            "explicitMods": [
                "12% reduced Attribute Requirements",
                "Every 4 seconds, 15% reduced Reservation Efficiency",
                "-8% to Fire Resistance",
            ],
            "extended": {
                "mods": {
                    "explicit": [
                        {"magnitudes": [{"hash": "explicit.attr_red", "min": -20, "max": -10}]},
                        {"magnitudes": [{"hash": "explicit.res_red", "min": -20, "max": -10}]},
                        {"magnitudes": [{"hash": "explicit.neg_fire", "min": -15, "max": -5}]},
                    ]
                },
                "hashes": {
                    "explicit": [
                        ["explicit.attr_red", [0]],
                        ["explicit.res_red", [1]],
                        ["explicit.neg_fire", [2]],
                    ]
                },
            },
        },
    }
    ext = extractor.extract(entry, now=NOW)
    assert ext.mod_values["explicit.attr_red"] == pytest.approx(-12.0)
    assert ext.mod_bounds["explicit.attr_red"] == (-20.0, -10.0)
    assert ext.mod_values["explicit.res_red"] == pytest.approx(-15.0)
    # Already-negative line must NOT be double-negated.
    assert ext.mod_values["explicit.neg_fire"] == pytest.approx(-8.0)


def test_v12_extractor_rare_gear_features() -> None:
    extractor = PoE2FeatureExtractor()
    entry = {
        "id": "rare_full_01",
        "listing": {
            "account": {"name": "  ExileTrader99  "},
            "fee": {"amount": 18500, "currency": "gold"},
            "method": "instant",
            "price": {"amount": 5, "currency": "divine"},
        },
        "item": {
            "name": "Miracle Carapace",
            "baseType": "Expert Plate",
            "rarity": "rare",
            "ilvl": 82,
            "socketedItems": [{"name": "Iron Rune"}],
            "runeMods": ["+20% to Fire Resistance", "+20% to Cold Resistance"],
            "explicitMods": [
                "+30% to Fire Resistance",
                "+15% to all Elemental Resistances",
                "+20% to Chaos Resistance",
                "+25 to Strength",
                "+10 to all Attributes",
                "+5% to maximum Fire Resistance",
                "15% reduced Attribute Requirements",
            ],
            "extended": {
                "ar": 850.5,
                "ev": 420.0,
                "es": 0,
                "dps": 310.2,
                "pdps": 200.0,
                "edps": 110.2,
                "aps": 1.65,
                "crit": 8.5,
                "mods": {
                    "explicit": [
                        {"tier": "S1", "magnitudes": [{"hash": "explicit.fire_res", "min": 25, "max": 35}]},
                        {"tier": "S2", "magnitudes": [{"hash": "explicit.all_ele", "min": 10, "max": 16}]},
                        {"tier": "S3", "magnitudes": [{"hash": "explicit.chaos_res", "min": 15, "max": 25}]},
                        {"tier": "P1", "magnitudes": [{"hash": "explicit.str", "min": 20, "max": 30}]},
                    ]
                },
                "hashes": {
                    "explicit": [
                        ["explicit.fire_res", [0]],
                        ["explicit.all_ele", [1]],
                        ["explicit.chaos_res", [2]],
                        ["explicit.str", [3]],
                        ["explicit.all_attr", [4]],
                        ["explicit.max_fire", [5]],
                        ["explicit.attr_req", [6]],
                    ],
                    "rune": [
                        ["rune.fire_res", [0]],
                        ["rune.cold_res", [1]],
                    ],
                },
            },
        },
    }
    ext = extractor.extract(entry, now=NOW)
    assert ext.account_name == "ExileTrader99"
    assert ext.fee_gold == 18500
    assert ext.socketed_rune_count == 2  # max(1 socketedItems, 2 runeMods)
    assert ext.rune_mod_hashes == ["rune.fire_res", "rune.cold_res"]
    assert "rune.fire_res" not in ext.explicit_stat_hashes
    assert "rune.fire_res" not in ext.mod_values

    assert ext.local_stats == {
        "dps": 310.2,
        "pdps": 200.0,
        "edps": 110.2,
        "ar": 850.5,
        "ev": 420.0,
        "aps": 1.65,
        "crit": 8.5,
    }
    assert "es" not in ext.local_stats  # zero excluded

    assert ext.affix_counts == {
        "prefix_count": 1,
        "suffix_count": 3,
        "open_prefixes": 2,
        "open_suffixes": 0,
    }
    # ele res: 30 (fire) + 3*15 (all ele) = 75 (max fire excluded, rune excluded)
    # all res: 75 + 20 (chaos) = 95
    # attributes: 25 (str) + 3*10 (all attr) = 55 (attr req excluded)
    assert ext.pseudo_stats["total_ele_res"] == pytest.approx(75.0)
    assert ext.pseudo_stats["total_all_res"] == pytest.approx(95.0)
    assert ext.pseudo_stats["total_attributes"] == pytest.approx(55.0)


def test_v12_pareto_seller_dedup_and_live_ts_cache() -> None:
    def mk(lid: str, price: float, account: str | None, age_h: float = 5.0) -> dict[str, Any]:
        item = ExtractedItem(
            listing_id=lid,
            item_name="Test",
            base_type="Base",
            rarity="unique",
            indexed_at=_iso_hours_ago(age_h, NOW),
            age_hours=age_h,
            has_buyout_fee=True,
            socket_count=1,
            granted_skill_level=0,
            account_name=account,
            mod_values={"explicit.stat_a": 60.0},
            mod_bounds={"explicit.stat_a": (0.0, 100.0)},
            explicit_stat_hashes=["explicit.stat_a"],
        )
        return _make_listing_row(item, price_exalt=price)

    cand = ExtractedItem(
        listing_id="cand_sd",
        item_name="Test",
        base_type="Base",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.1, NOW),
        age_hours=0.1,
        has_buyout_fee=True,
        socket_count=1,
        granted_skill_level=0,
        mod_values={"explicit.stat_a": 50.0},
        mod_bounds={"explicit.stat_a": (0.0, 100.0)},
        explicit_stat_hashes=["explicit.stat_a"],
    )

    # 1 price-fixer lists 6 copies at 500 ex; 4 honest sellers list at 1000..1150 ex.
    # Without seller dedup, the 2nd 500 ex copy keeps the floor at 500!
    # With seller dedup, the fixer gets 1 vote (500), then outlier trim drops 500 -> floor is 1000!
    pool = [
        mk(f"fixer_{i}", 500.0 + i, "PriceFixerBob") for i in range(6)
    ] + [
        mk("honest_1", 1000.0, "SellerA"),
        mk("honest_2", 1050.0, "SellerB"),
        mk("honest_3", 1100.0, "SellerC"),
        mk("honest_4", 1150.0, None),  # anonymous always kept
    ]
    res = find_pareto_floor(cand, pool, now=NOW)
    assert res["pareto_floor_exalt"] == 1000.0
    assert res["pareto_outlier_trimmed"] is True
    # Only 1 fixer copy survived dedup
    fixer_ids = [lid for lid in res["comparable_ids"] if lid.startswith("fixer_")]
    assert len(fixer_ids) == 1
    assert "honest_4" in res["comparable_ids"]

    # Cache hit populates _parsed_pareto and computes live age against `now`
    assert "_parsed_pareto" in pool[0]
    future_now = NOW + timedelta(hours=100)
    # All honest sellers are now >72h old; add one brand-new expensive seller
    fresh_row = mk("fresh_high", 2000.0, "FreshSeller", age_h=0.0)
    fresh_row["indexed_at"] = _iso_hours_ago(1.0, future_now)
    res_future = find_pareto_floor(cand, pool + [fresh_row], now=future_now)
    assert res_future["pareto_floor_exalt"] == 2000.0

    # Cache invalidates when price_exalt changes (e.g. FX refresh)
    single_pool = [
        mk("fx_1", 1000.0, "S1"),
        mk("fx_2", 1100.0, "S2"),
        mk("fx_3", 1200.0, "S3"),
    ]
    assert find_pareto_floor(cand, single_pool, now=NOW)["pareto_floor_exalt"] == 1000.0
    single_pool[0]["price_exalt"] = 1500.0
    res_fx = find_pareto_floor(cand, single_pool, now=NOW)
    assert res_fx["pareto_floor_exalt"] == 1100.0


def test_v12_quantile_hierarchical_shrinkage_unseen_tiny_bucket(tmp_path: Path) -> None:
    dataset = _build_liminal_coil_dataset(180, seed=77)
    # Add a tiny n=2 bucket under skill20|sock0|corr1|enc:rare priced high (~16 div)
    for i in range(2):
        item = ExtractedItem(
            listing_id=f"tiny_bkt_{i}",
            item_name="Liminal Coil",
            base_type="Twisted Wand",
            rarity="unique",
            indexed_at=_iso_hours_ago(2.0, NOW),
            age_hours=2.0,
            has_buyout_fee=True,
            corrupted=True,
            socket_count=0,
            quality=20,
            ilvl=82,
            granted_skill_level=20,
            enchant_hashes=["enc.rare"],
            mod_values={
                "explicit.stat_chaos_per_curse": 28.0,
                "explicit.stat_phys_per_curse": 28.0,
                "explicit.stat_cast_speed": 22.0,
                "explicit.stat_more_spell_dmg": 26.0,
            },
            explicit_stat_hashes=[
                "explicit.stat_chaos_per_curse",
                "explicit.stat_phys_per_curse",
                "explicit.stat_cast_speed",
                "explicit.stat_more_spell_dmg",
            ],
        )
        dataset.append(_make_listing_row(item, price_exalt=16.0 * DIVINE_TO_EXALT))

    diag, bundle = train_quantile_model("hier_test", dataset, models_dir=tmp_path, now=NOW)
    assert diag.mode == "dual"
    assert bundle is not None
    assert "hier_q20" in bundle
    assert "hier_sigma" in bundle
    assert "buckets" in diag.feature_schema["diagnostics_extra"]
    assert len(diag.feature_schema["diagnostics_extra"]["buckets"]) >= 2

    # Tiny n=2 bucket inherits skill20 parent baseline (~12-16 div), NOT global (~1-2 div)!
    cand_tiny = ExtractedItem(
        listing_id="cand_tiny",
        item_name="Liminal Coil",
        base_type="Twisted Wand",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.1, NOW),
        age_hours=0.1,
        corrupted=True,
        socket_count=0,
        quality=20,
        ilvl=82,
        granted_skill_level=20,
        enchant_hashes=["enc.rare"],
        mod_values={
            "explicit.stat_chaos_per_curse": 28.0,
            "explicit.stat_phys_per_curse": 28.0,
            "explicit.stat_cast_speed": 22.0,
            "explicit.stat_more_spell_dmg": 26.0,
        },
    )
    p20, p50, b_sigma = predict_model_details(bundle, cand_tiny)
    assert p20 > 10.0 * DIVINE_TO_EXALT
    assert p50 >= p20
    assert b_sigma >= 0.03

    # Completely unseen bucket under skill20|sock0 also inherits skill20 parent baseline!
    cand_unseen = cand_tiny.model_copy(
        update={"listing_id": "cand_unseen", "enchant_hashes": ["enc.brand_new"]}
    )
    p20_unseen, _, _ = predict_model_details(bundle, cand_unseen)
    assert p20_unseen > 10.0 * DIVINE_TO_EXALT


def test_v12_drawback_mod_warnings_survival_and_rare_features(tmp_path: Path) -> None:
    rng = random.Random(314)
    dataset: list[dict[str, Any]] = []
    for i in range(100):
        drawback = rng.uniform(5.0, 25.0)
        unlabeled_neg = rng.uniform(1.0, 50.0)
        # Higher drawback & higher unlabeled_neg strongly reduce price
        div_price = max(1.0, 12.0 - 0.25 * drawback - 0.10 * unlabeled_neg + rng.uniform(-0.3, 0.3))
        age_h = rng.uniform(1.0, 48.0)
        item = ExtractedItem(
            listing_id=f"db_{i}",
            item_name="Rare Armor",
            base_type="Plate",
            rarity="rare",
            indexed_at=_iso_hours_ago(age_h, NOW),
            age_hours=age_h,
            has_buyout_fee=True,
            socket_count=0,
            account_name="SpamSeller" if i < 5 else f"Trader_{i}",
            socketed_rune_count=1 if i % 3 == 0 else 0,
            local_stats={"ar": 500.0 + 10.0 * rng.random()},
            affix_counts={"open_prefixes": i % 3, "open_suffixes": (i + 1) % 3},
            pseudo_stats={"total_ele_res": 60.0 + rng.uniform(0, 40), "total_all_res": 80.0 + rng.uniform(0, 40)},
            mod_values={
                "explicit.drawback_cost": drawback,
                "explicit.mystery_bad": unlabeled_neg,
            },
            mod_labels={
                "explicit.drawback_cost": "#% increased Mana Cost of Skills",
                "explicit.mystery_bad": "# to Hidden Stat",
            },
            explicit_stat_hashes=["explicit.drawback_cost", "explicit.mystery_bad"],
        )
        row = _make_listing_row(item, price_exalt=div_price * DIVINE_TO_EXALT)
        if i % 7 == 0:
            row["estimated_sold"] = True
        dataset.append(row)

    diag, bundle = train_quantile_model("drawback_test", dataset, models_dir=tmp_path, now=NOW)
    assert diag.mode == "dual"
    assert bundle is not None
    warnings = diag.feature_schema["diagnostics_extra"]["negative_mod_warnings"]
    assert "explicit.mystery_bad" in warnings
    assert "explicit.mystery_bad" in bundle["negative_mod_warnings"]
    # Drawback mod should NOT be flagged in negative_mod_warnings (handled directly by drawback keyword)
    assert "explicit.drawback_cost" not in warnings
    # Rare gear extra features tracked
    extras = bundle["extra_feature_keys"]
    assert "ar" in extras
    assert "open_prefixes" in extras
    assert "total_ele_res" in extras
    assert "socketed_rune_count" in extras


def test_v12_scorer_deal_score_gold_eff_and_evict(tmp_path: Path) -> None:
    dataset = _build_liminal_coil_dataset(80, seed=55)
    scorer = FloorScorer(models_dir=tmp_path)
    cfg = WatchlistConfig()
    scorer.train("score_v12", dataset, cfg, instant_buyout_only=True)

    cand = ExtractedItem(
        listing_id="v12_deal",
        item_name="Liminal Coil",
        base_type="Twisted Wand",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.1, NOW),
        age_hours=0.1,
        has_buyout_fee=True,
        fee_gold=20000,
        socket_count=0,
        quality=20,
        ilvl=82,
        granted_skill_level=20,
        mod_values={
            "explicit.stat_chaos_per_curse": 31.0,
            "explicit.stat_phys_per_curse": 31.0,
            "explicit.stat_cast_speed": 25.0,
            "explicit.stat_more_spell_dmg": 30.0,
        },
        mod_bounds={
            "explicit.stat_chaos_per_curse": (23.0, 31.0),
            "explicit.stat_phys_per_curse": (23.0, 31.0),
            "explicit.stat_cast_speed": (15.0, 25.0),
            "explicit.stat_more_spell_dmg": (20.0, 30.0),
        },
        explicit_stat_hashes=[
            "explicit.stat_chaos_per_curse",
            "explicit.stat_phys_per_curse",
            "explicit.stat_cast_speed",
            "explicit.stat_more_spell_dmg",
        ],
    )
    listed_ex = 7.0 * DIVINE_TO_EXALT
    hit = scorer.score("score_v12", cand, listed_ex, "7 divine", "ok", cfg, dataset)
    assert hit.tier == 3
    assert hit.fee_gold == 20000
    assert hit.weighted_roll_top_pct is not None and hit.weighted_roll_top_pct <= 1.0
    assert hit.bucket_sigma is not None and hit.bucket_sigma >= 0.03
    assert hit.expected_profit_exalt is not None and hit.expected_profit_exalt > 0.0
    assert hit.exalt_per_10k_gold == pytest.approx(hit.abs_savings_exalt / 2.0, rel=1e-4)
    assert hit.deal_score is not None and 70.0 <= hit.deal_score <= 100.0

    # evict() removes cached bundle cleanly
    assert "score_v12" in scorer._bundles
    scorer.evict("score_v12")
    assert "score_v12" not in scorer._bundles
    # Evicting a missing id is a safe no-op
    scorer.evict("does_not_exist")


def test_extractor_real_poe2_dict_mods_and_gems() -> None:
    entries = _load_fixture("liminal_coil_real_poe2_fetch.json")
    extractor = PoE2FeatureExtractor()
    items = {e["id"]: extractor.extract(e, now=NOW) for e in entries}

    # Identified unsocketed wand with innate Coiling Bolts skill gem
    lc1 = items["real_lc_01_cheapest_l19"]
    assert lc1.identified is True
    assert lc1.socket_count == 0
    assert lc1.socketed_rune_count == 0
    assert lc1.granted_skill_level == 19
    assert lc1.has_buyout_fee is True
    assert lc1.fee_gold is not None and lc1.fee_gold > 0
    assert lc1.mod_bounds["explicit.stat_2653175601"] == (23.0, 31.0)
    assert lc1.mod_bounds["explicit.stat_1548338404"] == (23.0, 31.0)
    assert lc1.mod_bounds["explicit.stat_586295982"] == (43.0, 53.0)
    assert lc1.mod_bounds["explicit.stat_2891184298"] == (7.0, 13.0)
    # "stat." prefix normalized and PoE2 link brackets stripped
    assert not any(h.startswith("stat.") for h in lc1.explicit_stat_hashes)
    assert "explicit.stat_2653175601" in lc1.explicit_stat_hashes
    assert "[" not in lc1.mod_labels["explicit.stat_2653175601"]
    assert "]" not in lc1.mod_labels["explicit.stat_2653175601"]
    assert "[" not in lc1.mod_labels["explicit.stat_2939415499"]
    assert "Magnitudes of Curses" in lc1.mod_labels["explicit.stat_2939415499"]

    roll_top_pct, mod_summary = compute_roll_percentiles(lc1, [])
    assert roll_top_pct is not None and 0.0 < roll_top_pct <= 100.0
    assert len(mod_summary) == 4

    # Unidentified wand
    lc_unid = items["real_lc_07_unidentified"]
    assert lc_unid.identified is False
    assert lc_unid.explicit_stat_hashes == []
    assert lc_unid.socketed_rune_count == 0

    # Rune wand: runeMods normalized and counted
    lc_rune = items["real_lc_10_sock1_rune"]
    assert lc_rune.socket_count == 1
    assert lc_rune.socketed_rune_count >= 1
    assert "rune.stat_124131830" in lc_rune.rune_mod_hashes
    assert not any(h.startswith("stat.") for h in lc_rune.rune_mod_hashes)


def test_deal_score_zero_for_overpriced_and_unidentified_isolation(tmp_path: Path) -> None:
    dataset = _build_liminal_coil_dataset(60, seed=77)
    # Add 5 unidentified blank items priced very cheaply
    for i in range(5):
        unid = ExtractedItem(
            listing_id=f"unid_{i}",
            item_name="Twisted Wand",
            base_type="Twisted Wand",
            rarity="unique",
            indexed_at=_iso_hours_ago(1.0 + i, NOW),
            age_hours=1.0 + i,
            price_amount=1.0,
            price_currency="exalted",
            has_buyout_fee=True,
            identified=False,
            socket_count=0,
            ilvl=84,
            granted_skill_level=20,
        )
        dataset.append(_make_listing_row(unid, price_exalt=1.0))

    scorer = FloorScorer(models_dir=tmp_path)
    cfg = WatchlistConfig()
    diag = scorer.train("iso_test", dataset, cfg, instant_buyout_only=True)
    # All 5 unidentified rows must be excluded from ML training
    assert diag.sample_count <= 60

    # Overpriced identified item -> deal_score must be strictly 0.0
    overpriced = ExtractedItem(
        listing_id="overpriced_cand",
        item_name="Liminal Coil",
        base_type="Twisted Wand",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.2, NOW),
        age_hours=0.2,
        has_buyout_fee=True,
        socket_count=0,
        quality=20,
        ilvl=82,
        granted_skill_level=20,
        mod_values={
            "explicit.stat_chaos_per_curse": 25.0,
            "explicit.stat_phys_per_curse": 25.0,
            "explicit.stat_cast_speed": 18.0,
            "explicit.stat_more_spell_dmg": 23.0,
        },
        mod_bounds={
            "explicit.stat_chaos_per_curse": (23.0, 31.0),
            "explicit.stat_phys_per_curse": (23.0, 31.0),
            "explicit.stat_cast_speed": (15.0, 25.0),
            "explicit.stat_more_spell_dmg": (20.0, 30.0),
        },
        explicit_stat_hashes=[
            "explicit.stat_chaos_per_curse",
            "explicit.stat_phys_per_curse",
            "explicit.stat_cast_speed",
            "explicit.stat_more_spell_dmg",
        ],
    )
    hit_over = scorer.score("iso_test", overpriced, 50000.0, "142 divine", "ok", cfg, dataset)
    assert hit_over.discount_pct is not None and hit_over.discount_pct < 0.0
    assert hit_over.deal_score == 0.0
    assert hit_over.tier == 0
    # Unidentified cheap items must NOT pollute the identified Pareto floor
    assert hit_over.pareto_floor_exalt is None or hit_over.pareto_floor_exalt > 10.0

    # Scoring an unidentified candidate skips the identified ML model
    unid_cand = ExtractedItem(
        listing_id="unid_cand",
        item_name="Twisted Wand",
        base_type="Twisted Wand",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.2, NOW),
        age_hours=0.2,
        has_buyout_fee=True,
        identified=False,
        socket_count=0,
        ilvl=84,
        granted_skill_level=20,
    )
    hit_unid = scorer.score("iso_test", unid_cand, 2.0, "2 exalted", "ok", cfg, dataset)
    assert hit_unid.mode == "pareto_only"
    assert hit_unid.model_floor_exalt is None
    assert hit_unid.model_median_exalt is None
    assert hit_unid.roll_top_pct is None
    assert hit_unid.mod_summary == []
    assert hit_unid.pareto_floor_exalt == 1.0


def test_long_gzip_search_id_hashed_artifact_path(tmp_path: Path) -> None:
    long_id = (
        "H4sIAAAAAAAAAzXMMQqAMBAF0avIrz2Bra2lYCEpVl1hISbBrIiE3N0EsX0DkxCV9IroEnxQ8Q4dIq_XSYtl5BaODi42yCGObNN7sWihT6g63hKVt2YitxWtr7Ka098_3sUqnzWYbPILw6MiIHMAAAA"
    )
    assert len(long_id) > 140
    dataset = _build_liminal_coil_dataset(35, seed=88)
    scorer = FloorScorer(models_dir=tmp_path)
    cfg = WatchlistConfig()
    diag = scorer.train(long_id, dataset, cfg, instant_buyout_only=True)
    assert diag.artifact_path is not None
    art_name = Path(diag.artifact_path).name
    assert art_name.startswith("wl_") and art_name.endswith(".pkl")
    assert len(art_name) < 40
    assert Path(diag.artifact_path).is_file()

    # Fresh FloorScorer must reload the hashed artifact cleanly
    reloaded = FloorScorer(models_dir=tmp_path)
    bundle = reloaded._get_bundle(long_id)
    assert bundle is not None and bundle["search_id"] == long_id


def test_quality_bracket_parsing_and_vaal_oob_percentiles() -> None:
    extractor = PoE2FeatureExtractor()
    entry = {
        "id": "corr_eb_sample",
        "listing": {
            "method": "psapi",
            "indexed": "2026-12-25T00:23:09Z",
            "price": {"type": "~b/o", "amount": 1, "currency": "chaos"},
            "fee": 25573,
        },
        "item": {
            "name": "Liminal Coil",
            "baseType": "Twisted Wand",
            "rarity": "Unique",
            "ilvl": 84,
            "identified": True,
            "corrupted": True,
            "sockets": [{"group": 0, "type": "rune"}],
            "properties": [
                {"name": "[Wand]", "values": [], "displayMode": 0},
                {"name": "[Quality]", "values": [["+20%", 1]], "displayMode": 0},
            ],
            "grantedSkills": [
                {"name": "Grants Skill", "values": [["Level 19 Coiling Bolts", 25]]}
            ],
            "explicitMods": [
                {"description": "Spell Hits [Gain] 29% of Damage as Extra [Chaos] Damage per [Curse] on target", "domain": "explicit", "hash": "stat.explicit.stat_2653175601", "mods": [{"magnitudes": [{"min": "23", "max": "31"}]}]},
                {"description": "Spell Hits [Gain] 35% of Damage as Extra [Physical] Damage per [Curse] on target", "domain": "explicit", "hash": "stat.explicit.stat_1548338404", "mods": [{"magnitudes": [{"min": "23", "max": "31"}]}]},
                {"description": "42% more [Spell] Damage", "domain": "explicit", "hash": "stat.explicit.stat_586295982", "mods": [{"magnitudes": [{"min": "43", "max": "53"}]}]},
                {"description": "9% increased Cast Speed", "domain": "explicit", "hash": "stat.explicit.stat_2891184298", "mods": [{"magnitudes": [{"min": "7", "max": "13"}]}]},
            ],
            "extended": {
                "hashes": {
                    "explicit": [
                        ["explicit.stat_2653175601", [0]],
                        ["explicit.stat_1548338404", [1]],
                        ["explicit.stat_586295982", [2]],
                        ["explicit.stat_2891184298", [3]],
                    ]
                }
            },
        },
    }
    ext = extractor.extract(entry, now=NOW)
    assert ext.quality == 20

    roll_pct, summaries = compute_roll_percentiles(ext, [])
    assert roll_pct is not None and 0.0 < roll_pct < 100.0
    by_hash = {s.stat_hash: s for s in summaries}
    # Base range stays preserved in summary while Vaal-expanded bounds prevent 0.0%
    assert by_hash["explicit.stat_1548338404"].range == [23.0, 31.0]
    assert by_hash["explicit.stat_1548338404"].top_pct is not None
    assert 0.0 < by_hash["explicit.stat_1548338404"].top_pct < 100.0
    assert by_hash["explicit.stat_586295982"].top_pct is not None
    assert by_hash["explicit.stat_586295982"].top_pct < 100.0

    # Over-rolled 35 strictly outranks base max 31 on corrupted comparison
    base_max = ext.model_copy(
        update={
            "mod_values": {
                **ext.mod_values,
                "explicit.stat_1548338404": 31.0,
            }
        }
    )
    _, max_summaries = compute_roll_percentiles(base_max, [])
    max_by_hash = {s.stat_hash: s for s in max_summaries}
    assert by_hash["explicit.stat_1548338404"].top_pct < max_by_hash["explicit.stat_1548338404"].top_pct


def test_corrupted_pareto_mirage_and_snr_guard(tmp_path: Path) -> None:
    rng = random.Random(101)
    dataset: list[dict[str, Any]] = []

    def mk_corr(
        lid: str,
        price: float,
        chaos: float,
        phys: float,
        spell: float,
        cs: float,
        age: float = 12.0,
    ) -> dict[str, Any]:
        it = ExtractedItem(
            listing_id=lid,
            item_name="Liminal Coil",
            base_type="Twisted Wand",
            rarity="unique",
            indexed_at=_iso_hours_ago(age, NOW),
            age_hours=age,
            price_amount=price,
            price_currency="exalted",
            has_buyout_fee=True,
            corrupted=True,
            socket_count=1,
            quality=20,
            ilvl=84,
            granted_skill_level=19,
            account_name=f"seller_{lid}",
            mod_values={
                "explicit.stat_2653175601": chaos,
                "explicit.stat_1548338404": phys,
                "explicit.stat_586295982": spell,
                "explicit.stat_2891184298": cs,
            },
            mod_bounds={
                "explicit.stat_2653175601": (23.0, 31.0),
                "explicit.stat_1548338404": (23.0, 31.0),
                "explicit.stat_586295982": (43.0, 53.0),
                "explicit.stat_2891184298": (7.0, 13.0),
            },
            explicit_stat_hashes=[
                "explicit.stat_2653175601",
                "explicit.stat_1548338404",
                "explicit.stat_586295982",
                "explicit.stat_2891184298",
            ],
        )
        return _make_listing_row(it, price_exalt=price)

    # Very noisy corrupted bucket with mixed/over items spanning 14 ex -> 36060 ex
    for i in range(18):
        p = rng.choice([14.5, 28.9, 202.4, 360.6, 1442.4, 3606.0])
        dataset.append(mk_corr(f"mix_{i}", p, rng.randint(23, 30), rng.randint(29, 36), rng.randint(40, 48), rng.randint(8, 12), age=rng.uniform(2, 48)))
    for i in range(12):
        p = rng.choice([360.6, 721.2, 1442.4, 5769.6])
        dataset.append(mk_corr(f"ovr_{i}", p, rng.randint(28, 34), rng.randint(29, 35), rng.randint(50, 60), rng.randint(9, 13), age=rng.uniform(2, 48)))
    # Lone extreme 100-divine listing strictly dominating candidate
    dataset.append(mk_corr("lone_100div", 36060.0, 36.0, 35.0, 55.0, 10.0, age=12.0))

    cand = ExtractedItem(
        listing_id="eb_cand",
        item_name="Liminal Coil",
        base_type="Twisted Wand",
        rarity="unique",
        indexed_at=_iso_hours_ago(1.0, NOW),
        age_hours=1.0,
        price_amount=1.0,
        price_currency="chaos",
        has_buyout_fee=True,
        corrupted=True,
        socket_count=1,
        quality=20,
        ilvl=84,
        granted_skill_level=19,
        mod_values={
            "explicit.stat_2653175601": 29.0,
            "explicit.stat_1548338404": 35.0,
            "explicit.stat_586295982": 42.0,
            "explicit.stat_2891184298": 9.0,
        },
        mod_bounds={
            "explicit.stat_2653175601": (23.0, 31.0),
            "explicit.stat_1548338404": (23.0, 31.0),
            "explicit.stat_586295982": (43.0, 53.0),
            "explicit.stat_2891184298": (7.0, 13.0),
        },
        explicit_stat_hashes=[
            "explicit.stat_2653175601",
            "explicit.stat_1548338404",
            "explicit.stat_586295982",
            "explicit.stat_2891184298",
        ],
    )

    scorer = FloorScorer(models_dir=tmp_path)
    cfg = WatchlistConfig()
    diag = scorer.train("corr_mirage", dataset, cfg, instant_buyout_only=True)
    # Corrupted regime buckets and roll-count features must be tracked
    extras = diag.feature_schema.get("extra_feature_keys", [])
    assert "corrupted_over_rolls" in extras
    assert "corrupted_under_rolls" in extras

    # Soft fallback must prevent the lone 36,060 ex listing from setting the Pareto floor
    pareto = find_pareto_floor(cand, dataset, now=NOW)
    assert pareto["pareto_floor_exalt"] is not None
    assert pareto["pareto_floor_exalt"] < 36060.0
    assert pareto["pareto_soft"] is True

    hit = scorer.score("corr_mirage", cand, 14.46, "1 chaos", "ok", cfg, dataset)
    assert hit.pareto_floor_exalt is not None and hit.pareto_floor_exalt < 36060.0
    assert hit.tier <= 1  # Zero bogus Tier 2/3 Jackpot!

    # Without Pareto anchor, high bucket_sigma (>= 1.5) + low snr_sigma (< 1.0) suppresses to Tier 0
    hit_unanchored = scorer.score("corr_mirage", cand, 14.46, "1 chaos", "ok", cfg, [])
    if (
        hit_unanchored.bucket_sigma is not None
        and hit_unanchored.bucket_sigma >= 1.5
        and hit_unanchored.snr_sigma is not None
        and hit_unanchored.snr_sigma < 1.0
    ):
        assert hit_unanchored.tier == 0


def test_enchant_summary_rune_labels_unid_cap_and_stale_dampening(tmp_path: Path) -> None:
    extractor = PoE2FeatureExtractor()
    entry = {
        "id": "enc_rune_01",
        "listing": {
            "method": "psapi",
            "indexed": _iso_hours_ago(2.0),
            "price": {"type": "~b/o", "amount": 100, "currency": "exalted"},
            "fee": 12000,
        },
        "item": {
            "name": "Liminal Coil",
            "baseType": "Twisted Wand",
            "rarity": "Unique",
            "ilvl": 84,
            "identified": True,
            "corrupted": True,
            "sockets": [{"group": 0, "type": "rune"}],
            "properties": [{"name": "[Quality]", "values": [["+20%", 1]]}],
            "grantedSkills": [{"name": "Grants Skill", "values": [["Level 19 Coiling Bolts", 25]]}],
            "explicitMods": [
                {"description": "Spell Hits [Gain] 31% of Damage as Extra [Chaos] Damage per [Curse] on target", "domain": "explicit", "hash": "stat.explicit.stat_2653175601", "mods": [{"magnitudes": [{"min": "23", "max": "31"}]}]},
            ],
            "enchantMods": [
                {"description": "24% increased [Freeze|Freeze] Buildup", "domain": "enchant", "hash": "stat.enchant.stat_473429811", "mods": [{"magnitudes": [{"min": "20", "max": "30"}]}]},
            ],
            "runeMods": [
                {"description": "50% increased [Spell] Damage", "domain": "rune", "hash": "stat.rune.stat_2974417149"},
                {"description": "[ShamanOnlyMods|Bonded]: 15% increased [Immobilised|Immobilisation] Buildup", "domain": "rune", "hash": "stat.rune.stat_1112792773"},
            ],
            "extended": {
                "hashes": {
                    "explicit": [["explicit.stat_2653175601", [0]]],
                    "enchant": [["enchant.stat_473429811", [0]]],
                    "rune": [["rune.stat_2974417149", None], ["rune.stat_1112792773", None]],
                }
            },
        },
    }
    ext = extractor.extract(entry)
    assert ext.rune_mod_labels == [
        "50% increased Spell Damage",
        "Bonded: 15% increased Immobilisation Buildup",
    ]
    roll_pct, summaries = compute_roll_percentiles(ext, [])
    # Explicit mod alone gives 1/9 = 11.11% (enchant does NOT alter roll_top_pct)
    assert roll_pct == pytest.approx(100.0 / 9.0, rel=1e-3)
    enc_items = [s for s in summaries if s.label.startswith("[Enchant]")]
    assert len(enc_items) == 1
    assert enc_items[0].value == 24.0
    assert enc_items[0].range == [20.0, 30.0]

    # Unidentified safety cap: tier == 0 and deal_score is None even against huge Pareto floor
    scorer = FloorScorer(models_dir=tmp_path)
    cfg = WatchlistConfig()
    unid_pool = [
        _make_listing_row(
            ExtractedItem(
                listing_id=f"u_{i}",
                item_name="Twisted Wand",
                base_type="Twisted Wand",
                rarity="unique",
                indexed_at=_iso_hours_ago(1.0),
                age_hours=1.0,
                has_buyout_fee=True,
                identified=False,
                granted_skill_level=19,
            ),
            price_exalt=360.0,
        )
        for i in range(4)
    ]
    unid_cand = ExtractedItem(
        listing_id="u_cand",
        item_name="Twisted Wand",
        base_type="Twisted Wand",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.5),
        age_hours=0.5,
        has_buyout_fee=True,
        identified=False,
        granted_skill_level=19,
    )
    hit_unid = scorer.score("unid_cap", unid_cand, 8.0, "8 exalted", "ok", cfg, unid_pool)
    assert hit_unid.tier == 0
    assert hit_unid.deal_score is None
    assert hit_unid.identified is False
    assert hit_unid.listing_age_hours is not None and hit_unid.listing_age_hours < 2.0

    # Stale-listing deal_score dampening (>24h old < fresh deal_score)
    comp_pool = [
        _make_listing_row(
            ExtractedItem(
                listing_id=f"c_{i}",
                item_name="Liminal Coil",
                base_type="Twisted Wand",
                rarity="unique",
                indexed_at=_iso_hours_ago(5.0),
                age_hours=5.0,
                has_buyout_fee=True,
                granted_skill_level=19,
                mod_values={"explicit.stat_2653175601": 31.0},
                mod_bounds={"explicit.stat_2653175601": (23.0, 31.0)},
                explicit_stat_hashes=["explicit.stat_2653175601"],
            ),
            price_exalt=200.0,
        )
        for i in range(4)
    ]
    fresh_cand = ext.model_copy(update={"listing_id": "fresh", "corrupted": False, "socket_count": 0, "enchant_hashes": [], "indexed_at": _iso_hours_ago(1.0), "age_hours": 1.0})
    stale_cand = fresh_cand.model_copy(update={"listing_id": "stale", "indexed_at": _iso_hours_ago(96.0), "age_hours": 96.0})
    hit_fresh = scorer.score("damp_test", fresh_cand, 100.0, "100 exalted", "ok", cfg, comp_pool)
    hit_stale = scorer.score("damp_test", stale_cand, 100.0, "100 exalted", "ok", cfg, comp_pool)
    assert hit_fresh.deal_score is not None and hit_stale.deal_score is not None
    assert hit_stale.deal_score < hit_fresh.deal_score


def test_build_direct_trade_url_both_domains() -> None:
    import base64
    import gzip
    from urllib.parse import unquote

    # pathofexile.com -> /trade2/search/poe2/
    u1 = build_direct_trade_url(
        "https://www.pathofexile.com/trade2/search/poe2/Conquerors%20of%20Wraeclast/abc123",
        "Conquerors of Wraeclast",
        "Liminal Coil",
        "Twisted Wand",
        identified=True,
        account_name="ExampleTrader",
    )
    assert u1 is not None
    assert u1.startswith("https://www.pathofexile.com/trade2/search/poe2/Conquerors%20of%20Wraeclast/H4sI")
    b64_1 = u1.rsplit("/", 1)[1]
    q1 = json.loads(gzip.decompress(base64.urlsafe_b64decode(b64_1)).decode("utf-8"))
    assert q1["status"] == {"option": "securable"}
    assert q1["name"] == "Liminal Coil"
    assert q1["type"] == "Twisted Wand"
    assert q1["filters"]["trade_filters"]["filters"]["account"]["input"] == "ExampleTrader"

    # pathofexile2.com -> /trade/search/poe2/, unidentified omits name
    u2 = build_direct_trade_url(
        "https://pathofexile2.com/trade/search/poe2/Conquerors%20of%20Wraeclast/H4sIAAA",
        None,
        "Unidentified Twisted Wand",
        "Twisted Wand",
        identified=False,
        account_name="  AnonSeller  ",
    )
    assert u2 is not None
    assert u2.startswith("https://pathofexile2.com/trade/search/poe2/Conquerors%20of%20Wraeclast/H4sI")
    b64_2 = u2.rsplit("/", 1)[1]
    q2 = json.loads(gzip.decompress(base64.urlsafe_b64decode(b64_2)).decode("utf-8"))
    assert "name" not in q2
    assert q2["type"] == "Twisted Wand"
    assert q2["filters"]["trade_filters"]["filters"]["account"]["input"] == "AnonSeller"

    # Foreign host falls back to www.pathofexile.com; empty league or item returns None
    u3 = build_direct_trade_url("https://evil.example.com/foo", "Standard", "Alpha's Howl", "Plumed Cap")
    assert u3 is not None and u3.startswith("https://www.pathofexile.com/trade2/search/poe2/Standard/")
    assert unquote(u3).count("/Standard/") == 1
    assert build_direct_trade_url(None, "", "Alpha's Howl", "Plumed Cap") is None
    assert build_direct_trade_url("https://pathofexile2.com/trade/search/poe2/Standard/abc", "Standard", "", "") is None


def test_build_direct_trade_url_exact_filters_and_broad_seller_url() -> None:
    import base64
    import gzip

    def _decode(url: str) -> dict[str, Any]:
        b64 = url.rsplit("/", 1)[1]
        return json.loads(gzip.decompress(base64.urlsafe_b64decode(b64)).decode("utf-8"))

    mod_values = {
        "stat.explicit.stat_2653175601": 29.0,
        "explicit.stat_1548338404": 12.5,
        "explicit.stat_bad_nan": float("nan"),
        "explicit.stat_bad_inf": float("inf"),
        "enchant.stat_999999": 25.0,
        "explicit.stat_3": 3.0,
        "explicit.stat_4": 4.0,
        "explicit.stat_5": 5.0,
        "explicit.stat_6": 6.0,
        "explicit.stat_7": 7.0,
    }
    ordered_hashes = [
        "stat.explicit.stat_2653175601",
        "explicit.stat_1548338404",
        "explicit.stat_bad_nan",
        "explicit.stat_bad_inf",
        "enchant.stat_999999",
        "explicit.stat_3",
        "explicit.stat_4",
        "explicit.stat_5",
        "explicit.stat_6",
        "explicit.stat_7",
    ]

    exact_url = build_direct_trade_url(
        "https://pathofexile2.com/trade/search/poe2/Conquerors%20of%20Wraeclast/abc",
        "Conquerors of Wraeclast",
        "Liminal Coil",
        "Twisted Wand",
        identified=True,
        account_name="ExileSeller#1234",
        price_amount=4.0,
        price_currency="Divine",
        fee_gold=25573,
        ilvl=84,
        quality=20,
        corrupted=True,
        socket_count=1,
        mod_values=mod_values,
        explicit_stat_hashes=ordered_hashes,
    )
    assert exact_url is not None
    q = _decode(exact_url)
    assert q["status"] == {"option": "securable"}
    assert q["name"] == "Liminal Coil"
    assert q["type"] == "Twisted Wand"

    # Stats: max 6 explicit.stat_* filters, stripped leading "stat.", integer exact vs float +/- 0.5
    assert len(q["stats"]) == 1 and q["stats"][0]["type"] == "and"
    sf = q["stats"][0]["filters"]
    assert len(sf) == 6
    assert [f["id"] for f in sf] == [
        "explicit.stat_2653175601",
        "explicit.stat_1548338404",
        "explicit.stat_3",
        "explicit.stat_4",
        "explicit.stat_5",
        "explicit.stat_6",
    ]
    assert sf[0] == {"id": "explicit.stat_2653175601", "value": {"min": 29, "max": 29}, "disabled": False}
    assert isinstance(sf[0]["value"]["min"], int)
    assert sf[1] == {"id": "explicit.stat_1548338404", "value": {"min": 12.0, "max": 13.0}, "disabled": False}

    # Narrowing filters
    f = q["filters"]
    assert f["trade_filters"]["filters"]["account"] == {"input": "ExileSeller#1234"}
    assert f["trade_filters"]["filters"]["price"] == {"option": "divine", "min": 4, "max": 4}
    assert isinstance(f["trade_filters"]["filters"]["price"]["min"], int)
    assert f["trade_filters"]["filters"]["fee"] == {"min": 25573, "max": 25573}
    assert f["type_filters"]["filters"]["ilvl"] == {"min": 84, "max": 84}
    assert f["type_filters"]["filters"]["quality"] == {"min": 20, "max": 20}
    assert f["misc_filters"]["filters"]["corrupted"] == {"option": "true"}
    assert f["misc_filters"]["filters"]["identified"] == {"option": "true"}
    assert f["equipment_filters"]["filters"]["total_augment_sockets"] == {"min": 1, "max": 1}

    # Invalid currency slug skipped, socket_count=0 kept when account/fee present, unidentified omits stats
    unid_url = build_direct_trade_url(
        "https://www.pathofexile.com/trade2/search/poe2/Standard/abc",
        "Standard",
        "Unidentified Twisted Wand",
        "Twisted Wand",
        identified=False,
        account_name="Buyer#9999",
        price_amount=1.5,
        price_currency="bad currency!",
        socket_count=0,
        corrupted=False,
        mod_values={"explicit.stat_1": 10.0},
    )
    assert unid_url is not None
    qu = _decode(unid_url)
    assert qu["stats"] == [{"type": "and", "filters": []}]
    assert "name" not in qu
    assert "price" not in qu["filters"]["trade_filters"]["filters"]
    assert qu["filters"]["misc_filters"]["filters"]["corrupted"] == {"option": "false"}
    assert qu["filters"]["misc_filters"]["filters"]["identified"] == {"option": "false"}
    assert qu["filters"]["equipment_filters"]["filters"]["total_augment_sockets"] == {"min": 0, "max": 0}

    # Broad seller URL keeps only status, name, type, empty stats, and account.input
    broad_url = build_broad_seller_url(
        "https://pathofexile2.com/trade/search/poe2/Conquerors%20of%20Wraeclast/abc",
        "Conquerors of Wraeclast",
        "Liminal Coil",
        "Twisted Wand",
        identified=True,
        account_name="ExileSeller#1234",
    )
    assert broad_url is not None
    qb = _decode(broad_url)
    assert qb == {
        "status": {"option": "securable"},
        "name": "Liminal Coil",
        "type": "Twisted Wand",
        "stats": [{"type": "and", "filters": []}],
        "filters": {"trade_filters": {"filters": {"account": {"input": "ExileSeller#1234"}}}},
    }


def test_sockets_classifies_innate_gem_and_rune() -> None:
    item = {
        "sockets": [{"group": 0, "type": "rune"}, {"group": 1, "type": "rune"}],
        "grantedSkills": [
            {
                "name": "Grants Skill",
                "values": [["Level 19 Coiling Bolts", 25]],
                "domain": "skill",
                "hash": "stat.skill.coiling_bolts",
            }
        ],
        "socketedItems": [
            {
                "frameType": 5,
                "frameTypeId": "Currency",
                "name": "",
                "typeLine": "Perfect Iron Rune",
                "baseType": "Perfect Iron Rune",
                "properties": [{"name": "[Rune|Rune]", "values": []}],
                "socket": 0,
            },
            {
                "frameType": 4,
                "frameTypeId": "Gem",
                "support": False,
                "gemSockets": ["W", "W", "W", "W"],
                "sockets": [{"group": 0, "type": "gem"}],
                "name": "",
                "typeLine": "Coiling Bolts",
                "baseType": "Coiling Bolts",
                "properties": [{"name": "Level", "values": [["19", 0]]}],
            },
            {
                "frameType": 4,
                "frameTypeId": "Gem",
                "support": False,
                "gemSockets": ["B", "B"],
                "name": "",
                "typeLine": "Spark",
                "baseType": "Spark",
                "properties": [{"name": "Level", "values": [["20", 0]]}],
            },
        ],
        "runeMods": [
            {"description": "20% increased [Physical] Damage", "hash": "stat.rune.stat_1509134228"}
        ],
    }
    info = extract_socket_info(item, {"skill": [["skill.coiling_bolts", None]]})
    assert info["socket_count"] == 2
    assert info["socketed_rune_count"] == 1
    assert info["filled_socket_count"] == 1
    assert info["empty_socket_count"] == 1
    assert info["socketed_rune_names"] == ["Perfect Iron Rune"]
    assert info["rune_mod_hashes"] == ["rune.stat_1509134228"]
    assert info["rune_mod_labels"] == ["20% increased Physical Damage"]
    assert len(info["socketed_gem_details"]) == 2
    by_name = {g["name"]: g for g in info["socketed_gem_details"]}
    assert by_name["Coiling Bolts"]["is_innate"] is True
    assert by_name["Coiling Bolts"]["kind"] == "innate_skill"
    assert by_name["Coiling Bolts"]["level"] == 19
    assert by_name["Spark"]["is_innate"] is False
    assert by_name["Spark"]["kind"] == "socketed_gem"
    assert by_name["Spark"]["level"] == 20

    # Real fixture verification: real_lc_10_sock1_rune has innate Coiling Bolts + filled rune socket
    entries = _load_fixture("liminal_coil_real_poe2_fetch.json")
    real_rune = next(e["item"] for e in entries if e["id"] == "real_lc_10_sock1_rune")
    r_info = extract_socket_info(real_rune, real_rune.get("extended", {}).get("hashes"))
    assert r_info["socket_count"] == 1
    assert r_info["filled_socket_count"] == 1
    assert r_info["empty_socket_count"] == 0
    assert r_info["socketed_rune_names"] == ["Hedgewitch Assandra's Rune of Wisdom"]
    assert len(r_info["socketed_gem_details"]) == 1
    assert r_info["socketed_gem_details"][0]["name"] == "Coiling Bolts"
    assert r_info["socketed_gem_details"][0]["is_innate"] is True
    assert r_info["socketed_gem_details"][0]["kind"] == "innate_skill"

