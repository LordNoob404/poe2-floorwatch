"""Unit tests for decaying cold-start market prior shrinkage and clean-bucket P20 anchoring."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from app.ml.cold_start import (
    apply_cold_start_prior,
    pick_clean_bucket_reference_p20,
    resolve_market_prior_exalt,
)
from app.ml.scorer import FloorScorer
from app.schemas import BucketDiagnostic, ExtractedItem, WatchlistConfig
from app.schemas_v2 import MarketPriorSummary


def _make_item(
    listing_id: str,
    *,
    item_name: str = "Test Unique",
    corrupted: bool = False,
    mod_val: float = 10.0,
) -> ExtractedItem:
    return ExtractedItem(
        listing_id=listing_id,
        item_name=item_name,
        base_type="Test Base",
        rarity="unique",
        indexed_at="2026-12-26T00:00:00Z",
        age_hours=1.0,
        price_amount=40.0,
        price_currency="exalted",
        has_buyout_fee=True,
        identified=True,
        corrupted=corrupted,
        socket_count=0,
        quality=0,
        ilvl=80,
        granted_skill_level=0,
        mod_values={"m1": mod_val},
        mod_bounds={"m1": (0.0, 100.0)},
        mod_labels={"m1": "+# to Test"},
    )


def _make_active_listing(
    listing_id: str,
    price_exalt: float,
    *,
    corrupted: bool = False,
    mod_val: float = 20.0,
    account: str | None = None,
) -> dict[str, Any]:
    item = _make_item(listing_id, corrupted=corrupted, mod_val=mod_val)
    return {
        "listing_id": listing_id,
        "fx_status": "ok",
        "price_exalt": price_exalt,
        "has_buyout_fee": True,
        "indexed_at": "2026-12-26T00:00:00Z",
        "account_name": account or f"seller_{listing_id}",
        "features": item.model_dump(),
    }


class _FakeMarketService:
    def __init__(self, primary_exalt: float | None) -> None:
        self.primary_exalt = primary_exalt
        self.calls: list[tuple[str, str]] = []

    def get_item_prior(self, league: str, item_name: str) -> MarketPriorSummary | None:
        self.calls.append((league, item_name))
        if self.primary_exalt is None:
            return None
        return MarketPriorSummary(
            league=league,
            source="poe.ninja",
            category="UniqueArmours",
            item_key=item_name.lower(),
            primary_exalt=self.primary_exalt,
        )


def test_resolve_market_prior_exalt_variants() -> None:
    assert resolve_market_prior_exalt(None, "Dawn", "Item") is None
    assert resolve_market_prior_exalt(lambda l, n: 123.5, "Dawn", "Item") == pytest.approx(123.5)
    assert resolve_market_prior_exalt(lambda l, n: True, "Dawn", "Item") is None
    assert resolve_market_prior_exalt(lambda l, n: -5.0, "Dawn", "Item") is None
    assert resolve_market_prior_exalt(lambda l, n: float("nan"), "Dawn", "Item") is None
    assert resolve_market_prior_exalt(lambda l, n: float("inf"), "Dawn", "Item") is None
    assert resolve_market_prior_exalt(lambda l, n: 1 / 0, "Dawn", "Item") is None

    svc = _FakeMarketService(77.0)
    assert resolve_market_prior_exalt(svc, "Dawn", "Alpha's Howl") == pytest.approx(77.0)
    assert svc.calls == [("Dawn", "Alpha's Howl")]
    assert resolve_market_prior_exalt(_FakeMarketService(0.0), "Dawn", "Alpha's Howl") is None
    assert resolve_market_prior_exalt(_FakeMarketService(None), "Dawn", "Alpha's Howl") is None


def test_apply_cold_start_prior_decay_and_guards() -> None:
    # n = 5: k_eff = 5 * (1 - 5/15) = 10/3, w_prior = (10/3) / (5 + 10/3) = 0.4
    blended_5, applied_5 = apply_cold_start_prior(
        400.0, mode="pareto_only", n_active=5, prior_exalt=100.0
    )
    assert applied_5 is True
    expected_5 = math.exp(0.6 * math.log(400.0) + 0.4 * math.log(100.0))
    assert blended_5 == pytest.approx(expected_5)
    assert 100.0 < blended_5 < 400.0

    # n = 10: k_eff = 5 * (1 - 10/15) = 5/3, w_prior = (5/3) / (10 + 5/3) = 1/7
    blended_10, applied_10 = apply_cold_start_prior(
        400.0, mode="pareto_only", n_active=10, prior_exalt=100.0
    )
    assert applied_10 is True
    expected_10 = math.exp((6.0 / 7.0) * math.log(400.0) + (1.0 / 7.0) * math.log(100.0))
    assert blended_10 == pytest.approx(expected_10)
    # Decay: n=10 stays much closer to the order-book floor than n=5
    assert abs(blended_10 - 400.0) < abs(blended_5 - 400.0)

    # n = 15 and n = 20: exact passthrough (zero shrinkage)
    for n in (15, 20):
        out, applied = apply_cold_start_prior(
            400.0, mode="pareto_only", n_active=n, prior_exalt=100.0
        )
        assert applied is False
        assert out == 400.0

    # Filtered search: passthrough
    out_f, applied_f = apply_cold_start_prior(
        400.0, mode="pareto_only", n_active=5, prior_exalt=100.0, is_filtered=True
    )
    assert applied_f is False and out_f == 400.0

    # dual mode: passthrough
    out_d, applied_d = apply_cold_start_prior(
        400.0, mode="dual", n_active=5, prior_exalt=100.0
    )
    assert applied_d is False and out_d == 400.0

    # None floor: never invent a fake floor
    out_n, applied_n = apply_cold_start_prior(
        None, mode="pareto_only", n_active=5, prior_exalt=100.0
    )
    assert applied_n is False and out_n is None


def test_floor_scorer_cold_start_clean_vs_corrupted_vs_dual(tmp_path: Path) -> None:
    cfg = WatchlistConfig()
    active_clean = [_make_active_listing(f"c{i}", 400.0, corrupted=False, mod_val=50.0) for i in range(5)]
    active_corr = [_make_active_listing(f"k{i}", 400.0, corrupted=True, mod_val=50.0) for i in range(5)]
    svc = _FakeMarketService(100.0)
    scorer = FloorScorer(models_dir=tmp_path, prior_lookup=svc)

    # Clean cold-start item (n=5, pareto_only): effective_floor blended toward 100.0
    hit_clean = scorer.score(
        "s-clean",
        _make_item("cand-clean", corrupted=False, mod_val=20.0),
        listed_exalt=40.0,
        listed_raw="40 exalted",
        fx_status="ok",
        config=cfg,
        active_listings=active_clean,
        league="Dawn",
    )
    assert hit_clean.mode == "pareto_only"
    assert hit_clean.pareto_floor_exalt == pytest.approx(400.0)
    expected_blended = math.exp(0.6 * math.log(400.0) + 0.4 * math.log(100.0))
    assert hit_clean.effective_floor_exalt == pytest.approx(expected_blended)
    assert svc.calls == [("Dawn", "Test Unique")]

    # Corrupted cold-start item (n=5, pareto_only): unshrunk, prior not applied
    svc_corr = _FakeMarketService(100.0)
    scorer_corr = FloorScorer(models_dir=tmp_path, prior_lookup=svc_corr)
    hit_corr = scorer_corr.score(
        "s-corr",
        _make_item("cand-corr", corrupted=True, mod_val=20.0),
        listed_exalt=40.0,
        listed_raw="40 exalted",
        fx_status="ok",
        config=cfg,
        active_listings=active_corr,
        league="Dawn",
    )
    assert hit_corr.mode == "pareto_only"
    assert hit_corr.pareto_floor_exalt == pytest.approx(400.0)
    assert hit_corr.effective_floor_exalt == pytest.approx(400.0)
    assert svc_corr.calls == []

    # Backward-compatible default (prior_lookup=None): unshrunk
    scorer_plain = FloorScorer(models_dir=tmp_path)
    hit_plain = scorer_plain.score(
        "s-plain",
        _make_item("cand-plain", corrupted=False, mod_val=20.0),
        listed_exalt=40.0,
        listed_raw="40 exalted",
        fx_status="ok",
        config=cfg,
        active_listings=active_clean,
        league="Dawn",
    )
    assert hit_plain.effective_floor_exalt == pytest.approx(400.0)

    # dual mode: unshrunk even with prior_lookup set and n < 15
    svc_dual = _FakeMarketService(100.0)
    scorer_dual = FloorScorer(models_dir=tmp_path, prior_lookup=svc_dual)
    scorer_dual._bundles["s-dual"] = {
        "model_q20": None,
        "model_q50": None,
        "use_gbdt": False,
        "n_stats": 0,
        "n_enchants": 0,
        "n_features": 7,
        "stat_hash_index": {},
        "enchant_index": {},
        "frequent_enchant_set": set(),
        "extra_feature_keys": [],
        "hier_q20": {},
        "hier_q50": {},
        "hier_sigma": {},
        "global_q20": math.log(350.0),
        "global_q50": math.log(500.0),
        "oof_sigma": 0.3,
        "cal_shift_log": 0.0,
        "mod_weights": {},
    }
    hit_dual = scorer_dual.score(
        "s-dual",
        _make_item("cand-dual", corrupted=False, mod_val=20.0),
        listed_exalt=40.0,
        listed_raw="40 exalted",
        fx_status="ok",
        config=cfg,
        active_listings=active_clean,
        league="Dawn",
    )
    assert hit_dual.mode == "dual"
    assert hit_dual.effective_floor_exalt == pytest.approx(min(400.0, hit_dual.model_floor_exalt))
    assert svc_dual.calls == []


def test_pick_clean_bucket_reference_p20() -> None:
    assert pick_clean_bucket_reference_p20([]) is None

    buckets = [
        BucketDiagnostic(bucket_key="sk0|s0|corr1|none", sample_count=80, p20_exalt=12.0, p50_exalt=30.0, oof_sigma=0.4),
        BucketDiagnostic(bucket_key="sk0|s0|corr0|none", sample_count=25, p20_exalt=42.0, p50_exalt=95.0, oof_sigma=0.3),
        BucketDiagnostic(bucket_key="sk0|s1|corr0|none", sample_count=10, p20_exalt=60.0, p50_exalt=110.0, oof_sigma=0.3),
    ]
    # Prefers largest clean (|corr0|) bucket's p20_exalt over larger corr1 and over p50_exalt
    assert pick_clean_bucket_reference_p20(buckets) == pytest.approx(42.0)

    # Works with dicts and falls back to p20_exalt / p50_exalt when no clean bucket exists
    corr_only = [
        {"bucket_key": "sk0|s0|corr1|none", "sample_count": 30, "p20_exalt": 18.0, "p50_exalt": 40.0},
        {"bucket_key": "sk0|s1|corr1|none", "sample_count": 5, "p20_exalt": 25.0, "p50_exalt": 50.0},
    ]
    assert pick_clean_bucket_reference_p20(corr_only) == pytest.approx(18.0)

    corr_no_p20 = [
        {"bucket_key": "sk0|s0|corr1|none", "sample_count": 30, "p20_exalt": 0.0, "p50_exalt": 40.0},
    ]
    assert pick_clean_bucket_reference_p20(corr_no_p20) == pytest.approx(40.0)
