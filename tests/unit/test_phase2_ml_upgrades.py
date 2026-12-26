"""Unit tests for Phase 2 ML upgrades: empirical-Bayes shrinkage, cliff attenuation, and variant splitting."""

from __future__ import annotations

import math
import random
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from app.ml.hierarchy import (
    _HIER_SHRINK_M_Q20,
    _HIER_SHRINK_M_Q50,
    _HIER_SHRINK_M_SIGMA,
    _bucket_hierarchy,
    _fit_hierarchical_baselines,
    _fit_hierarchical_sigmas,
    estimate_pool_shrinkage,
)
from app.ml.pareto import find_pareto_floor
from app.ml.quantile_model import predict_model_details, train_quantile_model
from app.ml.variants import (
    attach_variant_to_rows,
    discover_mutually_exclusive_variants,
    extract_variant_tag,
)
from app.schemas import ExtractedItem

NOW = datetime(2026, 12, 26, 19, 0, 0, tzinfo=timezone.utc)
NOW_ISO = "2026-12-26T18:00:00Z"


def _make_rite_row(
    lid: str,
    spirit_hash: str,
    spirit_label: str,
    price_exalt: float,
    *,
    duration_val: float = 15.0,
    corrupted: bool = False,
    acct: str | None = None,
) -> dict[str, Any]:
    shared_h = "explicit.stat_duration"
    return {
        "listing_id": lid,
        "indexed_at": NOW_ISO,
        "price_exalt": price_exalt,
        "fx_status": "ok",
        "has_buyout_fee": True,
        "features": {
            "listing_id": lid,
            "indexed_at": NOW_ISO,
            "age_hours": 1.0,
            "identified": True,
            "has_buyout_fee": True,
            "corrupted": corrupted,
            "socket_count": 0,
            "granted_skill_level": 0,
            "enchant_hashes": [],
            "account_name": acct or f"seller_{lid}",
            "explicit_stat_hashes": [shared_h, spirit_hash],
            "mod_values": {shared_h: duration_val, spirit_hash: 1.0},
            "mod_bounds": {shared_h: [10.0, 20.0], spirit_hash: [1.0, 1.0]},
            "mod_labels": {shared_h: "#% increased Duration", spirit_hash: spirit_label},
        },
    }


def _make_clean_row_from_listing(row: dict[str, Any]) -> tuple[dict[str, Any], float, float, str, list[str], bool, str | None]:
    feats = row["features"]
    corr = bool(feats.get("corrupted", False))
    chain = _bucket_hierarchy(0, 0, corr, "none")
    return (feats, float(row["price_exalt"]), 1.0, chain[0], chain, False, feats.get("account_name"))


def test_estimate_pool_shrinkage_high_icc_vs_k_lt_3_fallback() -> None:
    rng = random.Random(42)
    hier_lists: list[list[str]] = []
    ys: list[float] = []
    # 4 well-separated buckets with tight within-bucket noise (high ICC)
    for b_idx, base_price in enumerate((100.0, 400.0, 1600.0, 6400.0)):
        for _ in range(12):
            hier_lists.append([f"b{b_idx}", "__global__"])
            ys.append(math.log(base_price) + rng.gauss(0.0, 0.08))

    m_q50, m_q20, m_sigma = estimate_pool_shrinkage(hier_lists, np.asarray(ys, dtype=np.float64))
    assert m_q50 < 2.0
    assert m_q20 < 2.5
    assert 3.0 <= m_sigma <= 12.0

    # K < 3 falls back to defaults (5.0, 8.0, 10.0)
    small_h = [["b0", "__global__"]] * 5 + [["b1", "__global__"]] * 5
    small_y = np.asarray([math.log(100.0)] * 5 + [math.log(500.0)] * 5, dtype=np.float64)
    assert estimate_pool_shrinkage(small_h, small_y) == (
        _HIER_SHRINK_M_Q50,
        _HIER_SHRINK_M_Q20,
        _HIER_SHRINK_M_SIGMA,
    )
    assert (_HIER_SHRINK_M_Q50, _HIER_SHRINK_M_Q20, _HIER_SHRINK_M_SIGMA) == (5.0, 8.0, 10.0)

    # Flat/zero between-bucket variance (tau2 <= 1e-6) also falls back cleanly
    flat_h = [["b0", "__global__"]] * 4 + [["b1", "__global__"]] * 4 + [["b2", "__global__"]] * 4
    flat_y = np.asarray([math.log(100.0)] * 12, dtype=np.float64)
    assert estimate_pool_shrinkage(flat_h, flat_y) == (5.0, 8.0, 10.0)


