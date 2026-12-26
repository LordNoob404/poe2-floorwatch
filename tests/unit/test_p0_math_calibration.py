"""Focused unit tests for P0 ML, Math, Calibration & Scoring fixes."""

from __future__ import annotations

import json
import math
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.features.corruption import classify_corrupted_rolls
from app.features.percentiles import (
    _exact_discrete_tail_pct,
    compute_roll_percentiles,
    compute_weighted_roll_percentile,
)
from app.ml.features_matrix import _candidate_to_vector, compute_feature_schema_and_weights
from app.ml.hierarchy import (
    _HIER_SHRINK_M,
    _HIER_SHRINK_M_Q20,
    _HIER_SHRINK_M_Q50,
    _HIER_SHRINK_M_SIGMA,
    _MIN_SIGMA,
    _bucket_hierarchy,
    _fit_hierarchical_baselines,
    _fit_hierarchical_sigmas,
    weighted_mad_sigma,
    weighted_median,
    weighted_pinball_loss,
    weighted_quantile,
)
from app.ml.pareto import find_pareto_floor
from app.ml.pareto_parse import _effective_price, parse_listing_for_pareto
from app.ml.quantile_model import (
    _filter_clean_rows_with_weights,
    predict_model_details,
    train_quantile_model,
)
from app.ml.scorer import FloorScorer
from app.schemas import ExtractedItem, WatchlistConfig

NOW = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)


