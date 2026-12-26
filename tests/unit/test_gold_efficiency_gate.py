"""Unit tests for P2 #17 gold-fee efficiency gating (min_exalt_per_10k_gold)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.db.repository import Repository
from app.ml.scorer import FloorScorer
from app.schemas import ExtractedItem, WatchlistConfig, WatchlistConfigPatch

NOW_ISO = "2026-12-26T00:00:00Z"


def _make_item(
    listing_id: str,
    fee_gold: int | None = None,
    mod_val: float = 20.0,
    account_name: str | None = None,
) -> ExtractedItem:
    return ExtractedItem(
        listing_id=listing_id,
        item_name="Test Wand",
        base_type="Twisted Wand",
        rarity="unique",
        indexed_at=NOW_ISO,
        age_hours=1.0,
        price_amount=100.0,
        price_currency="exalted",
        has_buyout_fee=True,
        identified=True,
        corrupted=False,
        socket_count=0,
        quality=20,
        ilvl=80,
        granted_skill_level=20,
        mod_values={"explicit.stat_cast_speed": mod_val},
        mod_bounds={"explicit.stat_cast_speed": (10.0, 25.0)},
        mod_labels={"explicit.stat_cast_speed": "#% increased Cast Speed"},
        explicit_stat_hashes=["explicit.stat_cast_speed"],
        account_name=account_name or f"seller_{listing_id}",
        fee_gold=fee_gold,
    )


def _make_row(item: ExtractedItem, price_exalt: float) -> dict[str, Any]:
    return {
        "listing_id": item.listing_id,
        "indexed_at": item.indexed_at,
        "price_amount": price_exalt,
        "price_currency": "exalted",
        "price_exalt": price_exalt,
        "fx_status": "ok",
        "has_buyout_fee": True,
        "features_json": item.model_dump_json(),
    }


def _active_comparables() -> list[dict[str, Any]]:
    # Two distinct sellers at 100 ex create a strict Pareto floor of 100 ex.
    # A candidate listed at 60 ex saves 40 ex (40% discount) -> normally Tier 2.
    return [
        _make_row(_make_item("comp_1", mod_val=20.0, account_name="alice"), 100.0),
        _make_row(_make_item("comp_2", mod_val=20.0, account_name="bob"), 100.0),
    ]


def test_schema_defaults_and_validation() -> None:
    cfg = WatchlistConfig()
    assert cfg.min_exalt_per_10k_gold == 0.0

    patch = WatchlistConfigPatch()
    assert patch.min_exalt_per_10k_gold is None

    with pytest.raises(ValidationError):
        WatchlistConfig(min_exalt_per_10k_gold=-0.1)

    with pytest.raises(ValidationError):
        WatchlistConfigPatch(min_exalt_per_10k_gold=-1.0)


def test_patch_config_persists_min_exalt_per_10k_gold(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "gold_gate.db")
    repo.upsert_watchlist(
        search_id="s_gold",
        label="Gold Test",
        league="Standard",
        search_url="https://www.pathofexile.com/trade2/search/poe2/s_gold",
    )

    initial = repo.get_watchlist("s_gold")
    assert initial is not None
    assert initial.config.min_exalt_per_10k_gold == 0.0

    updated = repo.update_watchlist_config(
        "s_gold",
        WatchlistConfigPatch(min_exalt_per_10k_gold=12.5),
    )
    assert updated is not None
    assert updated.config.min_exalt_per_10k_gold == pytest.approx(12.5)

    reloaded = repo.get_watchlist("s_gold")
    assert reloaded is not None
    assert reloaded.config.min_exalt_per_10k_gold == pytest.approx(12.5)

    # Omitting the field in a subsequent patch must keep the persisted value.
    unchanged = repo.update_watchlist_config(
        "s_gold",
        WatchlistConfigPatch(muted=True),
    )
    assert unchanged is not None
    assert unchanged.config.muted is True
    assert unchanged.config.min_exalt_per_10k_gold == pytest.approx(12.5)

    # Explicit 0.0 disables gating again.
    reset = repo.update_watchlist_config(
        "s_gold",
        WatchlistConfigPatch(min_exalt_per_10k_gold=0.0),
    )
    assert reset is not None
    assert reset.config.min_exalt_per_10k_gold == 0.0


def test_default_zero_leaves_alerts_unaffected(tmp_path: Path) -> None:
    scorer = FloorScorer(models_dir=tmp_path / "models")
    cand = _make_item("cand_huge_fee", fee_gold=200_000)
    # abs_savings_exalt = 40.0, exalt_per_10k_gold = 40 / 20 = 2.0
    hit = scorer.score(
        search_id="s_gold",
        extracted=cand,
        listed_exalt=60.0,
        listed_raw="60 exalted",
        fx_status="ok",
        config=WatchlistConfig(),
        active_listings=_active_comparables(),
    )
    assert hit.exalt_per_10k_gold == pytest.approx(2.0)
    assert hit.tier == 2


def test_scorer_gates_low_gold_efficiency_and_allows_passing_or_missing_fee(tmp_path: Path) -> None:
    scorer = FloorScorer(models_dir=tmp_path / "models")
    cfg = WatchlistConfig(min_exalt_per_10k_gold=10.0)
    active = _active_comparables()

    # 40 ex saved / (80,000 / 10,000) = 5.0 ex/10k gold < 10.0 -> gated to tier 0
    low_eff = scorer.score(
        search_id="s_gold",
        extracted=_make_item("cand_low_eff", fee_gold=80_000),
        listed_exalt=60.0,
        listed_raw="60 exalted",
        fx_status="ok",
        config=cfg,
        active_listings=active,
    )
    assert low_eff.abs_savings_exalt == pytest.approx(40.0)
    assert low_eff.effective_floor_exalt == pytest.approx(100.0)
    assert low_eff.exalt_per_10k_gold == pytest.approx(5.0)
    assert low_eff.tier == 0

    # Exact boundary: 40 ex saved / (40,000 / 10,000) = 10.0 ex/10k gold >= 10.0 -> allowed
    exact_eff = scorer.score(
        search_id="s_gold",
        extracted=_make_item("cand_exact_eff", fee_gold=40_000),
        listed_exalt=60.0,
        listed_raw="60 exalted",
        fx_status="ok",
        config=cfg,
        active_listings=active,
    )
    assert exact_eff.exalt_per_10k_gold == pytest.approx(10.0)
    assert exact_eff.tier == 2

    # Above threshold: 40 ex saved / (20,000 / 10,000) = 20.0 ex/10k gold >= 10.0 -> allowed
    high_eff = scorer.score(
        search_id="s_gold",
        extracted=_make_item("cand_high_eff", fee_gold=20_000),
        listed_exalt=60.0,
        listed_raw="60 exalted",
        fx_status="ok",
        config=cfg,
        active_listings=active,
    )
    assert high_eff.exalt_per_10k_gold == pytest.approx(20.0)
    assert high_eff.tier == 2

    # Missing fee_gold (None) -> unaffected
    no_fee = scorer.score(
        search_id="s_gold",
        extracted=_make_item("cand_no_fee", fee_gold=None),
        listed_exalt=60.0,
        listed_raw="60 exalted",
        fx_status="ok",
        config=cfg,
        active_listings=active,
    )
    assert no_fee.exalt_per_10k_gold is None
    assert no_fee.tier == 2

    # Zero fee_gold (0) -> unaffected
    zero_fee = scorer.score(
        search_id="s_gold",
        extracted=_make_item("cand_zero_fee", fee_gold=0),
        listed_exalt=60.0,
        listed_raw="60 exalted",
        fx_status="ok",
        config=cfg,
        active_listings=active,
    )
    assert zero_fee.exalt_per_10k_gold is None
    assert zero_fee.tier == 2
