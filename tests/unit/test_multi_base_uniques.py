"""Unit tests for multi-base unique splitting (Grand Spectrum Ruby/Emerald/Sapphire)."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.db.maintenance import migrate_multi_base_unique_groups
from app.db.repository import Repository
from app.features.corruption import compute_item_group, normalize_unique_base, parse_unique_variant_key
from app.market.ninja_items import parse_ninja_stash_uniques
from app.market.poe2scout_market import parse_scout_search_match
from app.market.service import MarketService
from app.schemas import ScoredHit

LEAGUE = "Conquerors of Wraeclast"


def test_compute_item_group_splits_grand_spectrum_but_keeps_runemastered_pooled() -> None:
    assert compute_item_group("Grand Spectrum", "Ruby", "Unique", True, "s1") == (
        "unique:grand spectrum|ruby", "Grand Spectrum (Ruby)"
    )
    assert compute_item_group("Grand Spectrum", "Emerald", "Unique", True, "s1") == (
        "unique:grand spectrum|emerald", "Grand Spectrum (Emerald)"
    )
    assert compute_item_group("Grand Spectrum", "Sapphire", "Unique", True, "s1") == (
        "unique:grand spectrum|sapphire", "Grand Spectrum (Sapphire)"
    )
    # Single-base uniques with Runemastered/Runeforged upgrades stay pooled cleanly
    assert compute_item_group("Threaded Light", "Woven Focus", "Unique", True, "s1") == (
        "unique:threaded light", "Threaded Light"
    )
    assert compute_item_group("Threaded Light", "Runemastered Woven Focus", "Unique", True, "s1") == (
        "unique:threaded light", "Threaded Light"
    )
    assert normalize_unique_base("Runemastered Woven Focus") == "Woven Focus"
    assert parse_unique_variant_key("Grand Spectrum (Emerald)") == ("grand spectrum", "emerald")
    assert parse_unique_variant_key("Grand Spectrum", item_group="unique:grand spectrum|ruby") == ("grand spectrum", "ruby")


def test_ninja_and_scout_keep_grand_spectrum_variants_distinct(tmp_path: Path) -> None:
    payload = {
        "core": {"primary": "divine", "rates": {"exalted": 370.0}},
        "lines": [
            {"name": "Grand Spectrum", "baseType": "Ruby", "primaryValue": 41.9, "listingCount": 89},
            {"name": "Grand Spectrum", "baseType": "Sapphire", "primaryValue": 16.0, "listingCount": 35},
            {"name": "Grand Spectrum", "baseType": "Emerald", "primaryValue": 7.0, "listingCount": 67},
            {"name": "Threaded Light", "baseType": "Woven Focus", "primaryValue": 0.0027, "listingCount": 5000},
            {"name": "Threaded Light", "baseType": "Runemastered Woven Focus", "primaryValue": 0.05, "listingCount": 120},
        ],
    }
    rows = parse_ninja_stash_uniques(payload, LEAGUE, "UniqueJewels", fx_rates={"divine": 370.0})
    by_key = {r["item_key"]: r for r in rows}

    assert "grand spectrum" not in by_key  # never collapse into a single misleading Ruby row
    assert by_key["grand spectrum|ruby"]["primary_exalt"] == pytest.approx(41.9 * 370.0, rel=1e-4)
    assert by_key["grand spectrum|sapphire"]["primary_exalt"] == pytest.approx(16.0 * 370.0, rel=1e-4)
    assert by_key["grand spectrum|emerald"]["primary_exalt"] == pytest.approx(7.0 * 370.0, rel=1e-4)
    assert by_key["grand spectrum|emerald"]["meta"]["name"] == "Grand Spectrum (Emerald)"
    assert by_key["grand spectrum|emerald"]["meta"]["base_name"] == "Grand Spectrum"
    assert "threaded light" in by_key  # single-base unique keeps canonical key

    # MarketService resolves each variant accurately and never falls back Emerald -> Ruby
    repo = Repository(tmp_path / "priors.db")
    repo.upsert_market_priors(rows)
    svc = MarketService(repo)
    em = svc.get_item_prior(LEAGUE, "Grand Spectrum (Emerald)", reference_p50_exalt=2590.0)
    rb = svc.get_item_prior(LEAGUE, "Grand Spectrum", item_group="unique:grand spectrum|ruby")
    assert em is not None and em.primary_exalt == pytest.approx(2590.0, rel=1e-4)
    assert em.discrepancy_pct == pytest.approx(0.0, abs=0.05)
    assert rb is not None and rb.primary_exalt == pytest.approx(41.9 * 370.0, rel=1e-4)
    repo.close()

    # poe2scout base-aware matching
    scout_payload = {
        "Items": [
            {"ItemId": 101, "Name": "Grand Spectrum", "Type": "Ruby"},
            {"ItemId": 102, "Name": "Grand Spectrum", "Type": "Emerald"},
        ]
    }
    m_em = parse_scout_search_match(scout_payload, "Grand Spectrum", base_type="Emerald")
    m_sap = parse_scout_search_match(scout_payload, "Grand Spectrum", base_type="Sapphire")
    assert m_em is not None and m_em["ItemId"] == 102
    assert m_sap is None


def test_migrate_multi_base_unique_groups_splits_legacy_db(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "mig.db")
    repo.upsert_watchlist("gs1", "Grand Spectrum", LEAGUE, "https://example.com/gs1", item_name="Grand Spectrum", item_group="unique:grand spectrum")
    repo.upsert_listing("gs1", {
        "listing_id": "l1", "league": LEAGUE, "item_name": "Grand Spectrum", "item_group": "unique:grand spectrum",
        "price_amount": 7.0, "price_currency": "divine", "price_exalt": 2590.0, "fx_status": "ok", "has_buyout_fee": True,
        "features": {"item_name": "Grand Spectrum", "base_type": "Emerald", "rarity": "unique", "identified": True},
    })
    repo.save_live_event(ScoredHit(
        listing_id="l1", search_id="gs1", item_name="Grand Spectrum", base_type="Emerald",
        listed_raw="7 divine", listed_exalt=2590.0, tier=0, bucket_key="skill0|sock0|corr0|enc:none",
        received_at="2026-12-28T05:00:00Z",
    ), 7.0, "divine", False)
    repo.upsert_market_priors([{
        "league": LEAGUE, "source": "poe.ninja", "category": "UniqueJewels", "item_key": "grand spectrum",
        "primary_exalt": 14652.0, "volume_exalt": None, "listing_count": 89, "trend_7d_pct": 0.0, "sparkline": [], "meta": {},
    }])

    with repo._lock, repo._tx() as conn:
        mig = migrate_multi_base_unique_groups(conn)
    assert mig == {"listings": 1, "watchlists": 1, "events": 1, "priors_removed": 1}

    wl = repo.get_watchlist("gs1")
    assert wl is not None
    assert wl.item_group == "unique:grand spectrum|emerald"
    assert wl.item_name == "Grand Spectrum (Emerald)"
    assert repo.get_market_priors(LEAGUE, item_key="grand spectrum") == []
    repo.close()