def _iso_hours_ago(hours: float, ref: datetime = NOW) -> str:
    return (ref - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def _row(
    item: ExtractedItem,
    price_exalt: float,
    *,
    socketed_value_exalt: float | None = None,
    net_price_exalt: float | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "listing_id": item.listing_id,
        "indexed_at": item.indexed_at,
        "price_amount": item.price_amount,
        "price_currency": item.price_currency,
        "price_exalt": price_exalt,
        "fx_status": "ok",
        "has_buyout_fee": item.has_buyout_fee,
        "features_json": item.model_dump_json(),
    }
    if socketed_value_exalt is not None:
        out["socketed_value_exalt"] = socketed_value_exalt
    if net_price_exalt is not None:
        out["net_price_exalt"] = net_price_exalt
    return out


# ---------------------------------------------------------------------------
# 1. Hierarchy & weighted CV helpers
# ---------------------------------------------------------------------------


def test_hierarchy_constants_and_split_shrinkage() -> None:
    assert _HIER_SHRINK_M == 5.0
    assert _HIER_SHRINK_M_Q50 == 5.0
    assert _HIER_SHRINK_M_Q20 == 8.0
    assert _HIER_SHRINK_M_SIGMA == 10.0

    # Global base has 20 rows around log-price 1.0; small child bucket has 4 rows at 2.0 (z=4.0 cliff).
    hier_lists = [["p", "__global__"] for _ in range(20)] + [["c", "p", "__global__"] for _ in range(4)]
    y = np.asarray([1.0] * 20 + [2.0] * 4, dtype=np.float64)

    g20, g50, h20, h50 = _fit_hierarchical_baselines(hier_lists, y)
    assert g20 == pytest.approx(1.0)
    assert g50 == pytest.approx(1.0)
    # Phase 2 thin-bucket cliff attenuation (n_eff >= 3, z > 2) preserves the 4-sigma structural cliff.
    assert h20["c"] > 1.8
    assert h50["c"] > 1.8

    # Non-cliff tiny child (n=2, z < 2): data-driven EB still shrinks q20 harder than q50.
    hier_small = [["p", "__global__"] for _ in range(20)] + [["c", "p", "__global__"] for _ in range(2)]
    y_small = np.asarray([1.0] * 20 + [1.3] * 2, dtype=np.float64)
    _, _, hs20, hs50 = _fit_hierarchical_baselines(hier_small, y_small)
    assert 1.0 < hs20["c"] < hs50["c"] < 1.3

    # Explicit m overrides both defaults and disables cliff attenuation; explicit m_q20/m_q50 override m.
    _, _, hm20, hm50 = _fit_hierarchical_baselines(hier_lists, y, m=4.0)
    assert hm20["c"] == pytest.approx(0.5 * 2.0 + 0.5 * hm20["p"], abs=1e-6)
    assert hm50["c"] == pytest.approx(0.5 * 2.0 + 0.5 * hm50["p"], abs=1e-6)

    _, _, ho20, ho50 = _fit_hierarchical_baselines(hier_lists, y, m=4.0, m_q20=12.0, m_q50=1.0)
    assert ho20["c"] == pytest.approx((4.0 / 16.0) * 2.0 + (12.0 / 16.0) * ho20["p"], abs=1e-6)
    assert ho50["c"] == pytest.approx((4.0 / 5.0) * 2.0 + (1.0 / 5.0) * ho50["p"], abs=1e-6)

    # _fit_hierarchical_sigmas defaults to m = 10.0.
    abs_res = np.asarray([0.1] * 20 + [1.0] * 4, dtype=np.float64)
    hs = _fit_hierarchical_sigmas(hier_lists, abs_res, global_oof_sigma=0.14826)
    expected_parent = hs["p"]
    expected_child_raw = 1.4826 * 1.0
    assert hs["c"] == pytest.approx((4.0 / 14.0) * expected_child_raw + (10.0 / 14.0) * expected_parent, abs=1e-6)


def test_weighted_cv_helpers_and_fallbacks() -> None:
    vals = np.array([1.0, 2.0, 100.0])
    # Equal weights -> median == 2.0; heavy weight on 100 -> continuous midpoint quantile shifts sharply toward 100.
    assert weighted_median(vals, np.array([1.0, 1.0, 1.0])) == pytest.approx(2.0)
    assert weighted_median(vals, np.array([1.0, 1.0, 10.0])) == pytest.approx(
        2.0 + (0.5 - 1.5 / 12.0) / (7.0 / 12.0 - 1.5 / 12.0) * 98.0
    )
    assert weighted_median(vals, np.array([1.0, 1.0, 1000.0])) > 99.0
    assert weighted_quantile(vals, np.array([10.0, 1.0, 1.0]), 0.2) == pytest.approx(1.0)

    # Zero / empty / None weights fall back cleanly to unweighted.
    assert weighted_quantile(vals, np.zeros(3), 0.5) == pytest.approx(float(np.quantile(vals, 0.5)))
    assert weighted_quantile(vals, None, 0.5) == pytest.approx(float(np.quantile(vals, 0.5)))
    assert weighted_quantile(vals, [], 0.5) == pytest.approx(float(np.quantile(vals, 0.5)))
    assert weighted_quantile([], [], 0.5) == 0.0

    # Weighted pinball loss.
    yt = np.array([10.0, 20.0])
    yp = np.array([5.0, 25.0])  # diffs: +5 (loss 0.2*5=1.0), -5 (loss -0.8*-5=4.0)
    assert weighted_pinball_loss(yt, yp, None, quantile=0.20) == pytest.approx(2.5)
    assert weighted_pinball_loss(yt, yp, np.array([3.0, 1.0]), quantile=0.20) == pytest.approx(1.75)
    assert weighted_pinball_loss(yt, yp, np.zeros(2), quantile=0.20) == pytest.approx(2.5)

    # Weighted MAD sigma floored at _MIN_SIGMA.
    assert weighted_mad_sigma(np.array([0.0, 0.0, 0.0]), np.array([1.0, 1.0, 1.0])) == pytest.approx(_MIN_SIGMA)
    expected_wmed = 0.2 + (0.5 - 1.5 / 12.0) / (7.0 / 12.0 - 1.5 / 12.0) * 0.8
    assert weighted_mad_sigma(np.array([0.2, 0.2, 1.0]), np.array([1.0, 1.0, 10.0])) == pytest.approx(
        1.4826 * expected_wmed
    )
    assert weighted_mad_sigma(np.array([0.2, 0.2, 1.0]), np.array([1.0, 1.0, 1000.0])) > 1.48
    assert weighted_mad_sigma(np.array([]), None) == pytest.approx(_MIN_SIGMA)


# ---------------------------------------------------------------------------
# 2. Features matrix: extras, adaptive decay, std residuals, shrinkage, drawbacks
# ---------------------------------------------------------------------------


def test_features_matrix_extras_prior_shrinkage_and_drawbacks() -> None:
    rng = random.Random(123)
    rows = []
    for i in range(40):
        good = rng.uniform(1.0, 10.0)
        bad_kw = rng.uniform(1.0, 10.0)
        mystery_neg = rng.uniform(1.0, 10.0)
        sock_val = float(i * 10)
        empty_sock = i % 3
        price = math.exp(3.0 + 0.2 * good - 0.15 * mystery_neg + 0.001 * sock_val + rng.uniform(-0.05, 0.05))
        feats = {
            "mod_values": {
                "explicit.good": good,
                "explicit.const": 5.0,
                "explicit.drawback": bad_kw,
                "explicit.drawback_override": bad_kw,
                "explicit.mystery_neg": mystery_neg,
            },
            "mod_labels": {
                "explicit.good": "+#% Damage",
                "explicit.const": "Static Mod",
                "explicit.drawback": "#% reduced Speed",
                "explicit.drawback_override": "#% reduced Cost",
                "explicit.mystery_neg": "Unknown Stat #",
            },
            "empty_socket_count": empty_sock,
            "socketed_value_exalt": sock_val,
        }
        chain = _bucket_hierarchy(0, 1, False, "none")
        # Median age ~100h -> adaptive half-life should be ~100h (between 48 and 168).
        age = 100.0 if i < 39 else 0.0
        rows.append((feats, price, age, chain[0], chain, False, f"s{i}"))

    prep = compute_feature_schema_and_weights(rows, {"explicit.drawback_override": "higher"})

    # Extra features present with correct monotonic constraints.
    extras = prep["extra_feature_keys"]
    assert "empty_socket_count" in extras
    assert "socketed_value_exalt" in extras
    mcst = prep["monotonic_cst"]
    empty_pos = len(prep["stat_hashes"]) + 5 + len(prep["frequent_enchants"]) + 1 + extras.index("empty_socket_count")
    sock_pos = len(prep["stat_hashes"]) + 5 + len(prep["frequent_enchants"]) + 1 + extras.index("socketed_value_exalt")
    assert mcst[empty_pos] == 0
    assert mcst[sock_pos] == 1

    # Check log1p encoding of socketed_value_exalt in training matrix and candidate vector.
    assert prep["X"][10, sock_pos] == pytest.approx(math.log1p(100.0))
    cand = ExtractedItem(
        listing_id="c1",
        item_name="X",
        base_type="X",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.0),
        age_hours=0.0,
        empty_socket_count=2,
        socketed_value_exalt=50.0,
    )
    bundle_stub = {
        "n_stats": len(prep["stat_hashes"]),
        "n_enchants": len(prep["frequent_enchants"]),
        "n_features": prep["n_features"],
        "stat_hash_index": prep["stat_hash_index"],
        "enchant_index": prep["enchant_index"],
        "frequent_enchant_set": prep["frequent_enchant_set"],
        "extra_feature_keys": extras,
    }
    vec = _candidate_to_vector(bundle_stub, cand)
    assert vec[0, empty_pos] == pytest.approx(2.0)
    assert vec[0, sock_pos] == pytest.approx(math.log1p(50.0))
    vec_ovr = _candidate_to_vector(bundle_stub, cand, socketed_value_exalt=200.0)
    assert vec_ovr[0, sock_pos] == pytest.approx(math.log1p(200.0))

    # Constant mod gets prior weight 0.25 (NOT 1.0).
    assert prep["mod_weights"]["explicit.const"] == pytest.approx(0.25)
    # Drawback hashes exclude "higher"-overridden mod and include keyword + empirical negative.
    drawbacks = prep["drawback_mod_hashes"]
    assert "explicit.drawback" in drawbacks
    assert "explicit.mystery_neg" in drawbacks
    assert "explicit.drawback_override" not in drawbacks
    assert "explicit.mystery_neg" in prep["negative_mod_warnings"]

    # Adaptive decay half-life ~100h: ratio of age=100 weight to age=0 weight == 0.5.
    assert prep["sample_weights"][0] / prep["sample_weights"][39] == pytest.approx(0.5, abs=0.01)


