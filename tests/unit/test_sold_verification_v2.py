"""Unit tests for pool-aware sold verification, #1-vs-#3 signals, flip detection, and feed price cuts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from app.db.repository import Repository
from app.schemas import ScoredHit

LEAGUE = "Conquerors of Wraeclast"
GROUP = "unique:threaded light"


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _feats(
    account_name: str = "SellerA",
    *,
    ilvl: int = 82,
    quality: int = 20,
    corr: bool = True,
    sock: int = 1,
    identified: bool = True,
    mod_values: dict[str, float] | None = None,
    enchants: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "item_name": "Threaded Light",
        "base_type": "Woven Focus",
        "rarity": "unique",
        "identified": identified,
        "account_name": account_name,
        "ilvl": ilvl,
        "quality": quality,
        "granted_skill_level": 0,
        "socket_count": sock,
        "corrupted": corr,
        "enchant_hashes": enchants or [],
        "mod_values": mod_values if mod_values is not None else {
            "explicit.es": 68.0, "explicit.mana_regen": 38.0, "explicit.spell_per_spirit": 12.0,
        },
    }


def _seed(
    repo: Repository, search_id: str, lid: str, *, now: datetime, price: float = 100.0,
    account: str = "SellerA", status: str = "active", gone_at: str | None = None,
    indexed_at: str | None = None, has_bo: bool = True, feats: dict[str, Any] | None = None,
) -> None:
    ts = _iso(now)
    repo.upsert_listing(
        search_id,
        {
            "listing_id": lid, "league": LEAGUE, "item_name": "Threaded Light", "item_group": GROUP,
            "indexed_at": indexed_at or ts, "first_seen_at": ts, "last_seen_at": ts,
            "price_amount": price, "price_currency": "exalted", "price_exalt": price,
            "fx_status": "ok", "has_buyout_fee": has_bo, "features": feats or _feats(account),
        },
    )
    if status != "active" or gone_at is not None:
        with repo._lock, repo._tx() as conn:
            conn.execute(
                "UPDATE listings SET lifecycle_status = ?, gone_at = ?, sold_confidence = ?, estimated_sold = ? "
                "WHERE search_id = ? AND listing_id = ?",
                (status, gone_at, 0.55 if status == "removed_fast" else None, 1 if status == "removed_fast" else 0, search_id, lid),
            )


def test_pool_aware_verify_candidates_and_apply_across_siblings(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "pool_verify.db")
    now = datetime(2026, 12, 27, 4, 0, 0, tzinfo=timezone.utc)
    repo.upsert_watchlist("s1", "Live", LEAGUE, "https://example.com/s1", item_group=GROUP)
    repo.upsert_watchlist("s2", "Bootstrap", LEAGUE, "https://example.com/s2", item_group=GROUP)

    _seed(repo, "s1", "act_s1", now=now, price=120.0, account="A1", feats=_feats("A1", mod_values={"explicit.es": 61.0, "explicit.mana_regen": 31.0, "explicit.spell_per_spirit": 10.0}))
    _seed(repo, "s2", "rf_s2", now=now, price=90.0, account="A2", status="removed_fast", gone_at=_iso(now - timedelta(minutes=20)), indexed_at=_iso(now - timedelta(hours=2)), feats=_feats("A2", mod_values={"explicit.es": 62.0, "explicit.mana_regen": 32.0, "explicit.spell_per_spirit": 11.0}))
    # Also duplicate rf_s2 in s1 as active to ensure dedupe + cross-sibling update
    dup_f = _feats("A3", mod_values={"explicit.es": 63.0, "explicit.mana_regen": 33.0, "explicit.spell_per_spirit": 12.0})
    _seed(repo, "s1", "dup_both", now=now, price=110.0, account="A3", feats=dup_f)
    _seed(repo, "s2", "dup_both", now=now, price=110.0, account="A3", status="removed_fast", gone_at=_iso(now - timedelta(minutes=15)), indexed_at=_iso(now - timedelta(hours=1)), feats=dup_f)

    cands = repo.get_verify_candidates("s1", limit=10)
    ids = [c["listing_id"] for c in cands]
    assert ids[0:2] == ["rf_s2", "dup_both"] or set(ids[0:2]) == {"rf_s2", "dup_both"}
    assert len(ids) == 3  # deduplicated across s1 + s2
    by_id = {c["listing_id"]: c for c in cands}
    assert by_id["rf_s2"]["query_id"] == "s2"

    res = repo.apply_verify_sold_results("s1", [{"listing_id": "rf_s2", "status": "gone"}, {"listing_id": "dup_both", "status": "gone"}], _iso(now))
    assert res["verified_gone"] == 2
    assert res["high_confidence_sold"] == 2
    with repo._lock, repo._tx() as conn:
        statuses = conn.execute("SELECT search_id, listing_id, lifecycle_status, sold_confidence FROM listings WHERE listing_id IN ('rf_s2', 'dup_both')").fetchall()
    assert len(statuses) == 3
    assert all(r["lifecycle_status"] == "gone_verified" and r["sold_confidence"] == pytest.approx(0.90) for r in statuses)
    repo.close()


def test_price_cut_then_vanish_and_batch_delist_and_overpriced_separation(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "signals.db")
    now = datetime(2026, 12, 27, 4, 0, 0, tzinfo=timezone.utc)
    repo.upsert_watchlist("s1", "S1", LEAGUE, "https://example.com/s1", item_group=GROUP)

    # Seed baseline bucket distribution so p40 ~ 100, p50 ~ 110
    for i, px in enumerate([80.0, 90.0, 100.0, 110.0, 120.0, 130.0]):
        _seed(repo, "s1", f"base_{i}", now=now, price=px, account=f"Base{i}")

    # 1. Price-cut then vanish -> 0.95 confidence!
    _seed(repo, "s1", "cut_sold", now=now - timedelta(hours=10), price=200.0, account="Motivated", indexed_at=_iso(now - timedelta(hours=30)))
    repo.record_listing_price("s1", "cut_sold", 140.0, "exalted", price_exalt=140.0, observed_at=_iso(now - timedelta(hours=2)), source="passive")

    # 2. Batch delist: same seller drops 3 above-p40 items simultaneously -> 0.20, not sold!
    for j in range(3):
        _seed(repo, "s1", f"batch_{j}", now=now, price=135.0 + j, account="Quitter", indexed_at=_iso(now - timedelta(hours=4)))

    # 3. Overpriced > 1.5*p50 (>165) stale (>48h) -> 0.15, not sold!
    _seed(repo, "s1", "overpriced_old", now=now, price=250.0, account="DreamerOld", indexed_at=_iso(now - timedelta(hours=72)))
    # 4. Overpriced > 1.5*p50 fresh (<=48h) -> 0.35, not sold!
    _seed(repo, "s1", "overpriced_new", now=now, price=250.0, account="DreamerNew", indexed_at=_iso(now - timedelta(hours=10)))

    res = repo.apply_verify_sold_results(
        "s1",
        [
            {"listing_id": "cut_sold", "status": "gone"},
            {"listing_id": "batch_0", "status": "gone"},
            {"listing_id": "batch_1", "status": "gone"},
            {"listing_id": "batch_2", "status": "gone"},
            {"listing_id": "overpriced_old", "status": "gone"},
            {"listing_id": "overpriced_new", "status": "gone"},
        ],
        _iso(now),
    )
    assert res["verified_gone"] == 6
    assert res["high_confidence_sold"] == 1  # ONLY cut_sold!

    with repo._lock, repo._tx() as conn:
        rows = {str(r["listing_id"]): dict(r) for r in conn.execute("SELECT listing_id, sold_confidence, estimated_sold FROM listings").fetchall()}
    assert rows["cut_sold"]["sold_confidence"] == pytest.approx(0.95)
    assert rows["cut_sold"]["estimated_sold"] == 1
    for j in range(3):
        assert rows[f"batch_{j}"]["sold_confidence"] == pytest.approx(0.20)
        assert rows[f"batch_{j}"]["estimated_sold"] == 0
    assert rows["overpriced_old"]["sold_confidence"] == pytest.approx(0.15)
    assert rows["overpriced_old"]["estimated_sold"] == 0
    assert rows["overpriced_new"]["sold_confidence"] == pytest.approx(0.35)
    assert rows["overpriced_new"]["estimated_sold"] == 0
    repo.close()


def test_cross_account_flip_detection_and_auto_reprice_on_ingest(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "flips.db")
    now = datetime(2026, 12, 27, 4, 0, 0, tzinfo=timezone.utc)
    repo.upsert_watchlist("s1", "S1", LEAGUE, "https://example.com/s1", item_group=GROUP)

    unique_mods = {"explicit.es": 67.0, "explicit.mana_regen": 39.0, "explicit.spell_per_spirit": 14.0}
    # SellerA's stale/non-buyout listing verified gone -> initially 0.25 (not sold)
    _seed(repo, "s1", "orig_a", now=now, price=300.0, account="SellerA", has_bo=False, indexed_at=_iso(now - timedelta(hours=60)), feats=_feats("SellerA", ilvl=81, mod_values=unique_mods))
    repo.apply_verify_sold_results("s1", [{"listing_id": "orig_a", "status": "gone"}], _iso(now))
    with repo._lock, repo._tx() as conn:
        before = conn.execute("SELECT sold_confidence, estimated_sold FROM listings WHERE listing_id = 'orig_a'").fetchone()
    assert before["sold_confidence"] == pytest.approx(0.25)

    # FlipperB relists the EXACT same high-entropy item -> link_lifecycle_signals upgrades orig_a to 0.98!
    _seed(repo, "s1", "flip_b", now=now + timedelta(minutes=10), price=550.0, account="FlipperB", feats=_feats("FlipperB", ilvl=81, mod_values=unique_mods))
    repo.link_lifecycle_signals("s1", _iso(now + timedelta(minutes=10)))
    with repo._lock, repo._tx() as conn:
        after = conn.execute("SELECT sold_confidence, estimated_sold FROM listings WHERE listing_id = 'orig_a'").fetchone()
    assert after["sold_confidence"] == pytest.approx(0.98)
    assert after["estimated_sold"] == 1

    # Unidentified item should NEVER falsely match as a cross-account flip
    _seed(repo, "s1", "unid_a", now=now, price=20.0, account="UnidA", has_bo=False, feats=_feats("UnidA", ilvl=81, identified=False, mod_values={}))
    repo.apply_verify_sold_results("s1", [{"listing_id": "unid_a", "status": "gone"}], _iso(now))
    _seed(repo, "s1", "unid_b", now=now + timedelta(minutes=5), price=25.0, account="UnidB", feats=_feats("UnidB", ilvl=81, identified=False, mod_values={}))
    repo.link_lifecycle_signals("s1", _iso(now + timedelta(minutes=5)))
    with repo._lock, repo._tx() as conn:
        unid_after = conn.execute("SELECT sold_confidence FROM listings WHERE listing_id = 'unid_a'").fetchone()
    assert unid_after["sold_confidence"] == pytest.approx(0.25)

    # Auto-reprice linking on ingest: SellerC's item disappears via refresh-ids, then SellerC relists at new price
    c_mods = {"explicit.es": 61.0, "explicit.mana_regen": 33.0, "explicit.spell_per_spirit": 11.0}
    _seed(repo, "s1", "c_old", now=now - timedelta(hours=1), price=150.0, account="SellerC", feats=_feats("SellerC", ilvl=80, mod_values=c_mods))
    repo.mark_missing_listings_gone("s1", {"flip_b", "unid_b"}, _iso(now))
    _seed(repo, "s1", "c_new", now=now + timedelta(minutes=2), price=125.0, account="SellerC", feats=_feats("SellerC", ilvl=80, mod_values=c_mods))
    repo.link_lifecycle_signals("s1", _iso(now + timedelta(minutes=2)))
    with repo._lock, repo._tx() as conn:
        c_row = conn.execute("SELECT lifecycle_status, repriced_to_id, sold_confidence FROM listings WHERE listing_id = 'c_old'").fetchone()
    assert c_row["lifecycle_status"] == "repriced"
    assert c_row["repriced_to_id"] == "c_new"
    assert c_row["sold_confidence"] == pytest.approx(0.0)
    repo.close()


def test_events_feed_enriches_price_cut_fields(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "feed_cut.db")
    now = datetime(2026, 12, 27, 4, 0, 0, tzinfo=timezone.utc)
    repo.upsert_watchlist("s1", "S1", LEAGUE, "https://example.com/s1", item_group=GROUP)
    _seed(repo, "s1", "cut_1", now=now - timedelta(hours=4), price=200.0, account="S1")
    repo.record_listing_price("s1", "cut_1", 150.0, "exalted", price_exalt=150.0, observed_at=_iso(now), source="passive")

    hit = ScoredHit(
        listing_id="cut_1", search_id="s1", item_name="Threaded Light", base_type="Woven Focus",
        listed_raw="150 exalted", listed_exalt=150.0, tier=2, bucket_key="skill0|sock1|corr1|enc:none",
        received_at=_iso(now),
    )
    repo.save_live_event(hit, 150.0, "exalted", alert_dispatched=False)
    events = repo.list_events(search_id="s1")
    assert len(events) == 1
    assert events[0].price_drops_count == 1
    assert events[0].price_cut_pct == pytest.approx(25.0)
    assert events[0].initial_price_exalt == pytest.approx(200.0)
    repo.close()
