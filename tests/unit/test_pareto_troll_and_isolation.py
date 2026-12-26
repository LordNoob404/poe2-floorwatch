"""Regression tests for models_dir isolation, Pareto troll fencing, and lone-comparable guards."""

from __future__ import annotations

import math
import pickle
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
from fastapi.testclient import TestClient

from app.features.preferences import compute_player_fit
from app.main import create_app
from app.ml.hierarchy import (
    _build_mad_upper_cutoff,
    _fit_hierarchical_baselines,
    model_artifact_path,
)
from app.ml.pareto import find_pareto_floor
from app.ml.pareto_parse import _ParsedListing, _robust_floor
from app.ml.quantile_model import _make_regressor, train_quantile_model
from app.ml.scorer import FloorScorer
from app.schemas import ExtractedItem, WatchlistConfig
from app.schemas_v2 import DesiredPref


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _make_ext(
    lid: str,
    es: float = 78.0,
    mana_regen: float = 48.0,
    light_rad: float = 18.0,
    spell_per_spirit: float = 12.0,
    *,
    corrupted: bool = True,
    sockets: int = 1,
) -> ExtractedItem:
    return ExtractedItem(
        listing_id=lid,
        item_name="Threaded Light",
        base_type="Woven Focus",
        rarity="unique",
        indexed_at=_now_iso(),
        age_hours=0.1,
        price_amount=25.0,
        price_currency="chaos",
        has_buyout_fee=True,
        identified=True,
        corrupted=corrupted,
        socket_count=sockets,
        quality=20,
        ilvl=80,
        granted_skill_level=0,
        explicit_stat_hashes=[
            "explicit.stat_es",
            "explicit.stat_mana",
            "explicit.stat_light",
            "explicit.stat_sps",
        ],
        mod_values={
            "explicit.stat_es": es,
            "explicit.stat_mana": mana_regen,
            "explicit.stat_light": light_rad,
            "explicit.stat_sps": spell_per_spirit,
        },
        mod_bounds={
            "explicit.stat_es": (50.0, 70.0),
            "explicit.stat_mana": (30.0, 40.0),
            "explicit.stat_light": (20.0, 20.0),
            "explicit.stat_sps": (8.0, 12.0),
        },
    )


def _row(
    lid: str,
    price_exalt: float,
    es: float,
    mana_regen: float,
    light_rad: float,
    spell_per_spirit: float,
    acct: str,
) -> dict[str, Any]:
    return {
        "listing_id": lid,
        "price_exalt": price_exalt,
        "fx_status": "ok",
        "has_buyout_fee": True,
        "indexed_at": _now_iso(),
        "features": {
            "listing_id": lid,
            "indexed_at": _now_iso(),
            "age_hours": 0.5,
            "has_buyout_fee": True,
            "identified": True,
            "corrupted": True,
            "socket_count": 1,
            "granted_skill_level": 0,
            "enchant_hashes": [],
            "account_name": acct,
            "mod_values": {
                "explicit.stat_es": es,
                "explicit.stat_mana": mana_regen,
                "explicit.stat_light": light_rad,
                "explicit.stat_sps": spell_per_spirit,
            },
            "mod_bounds": {
                "explicit.stat_es": [50.0, 70.0],
                "explicit.stat_mana": [30.0, 40.0],
                "explicit.stat_light": [20.0, 20.0],
                "explicit.stat_sps": [8.0, 12.0],
            },
        },
    }


def test_create_app_custom_db_isolates_models_dir_from_default(tmp_path: Path, monkeypatch) -> None:
    fake_prod_models = tmp_path / "prod_models"
    fake_prod_models.mkdir()
    canary = fake_prod_models / "live_canary.pkl"
    canary.write_bytes(b"do-not-delete")
    monkeypatch.setattr("app.main.DEFAULT_MODELS_DIR", fake_prod_models)

    iso_db = tmp_path / "iso" / "test.db"
    app = create_app(db_path=iso_db, enable_startup_fx_refresh=False)
    with TestClient(app):
        assert app.state.scorer.models_dir == iso_db.parent / "models"
    assert canary.exists()