def test_features_matrix_per_bucket_std_residuals_for_spearman() -> None:
    rng = random.Random(7)
    rows = []
    # Bucket A: tiny variance (sigma ~0.05), strong positive correlation with explicit.m.
    for i in range(25):
        m_val = float(i)
        price = math.exp(2.0 + 0.01 * m_val)
        chain = _bucket_hierarchy(20, 1, False, "none")
        rows.append(({"mod_values": {"explicit.m": m_val}}, price, 10.0, chain[0], chain, False, f"a{i}"))
    # Bucket B: huge noise (sigma ~2.0), uncorrelated with explicit.m.
    for i in range(25):
        m_val = float(rng.randint(0, 24))
        price = math.exp(2.0 + rng.choice([-2.5, 2.5]))
        chain = _bucket_hierarchy(19, 1, False, "none")
        rows.append(({"mod_values": {"explicit.m": m_val}}, price, 10.0, chain[0], chain, False, f"b{i}"))

    prep = compute_feature_schema_and_weights(rows, {})
    # With per-bucket standardization, Bucket A's signal stays clear (weight shrunk well above prior 0.25).
    assert prep["mod_weights"]["explicit.m"] > 0.35


# ---------------------------------------------------------------------------
# 3. Corruption & Percentiles
# ---------------------------------------------------------------------------