def test_thin_bucket_cliff_attenuation_at_n_eff_3() -> None:
    hier_lists: list[list[str]] = []
    ys: list[float] = []
    # Dominant parent at ~100 ex (n=30)
    for i in range(30):
        hier_lists.append(["parent_leaf", "root_group", "__global__"])
        ys.append(math.log(95.0 + (i % 10)))
    # Thin bucket (n_eff == 3) at ~1000 ex -> huge >2σ cliff vs parent
    for i in range(3):
        hier_lists.append(["cliff_leaf", "root_group", "__global__"])
        ys.append(math.log(980.0 + i * 20.0))
    # Thin bucket (n_eff == 3) near parent (~130 ex, <2σ difference)
    for i in range(3):
        hier_lists.append(["near_leaf", "root_group", "__global__"])
        ys.append(math.log(128.0 + i * 2.0))

    # Compare cliff attenuation (m=None, explicit pool m_q20=8.0, m_q50=5.0) vs disabled (m=5.0).
    y_arr = np.asarray(ys, dtype=np.float64)
    _, _, h20_adapt, h50_adapt = _fit_hierarchical_baselines(hier_lists, y_arr)
    _, _, h20_cliff, h50_cliff = _fit_hierarchical_baselines(hier_lists, y_arr, m_q20=8.0, m_q50=5.0)
    _, _, h20_no_att, h50_no_att = _fit_hierarchical_baselines(hier_lists, y_arr, m=5.0)

    # At n_eff=3 with >2σ cliff, m_eff floors at 0.5 -> w = 3 / 3.5 = 0.857 -> ~720 ex (vs ~237 ex at m=5.0).
    assert math.exp(h50_cliff["cliff_leaf"]) > 700.0
    assert math.exp(h20_cliff["cliff_leaf"]) > 680.0
    assert math.exp(h50_cliff["cliff_leaf"]) > 2.5 * math.exp(h50_no_att["cliff_leaf"])
    assert math.exp(h20_cliff["cliff_leaf"]) > 2.5 * math.exp(h20_no_att["cliff_leaf"])
    assert math.exp(h50_adapt["cliff_leaf"]) > 700.0
    assert math.exp(h20_adapt["cliff_leaf"]) > 680.0

    # Near bucket (z < 2σ) keeps full fixed shrinkage (m_q50=5.0) without cliff attenuation.
    assert math.exp(h50_cliff["near_leaf"]) < 115.0
    assert math.exp(h50_adapt["near_leaf"]) < 135.0


def test_fit_hierarchical_sigmas_accepts_optional_m() -> None:
    hier_lists = [["b0", "__global__"]] * 6 + [["b1", "__global__"]] * 6
    abs_res = np.asarray([0.05] * 6 + [0.40] * 6, dtype=np.float64)
    sig_default = _fit_hierarchical_sigmas(hier_lists, abs_res, 0.25)
    sig_explicit = _fit_hierarchical_sigmas(hier_lists, abs_res, 0.25, m=_HIER_SHRINK_M_SIGMA)
    sig_tight = _fit_hierarchical_sigmas(hier_lists, abs_res, 0.25, m=3.0)
    assert sig_default["b0"] == pytest.approx(sig_explicit["b0"])
    # Smaller m trusts bucket-level dispersion more strongly
    assert sig_tight["b0"] < sig_default["b0"]
    assert sig_tight["b1"] > sig_default["b1"]


def test_bucket_hierarchy_with_and_without_variant_tag() -> None:
    clean = _bucket_hierarchy(0, 0, False, "none")
    assert clean == [
        "skill0|sock0|corr0|enc:none",
        "skill0|sock0|corr*|enc:none",
        "skill0|sock0|corr*|enc:*",
        "skill0|sock*",
        "__global__",
    ]
    clean_var = _bucket_hierarchy(0, 0, False, "none", variant_tag="explicit.stat_stag")
    assert clean_var[0] == "skill0|sock0|corr0|enc:none|var:explicit.stat_stag"
    assert clean_var[1:] == clean

    corr_var = _bucket_hierarchy(0, 0, True, "none", vaal_regime="over", variant_tag="explicit.stat_stag")
    assert corr_var[0] == "skill0|sock0|corr0|enc:none".replace("corr0", "corr1") + "|vaal:over|var:explicit.stat_stag"
    assert corr_var[1] == "skill0|sock0|corr1|enc:none|vaal:over"