def test_pareto_mad_fence_blocks_troll_ask_and_requires_two_soft_comparables() -> None:
    # 10 realistic listings (~80-320 ex) + 1 troll 99-divine (33,976.8 ex) listing.
    pool = [
        _row(f"norm_{i}", 80.0 + i * 25.0, 55.0 + i, 31.0 + i * 0.5, 18.0, 11.0, f"seller_{i}")
        for i in range(10)
    ]
    pool.append(_row("troll_99div", 33976.8, 71.0, 42.0, 24.0, 13.0, "troll_seller"))

    cand = _make_ext("cand_41a", es=78.0, mana_regen=48.0, light_rad=18.0, spell_per_spirit=12.0)
    res = find_pareto_floor(cand, pool, instant_buyout_only=True)
    assert res["pareto_floor_exalt"] is None
    assert "troll_99div" not in res["comparable_ids"]
    assert res["new_market_high_roll"] is True

    # Small bucket (< 10) where only ONE listing lands in the soft utility ball: still refused!
    small_pool = [
        _row("s0", 100.0, 50.0, 30.0, 15.0, 8.0, "a0"),
        _row("s1", 110.0, 51.0, 31.0, 15.0, 8.0, "a1"),
        _row("s2", 120.0, 52.0, 32.0, 16.0, 8.0, "a2"),
        _row("s3", 130.0, 53.0, 33.0, 16.0, 8.0, "a3"),
        _row("lone_troll", 33976.8, 71.0, 42.0, 24.0, 13.0, "troll"),
    ]
    res_small = find_pareto_floor(cand, small_pool, instant_buyout_only=True)
    assert res_small["pareto_floor_exalt"] is None
    assert res_small["pareto_soft"] is False
    assert res_small["new_market_high_roll"] is True


def test_scorer_pareto_only_caps_lone_comparable_and_recovers_missing_bundle(tmp_path: Path) -> None:
    scorer = FloorScorer(models_dir=tmp_path / "models")
    cand = _make_ext("cand_1", es=65.0, mana_regen=35.0, light_rad=20.0, spell_per_spirit=11.0)
    # Single strict dominating listing priced wildly higher than cand (350 ex vs 10000 ex).
    pool = [_row("only_dom", 10000.0, 70.0, 40.0, 20.0, 12.0, "sole_seller")]
    hit = scorer.score("wl_lone", cand, 350.0, "25 chaos", "ok", WatchlistConfig(), pool)
    assert hit.mode == "pareto_only"
    assert len(hit.comparable_ids) == 1
    assert hit.tier <= 1  # never Tier 2/3 off a single comparable

    # _get_bundle must NOT permanently cache None when artifact is created later.
    assert scorer._get_bundle("later_key") is None
    scorer.models_dir.mkdir(parents=True, exist_ok=True)
    ap = model_artifact_path(scorer.models_dir, "later_key")
    with ap.open("wb") as fh:
        pickle.dump({"model": object()}, fh)
    assert scorer._get_bundle("later_key") is not None


def test_bimodal_mad_fence_keeps_legitimate_mode_and_drops_trolls() -> None:
    log_ps = [math.log(1.0)] * 200 + [math.log(28.0)] * 100 + [math.log(380000.0)] * 2
    cut = _build_mad_upper_cutoff(log_ps)
    assert math.log(28.0) <= cut
    assert math.log(380000.0) > cut


def test_adaptive_eb_preserves_separated_bucket_and_shrinks_small_bucket() -> None:
    hier_lists: list[list[str]] = []
    ys: list[float] = []
    # Parent dominated by 37 cheap corrupted bricks at ~14 ex
    for _ in range(37):
        hier_lists.append(["sock2|corr1", "sock2|corr*", "__global__"])
        ys.append(math.log(14.0))
    # Distinct clean bucket (n=14) at ~2400 ex
    for i in range(14):
        hier_lists.append(["sock2|corr0", "sock2|corr*", "__global__"])
        ys.append(math.log(2200.0 + i * 30.0))
    # Tiny bucket (n=3) near parent
    for i in range(3):
        hier_lists.append(["sock2|tiny", "sock2|corr*", "__global__"])
        ys.append(math.log(20.0 + i))

    _, _, h20, h50 = _fit_hierarchical_baselines(hier_lists, np.asarray(ys, dtype=np.float64))
    assert math.exp(h20["sock2|corr0"]) > 1800.0
    assert math.exp(h50["sock2|corr0"]) > 1950.0
    # Tiny bucket (n=3) near parent stays shrunk toward ~14 ex under data-driven EB
    tiny_p20 = math.exp(h20["sock2|tiny"])
    assert 14.0 < tiny_p20 < 19.5