def test_corruption_and_percentiles_static_bound_vaal_mutation() -> None:
    # Static bound [10, 10] mutated to 12 -> over; mutated to 8 -> under.
    over, under, regime = classify_corrupted_rolls(
        True,
        {"explicit.static": 12.0},
        {"explicit.static": (10.0, 10.0)},
        ["explicit.static"],
    )
    assert (over, under, regime) == (1, 0, "over")

    # Lower polarity flips static mutation 12 -> under, 8 -> over.
    over_l, under_l, regime_l = classify_corrupted_rolls(
        True,
        {"explicit.static": 8.0},
        {"explicit.static": (10.0, 10.0)},
        ["explicit.static"],
        polarity_overrides={"explicit.static": "lower"},
    )
    assert (over_l, under_l, regime_l) == (1, 0, "over")

    # Un-mutated static bound stays plain.
    assert classify_corrupted_rolls(True, {"explicit.static": 10.0}, {"explicit.static": (10.0, 10.0)}) == (0, 0, "plain")

    # Percentiles: mutated static stat produces a top_pct, un-mutated static stat stays None.
    item_mut = ExtractedItem(
        listing_id="vm",
        item_name="X",
        base_type="X",
        rarity="unique",
        indexed_at=_iso_hours_ago(1.0),
        age_hours=1.0,
        corrupted=True,
        mod_values={"explicit.mut": 12.0, "explicit.same": 5.0},
        mod_bounds={"explicit.mut": (10.0, 10.0), "explicit.same": (5.0, 5.0)},
        explicit_stat_hashes=["explicit.mut", "explicit.same"],
    )
    pct, summaries = compute_roll_percentiles(item_mut, [])
    by_h = {s.stat_hash: s for s in summaries}
    assert pct is not None and 0.0 < pct < 100.0
    assert by_h["explicit.mut"].top_pct is not None and 0.0 < by_h["explicit.mut"].top_pct < 100.0
    assert by_h["explicit.same"].top_pct is None

    # Weighted roll percentile also handles mutated static stat and missing weight == 0.25.
    wp = compute_weighted_roll_percentile(item_mut, {"explicit.other": 1.0})
    assert wp is not None and 0.0 < wp < 100.0