def test_discover_mutually_exclusive_variants_rite_vs_threaded_light() -> None:
    spirits = [
        ("explicit.stat_stag", "Possessed by Spirit of the Stag"),
        ("explicit.stat_serpent", "Possessed by Spirit of the Serpent"),
        ("explicit.stat_owl", "Possessed by Spirit of the Owl"),
        ("explicit.stat_bear", "Possessed by Spirit of the Bear"),
    ]
    rite_rows = []
    for i in range(40):
        sh, sl = spirits[i % 4]
        rite_rows.append(_make_clean_row_from_listing(_make_rite_row(f"r_{i}", sh, sl, 50000.0)))

    v_hashes, v_labels = discover_mutually_exclusive_variants(rite_rows)
    assert v_hashes == sorted(h for h, _ in spirits)
    assert v_labels["explicit.stat_stag"] == "Possessed by Spirit of the Stag"
    assert extract_variant_tag(rite_rows[0][0], v_hashes) == "explicit.stat_stag"
    assert extract_variant_tag({"explicit_stat_hashes": ["explicit.stat_unknown"]}, v_hashes) == "other"
    assert extract_variant_tag(rite_rows[0][0], []) is None

    # attach_variant_to_rows prepends |var:<tag> and is idempotent
    attached = attach_variant_to_rows(rite_rows, v_hashes)
    assert attached[0][3] == "skill0|sock0|corr0|enc:none|var:explicit.stat_stag"
    assert attached[0][4][1] == "skill0|sock0|corr0|enc:none"
    assert attach_variant_to_rows(attached, v_hashes)[0][3] == attached[0][3]

    # Threaded Light-style co-occurring mods must NOT trigger variant discovery
    co_rows = []
    for i in range(40):
        feats = {
            "explicit_stat_hashes": ["explicit.stat_es", "explicit.stat_mana", "explicit.stat_light", "explicit.stat_sps"],
            "mod_values": {
                "explicit.stat_es": 60.0 + (i % 10),
                "explicit.stat_mana": 35.0 + (i % 5),
                "explicit.stat_light": 20.0,
                "explicit.stat_sps": 10.0 + (i % 3),
            },
        }
        co_rows.append((feats, 100.0 + i, 1.0, "skill0|sock1|corr0|enc:none", ["skill0|sock1|corr0|enc:none", "__global__"], False, f"s_{i}"))
    assert discover_mutually_exclusive_variants(co_rows) == ([], {})

    # Too few rows (< 20) must return empty
    assert discover_mutually_exclusive_variants(rite_rows[:12]) == ([], {})


def test_end_to_end_variant_training_prediction_and_pareto_isolation(tmp_path: Path) -> None:
    rng = random.Random(123)
    spirits = [
        ("explicit.stat_stag", "Possessed by Spirit of the Stag", 90000.0),
        ("explicit.stat_serpent", "Possessed by Spirit of the Serpent", 55000.0),
        ("explicit.stat_owl", "Possessed by Spirit of the Owl", 70000.0),
        ("explicit.stat_bear", "Possessed by Spirit of the Bear", 62000.0),
    ]
    rows: list[dict[str, Any]] = []
    for i in range(80):
        sh, sl, base_p = spirits[i % 4]
        dur = float(10 + (i % 11))
        price = base_p * (1.0 + rng.uniform(-0.04, 0.04))
        rows.append(_make_rite_row(f"rite_{i}", sh, sl, price, duration_val=dur))

    diag, bundle = train_quantile_model("rite_of_passage", rows, models_dir=tmp_path, now=NOW)
    assert diag.mode == "dual"
    assert bundle is not None
    assert bundle["variant_hashes"] == sorted(s[0] for s in spirits)
    assert "variant_labels" in bundle
    assert "pool_m_sigma" in bundle
    assert diag.oof_sigma is not None and diag.oof_sigma < 0.12

    def _cand(lid: str, spirit_hash: str, dur: float = 15.0) -> ExtractedItem:
        return ExtractedItem(
            listing_id=lid,
            item_name="Rite of Passage",
            base_type="Golden Charm",
            rarity="unique",
            indexed_at=NOW_ISO,
            age_hours=0.1,
            has_buyout_fee=True,
            corrupted=False,
            socket_count=0,
            explicit_stat_hashes=["explicit.stat_duration", spirit_hash],
            mod_values={"explicit.stat_duration": dur, spirit_hash: 1.0},
            mod_bounds={"explicit.stat_duration": (10.0, 20.0), spirit_hash: (1.0, 1.0)},
        )

    stag_q20, stag_q50, stag_sig = predict_model_details(bundle, _cand("c_stag", "explicit.stat_stag"))
    serp_q20, serp_q50, serp_sig = predict_model_details(bundle, _cand("c_serp", "explicit.stat_serpent"))

    assert stag_q50 == pytest.approx(90000.0, rel=0.10)
    assert serp_q50 == pytest.approx(55000.0, rel=0.10)
    assert stag_q20 > serp_q50 * 1.3
    assert stag_sig < 0.12 and serp_sig < 0.12

    # Pareto must never mix Serpent listings into Stag candidate's comparables
    stag_res = find_pareto_floor(_cand("p_stag", "explicit.stat_stag", dur=15.0), rows, now=NOW)
    assert stag_res["pareto_floor_exalt"] is not None
    assert stag_res["pareto_floor_exalt"] > 80000.0
    comp_map = {r["listing_id"]: r for r in rows}
    assert all(
        "explicit.stat_stag" in comp_map[cid]["features"]["explicit_stat_hashes"]
        for cid in stag_res["comparable_ids"]
    )