def test_regressor_leaf_size_allows_high_roll_splits_at_large_n() -> None:
    reg = _make_regressor(640, quantile=0.20)
    assert reg.min_samples_leaf <= 10
    assert reg.max_depth == 4
    assert reg.max_iter == 150


def test_weighted_hierarchical_baselines_neutralize_duplicate_fixer() -> None:
    hier_lists: list[list[str]] = []
    ys: list[float] = []
    weights: list[float] = []
    # 1 price-fixer with 15 copies at 10 ex (weight 1/15 each -> total weight 1.0)
    for _ in range(15):
        hier_lists.append(["b1", "__global__"])
        ys.append(math.log(10.0))
        weights.append(1.0 / 15.0)
    # 7 honest sellers at 100 ex (weight 1.0 each -> fixer is 1/8 = 12.5% < 20%)
    for _ in range(7):
        hier_lists.append(["b1", "__global__"])
        ys.append(math.log(100.0))
        weights.append(1.0)
    g20_u, g50_u, _, _ = _fit_hierarchical_baselines(hier_lists, np.asarray(ys))
    g20_w, g50_w, _, _ = _fit_hierarchical_baselines(hier_lists, np.asarray(ys), sample_weights=np.asarray(weights))
    assert math.exp(g20_u) < 20.0
    assert math.exp(g50_u) < 20.0
    assert math.exp(g20_w) > 80.0
    assert math.exp(g50_w) > 95.0


def test_double_snipe_robust_floor_trims_two_low_outliers() -> None:
    prices = [1.0, 1.0, 14.0, 15.0, 16.0, 18.0, 20.0, 25.0]
    selected = [
        _ParsedListing(
            listing_id=f"l{i}", price_exalt=p, indexed_ts=None, fallback_age_hours=1.0,
            skill=0, sock=1, corr=True, primary_enc="none", mod_values={}, mod_bounds={},
        )
        for i, p in enumerate(prices)
    ]
    floor, trimmed = _robust_floor(selected)
    assert trimmed is True
    assert floor == 14.0


def test_compute_player_fit_ranks_corrupted_over_roll_above_base_max() -> None:
    pref = DesiredPref(target="explicit.stat_sps", weight=3.0, polarity="higher")
    cand_12 = _make_ext("c12", es=78.0, mana_regen=42.0, light_rad=20.0, spell_per_spirit=12.0, corrupted=True)
    cand_15 = _make_ext("c15", es=78.0, mana_regen=42.0, light_rad=20.0, spell_per_spirit=15.0, corrupted=True)
    fit_12, _, _ = compute_player_fit(cand_12, [pref], [])
    fit_15, _, _ = compute_player_fit(cand_15, [pref], [])
    assert fit_12 is not None and fit_15 is not None
    assert fit_15 == 100.0
    assert fit_15 > fit_12


def test_train_quantile_model_emits_cqr_z_and_p50_sigma(tmp_path: Path) -> None:
    rows = [
        _row(f"m_{i}", 100.0 + (i % 8) * 30.0, 55.0 + (i % 15), 32.0 + (i % 8), 20.0, 8.0 + (i % 8), f"s_{i}")
        for i in range(40)
    ]
    diag, bundle = train_quantile_model("cqr_test", rows, models_dir=tmp_path)
    assert diag.mode == "dual"
    assert bundle is not None
    assert "cqr_z" in bundle
    assert -0.75 <= float(bundle["cqr_z"]) <= 0.75
    extra = diag.feature_schema.get("diagnostics_extra") or {}
    assert "cqr_z" in extra
    assert diag.oof_sigma is not None and diag.oof_sigma > 0.0