def test_weighted_roll_small_weight_resolution_and_negative_mod_mask() -> None:
    # With dynamic score_scale (1000.0), a tiny weight w=0.1 still distinguishes top vs bottom roll!
    top_pct = _exact_discrete_tail_pct([(10.0, 1.0, 10.0, "higher", 0.1)])
    bot_pct = _exact_discrete_tail_pct([(1.0, 1.0, 10.0, "higher", 0.1)])
    assert top_pct == pytest.approx(10.0, abs=1e-4)
    assert bot_pct == pytest.approx(100.0, abs=1e-4)

    # Negative mod hash gets zeroed out unless explicitly overridden in polarity_overrides.
    item = ExtractedItem(
        listing_id="nm",
        item_name="X",
        base_type="X",
        rarity="unique",
        indexed_at=_iso_hours_ago(1.0),
        age_hours=1.0,
        mod_values={"explicit.good": 1.0, "explicit.bad": 10.0},
        mod_bounds={"explicit.good": (1.0, 10.0), "explicit.bad": (1.0, 10.0)},
        explicit_stat_hashes=["explicit.good", "explicit.bad"],
    )
    weights = {"explicit.good": 0.5, "explicit.bad": 1.0}
    # Without masking explicit.bad, maxing explicit.bad looks great (< 30%).
    unmasked = compute_weighted_roll_percentile(item, weights)
    # With negative_mod_hashes=["explicit.bad"], only explicit.good=1/10 counts -> 100%!
    masked = compute_weighted_roll_percentile(item, weights, negative_mod_hashes=["explicit.bad"])
    assert unmasked is not None and unmasked < 30.0
    assert masked == pytest.approx(100.0, abs=1e-4)

    # Explicit polarity override restores explicit.bad's weight.
    overridden = compute_weighted_roll_percentile(
        item, weights, polarity_overrides={"explicit.bad": "higher"}, negative_mod_hashes=["explicit.bad"]
    )
    assert overridden is not None and overridden < 100.0
    item_bad_low = item.model_copy(update={"mod_values": {"explicit.good": 1.0, "explicit.bad": 1.0}})
    overridden_low = compute_weighted_roll_percentile(
        item_bad_low, weights, polarity_overrides={"explicit.bad": "lower"}, negative_mod_hashes=["explicit.bad"]
    )
    assert overridden_low is not None and overridden_low < 100.0


# ---------------------------------------------------------------------------
# 4. Pareto: net rune price, cache invalidation, weight-aware dominance
# ---------------------------------------------------------------------------


def test_pareto_net_rune_price_and_cache_invalidation() -> None:
    def mk(lid: str, gross: float, sock_val: float | None) -> dict[str, Any]:
        it = ExtractedItem(
            listing_id=lid,
            item_name="Wand",
            base_type="Wand",
            rarity="unique",
            indexed_at=_iso_hours_ago(2.0),
            age_hours=2.0,
            has_buyout_fee=True,
            socket_count=1,
            mod_values={"explicit.a": 60.0},
            mod_bounds={"explicit.a": (0.0, 100.0)},
            explicit_stat_hashes=["explicit.a"],
        )
        return _row(it, gross, socketed_value_exalt=sock_val)

    # c1 has gross 1000 with 500 ex rune -> derived net = 1000 - 400 = 600.
    parsed = parse_listing_for_pareto(mk("p1", 1000.0, 500.0))
    assert parsed is not None
    assert parsed.net_price_exalt == pytest.approx(600.0)
    assert _effective_price(parsed, False) == pytest.approx(1000.0)
    assert _effective_price(parsed, True) == pytest.approx(600.0)

    cand = ExtractedItem(
        listing_id="cand",
        item_name="Wand",
        base_type="Wand",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.1),
        age_hours=0.1,
        has_buyout_fee=True,
        socket_count=1,
        mod_values={"explicit.a": 50.0},
        mod_bounds={"explicit.a": (0.0, 100.0)},
        explicit_stat_hashes=["explicit.a"],
    )
    pool = [mk("c1", 1000.0, 500.0), mk("c2", 900.0, 0.0), mk("c3", 950.0, 0.0)]
    res_gross = find_pareto_floor(cand, pool, use_net_rune_price=False, now=NOW)
    res_net = find_pareto_floor(cand, pool, use_net_rune_price=True, now=NOW)
    assert res_gross["pareto_floor_exalt"] == pytest.approx(900.0)
    assert res_net["pareto_floor_exalt"] == pytest.approx(600.0)

    # Mutating net_price_exalt invalidates _parsed_pareto cache.
    pool[0]["net_price_exalt"] = 500.0
    res_net2 = find_pareto_floor(cand, pool, use_net_rune_price=True, now=NOW)
    assert res_net2["pareto_floor_exalt"] == pytest.approx(500.0)


def test_pareto_weight_aware_tolerances() -> None:
    def mk(lid: str, price: float, main_v: float, filler_v: float) -> dict[str, Any]:
        it = ExtractedItem(
            listing_id=lid,
            item_name="Ring",
            base_type="Ring",
            rarity="unique",
            indexed_at=_iso_hours_ago(2.0),
            age_hours=2.0,
            has_buyout_fee=True,
            mod_values={"explicit.main": main_v, "explicit.filler": filler_v},
            mod_bounds={"explicit.main": (0.0, 100.0), "explicit.filler": (0.0, 100.0)},
            explicit_stat_hashes=["explicit.main", "explicit.filler"],
        )
        return _row(it, price)

    cand = ExtractedItem(
        listing_id="cand",
        item_name="Ring",
        base_type="Ring",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.1),
        age_hours=0.1,
        has_buyout_fee=True,
        mod_values={"explicit.main": 50.0, "explicit.filler": 90.0},
        mod_bounds={"explicit.main": (0.0, 100.0), "explicit.filler": (0.0, 100.0)},
        explicit_stat_hashes=["explicit.main", "explicit.filler"],
    )
    # comp1 has main=50, filler=10 (terrible filler).
    pool = [mk("c1", 500.0, 50.0, 10.0), mk("c2", 1000.0, 60.0, 95.0), mk("c3", 1100.0, 65.0, 95.0)]

    # Without mod_weights: exact 0.02 tol -> c1 rejected, floor=1000.
    assert find_pareto_floor(cand, pool, mod_weights=None, now=NOW)["pareto_floor_exalt"] == pytest.approx(1000.0)
    # With filler weight < 0.15 and main weight >= 0.15: filler skipped -> c1 dominates, floor=500!
    assert find_pareto_floor(
        cand, pool, mod_weights={"explicit.main": 0.9, "explicit.filler": 0.08}, now=NOW
    )["pareto_floor_exalt"] == pytest.approx(500.0)

    # All-filler case: filler must NOT be skipped when no mod has w >= 0.15 (uses 0.07 tol).
    assert find_pareto_floor(
        cand, pool, mod_weights={"explicit.main": 0.1, "explicit.filler": 0.1}, now=NOW
    )["pareto_floor_exalt"] == pytest.approx(1000.0)

    # Mid-weight w=0.20 gets tol_frac=0.07 (filler=84 >= 90 - 7 -> accepted!).
    pool_mid = [mk("m1", 600.0, 50.0, 84.0), mk("m2", 1000.0, 60.0, 95.0), mk("m3", 1100.0, 65.0, 95.0)]
    assert find_pareto_floor(
        cand, pool_mid, mod_weights={"explicit.main": 0.9, "explicit.filler": 0.20}, now=NOW
    )["pareto_floor_exalt"] == pytest.approx(600.0)
    assert find_pareto_floor(
        cand, pool_mid, mod_weights={"explicit.main": 0.9, "explicit.filler": 0.90}, now=NOW
    )["pareto_floor_exalt"] == pytest.approx(1000.0)


# ---------------------------------------------------------------------------
# 5. Quantile model: net rune injection, weighted CV, fallback calibration
# ---------------------------------------------------------------------------


def test_quantile_model_net_rune_injection_and_weighted_calibration(tmp_path: Path) -> None:
    rng = random.Random(999)
    rows: list[dict[str, Any]] = []
    for i in range(40):
        gross = 1000.0 + rng.uniform(-100.0, 100.0)
        sock_val = 250.0 if i % 2 == 0 else 0.0
        it = ExtractedItem(
            listing_id=f"q_{i}",
            item_name="Wand",
            base_type="Wand",
            rarity="unique",
            indexed_at=_iso_hours_ago(2.0 + i * 0.5),
            age_hours=2.0 + i * 0.5,
            has_buyout_fee=True,
            socket_count=1,
            mod_values={"explicit.stat_a": float(rng.randint(1, 10))},
            mod_bounds={"explicit.stat_a": (1.0, 10.0)},
            explicit_stat_hashes=["explicit.stat_a"],
        )
        rows.append(_row(it, gross, socketed_value_exalt=sock_val))

    # _filter_clean_rows_with_weights injects socketed_value_exalt and derives net price.
    clean, _ = _filter_clean_rows_with_weights(rows, True, {}, NOW, use_net_rune_price=True)
    assert len(clean) == 40
    assert clean[0][0]["socketed_value_exalt"] == pytest.approx(250.0)
    assert clean[0][1] == pytest.approx(rows[0]["price_exalt"] - 0.8 * 250.0)

    diag, bundle = train_quantile_model(
        "p0_net_test", rows, models_dir=tmp_path, now=NOW, use_net_rune_price=True
    )
    assert diag.mode == "dual"
    assert bundle is not None
    assert bundle["use_net_rune_price"] is True
    assert "drawback_mod_hashes" in bundle
    assert diag.cv_coverage is not None and 0.0 <= diag.cv_coverage <= 1.0
    assert diag.cv_mdape is not None and diag.cv_mdape >= 0.0

    cand = ExtractedItem(
        listing_id="cand_q",
        item_name="Wand",
        base_type="Wand",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.1),
        age_hours=0.1,
        socket_count=1,
        mod_values={"explicit.stat_a": 5.0},
    )
    p20, p50, sigma = predict_model_details(bundle, cand, socketed_value_exalt=300.0)
    assert p20 > 0.0 and p50 >= p20 and sigma >= _MIN_SIGMA


# ---------------------------------------------------------------------------
# 6. Scorer: use_net_rune_price consistency & drawback masking
# ---------------------------------------------------------------------------


def test_scorer_net_rune_price_and_drawback_masking(tmp_path: Path) -> None:
    rng = random.Random(2027)
    rows: list[dict[str, Any]] = []
    for i in range(45):
        good = rng.randint(1, 10)
        drawback = rng.randint(1, 10)
        sock_val = 250.0 if i % 3 == 0 else 0.0
        net = 800.0 + 30.0 * good - 25.0 * drawback + rng.uniform(-10.0, 10.0)
        gross = net + 0.8 * sock_val
        it = ExtractedItem(
            listing_id=f"s_{i}",
            item_name="Staff",
            base_type="Staff",
            rarity="unique",
            indexed_at=_iso_hours_ago(1.0 + i * 0.2),
            age_hours=1.0 + i * 0.2,
            has_buyout_fee=True,
            socket_count=1,
            fee_gold=20000,
            mod_values={"explicit.good": float(good), "explicit.drawback": float(drawback)},
            mod_bounds={"explicit.good": (1.0, 10.0), "explicit.drawback": (1.0, 10.0)},
            mod_labels={"explicit.good": "+# Damage", "explicit.drawback": "#% reduced Speed"},
            explicit_stat_hashes=["explicit.good", "explicit.drawback"],
        )
        rows.append(_row(it, gross, socketed_value_exalt=sock_val))

    cfg_net = WatchlistConfig(use_net_rune_price=True)
    scorer = FloorScorer(models_dir=tmp_path)
    scorer.train("net_score", rows, cfg_net, instant_buyout_only=True)

    # Candidate listed at 900 gross with 500 ex rune -> net = 500 ex (big deal vs ~800+ net floor).
    cand = ExtractedItem(
        listing_id="cand_net",
        item_name="Staff",
        base_type="Staff",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.1),
        age_hours=0.1,
        has_buyout_fee=True,
        socket_count=1,
        fee_gold=20000,
        socketed_value_exalt=500.0,
        mod_values={"explicit.good": 1.0, "explicit.drawback": 10.0},
        mod_bounds={"explicit.good": (1.0, 10.0), "explicit.drawback": (1.0, 10.0)},
        mod_labels={"explicit.good": "+# Damage", "explicit.drawback": "#% reduced Speed"},
        explicit_stat_hashes=["explicit.good", "explicit.drawback"],
    )
    hit = scorer.score("net_score", cand, 900.0, "900 exalt", "ok", cfg_net, rows)
    assert hit.listed_exalt == pytest.approx(900.0)
    assert hit.net_price_exalt == pytest.approx(500.0)
    assert hit.effective_floor_exalt is not None
    assert hit.abs_savings_exalt == pytest.approx(hit.effective_floor_exalt - 500.0, abs=1e-4)
    assert hit.discount_pct == pytest.approx(hit.abs_savings_exalt / hit.effective_floor_exalt, abs=1e-4)
    assert hit.expected_profit_exalt == pytest.approx(hit.model_median_exalt - 500.0, abs=1e-4)
    assert hit.exalt_per_10k_gold == pytest.approx(hit.abs_savings_exalt / 2.0, abs=1e-4)
    # Drawback mod is masked -> weighted roll reflects only explicit.good=1/10 == 100%!
    assert hit.weighted_roll_top_pct == pytest.approx(100.0, abs=1e-4)
    assert hit.deal_score is not None and hit.deal_score > 0.0
