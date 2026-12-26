"""Unit tests for P1 #11: sold-item tracking fixes and listing price-history table."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import router as api_router
from app.db.database import connect, init_db
from app.db.price_history_repo import compute_tts_bounds
from app.db.repository import Repository

LEAGUE = "Conquerors of Wraeclast"


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _seed_listing(
    repo: Repository,
    search_id: str,
    listing_id: str,
    *,
    now: datetime,
    price_amount: float | None = 100.0,
    price_currency: str | None = "exalted",
    price_exalt: float | None = 100.0,
    has_buyout_fee: bool = True,
    indexed_at: str | None = None,
    first_seen_at: str | None = None,
    last_seen_at: str | None = None,
    gone_at: str | None = None,
    estimated_sold: bool = False,
    lifecycle_status: str = "active",
    last_verified_at: str | None = None,
    sold_confidence: float | None = None,
    item_name: str = "Liminal Coil",
    item_group: str = "unique:liminal coil",
    account_name: str = "SellerA",
    source: str = "bootstrap",
    mod_values: dict[str, float] | None = None,
) -> None:
    ts = _iso(now)
    feats: dict[str, Any] = {
        "item_name": item_name,
        "base_type": "Chain Mail",
        "rarity": "unique",
        "identified": True,
        "account_name": account_name,
        "granted_skill_level": 0,
        "socket_count": 2,
        "corrupted": False,
        "enchant_hashes": [],
        "mod_values": mod_values if mod_values is not None else {"mod.life": 80.0},
    }
    repo.upsert_listing(
        search_id,
        {
            "listing_id": listing_id,
            "league": LEAGUE,
            "item_name": item_name,
            "item_group": item_group,
            "indexed_at": indexed_at or ts,
            "first_seen_at": first_seen_at or ts,
            "last_seen_at": last_seen_at or ts,
            "price_amount": price_amount,
            "price_currency": price_currency,
            "price_exalt": price_exalt,
            "fx_status": "ok" if price_exalt is not None else "missing_price",
            "has_buyout_fee": has_buyout_fee,
            "source": source,
            "features": feats,
        },
    )
    if (
        gone_at is not None
        or estimated_sold
        or lifecycle_status != "active"
        or last_verified_at is not None
        or sold_confidence is not None
    ):
        with repo._lock, repo._tx() as conn:
            conn.execute(
                "UPDATE listings SET gone_at = ?, estimated_sold = ?, lifecycle_status = ?, "
                "last_verified_at = ?, sold_confidence = ? WHERE search_id = ? AND listing_id = ?",
                (
                    gone_at,
                    1 if estimated_sold else 0,
                    lifecycle_status,
                    last_verified_at,
                    sold_confidence,
                    search_id,
                    listing_id,
                ),
            )


def test_schema_migration_idempotency_and_price_history_table(tmp_path: Path) -> None:
    # Fresh DB init twice is idempotent and creates table, index, and column.
    db_path = tmp_path / "fresh.db"
    init_db(db_path)
    init_db(db_path)
    conn = connect(db_path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "listing_price_history" in tables
        indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        assert "idx_price_history_lookup" in indexes
        l_cols = {r["name"] for r in conn.execute("PRAGMA table_info(listings)").fetchall()}
        assert "last_verified_at" in l_cols
        ph_cols = {r["name"] for r in conn.execute("PRAGMA table_info(listing_price_history)").fetchall()}
        assert {
            "id", "search_id", "listing_id", "price_amount",
            "price_currency", "price_exalt", "observed_at", "source",
        }.issubset(ph_cols)
    finally:
        conn.close()

    # Legacy DB missing last_verified_at & listing_price_history migrates cleanly with backup.
    legacy = tmp_path / "legacy.db"
    lconn = sqlite3.connect(str(legacy))
    lconn.execute(
        "CREATE TABLE watchlists (search_id TEXT PRIMARY KEY, label TEXT, league TEXT, "
        "search_url TEXT, instant_buyout_only INTEGER, config_json TEXT, created_at TEXT, "
        "last_bootstrapped_at TEXT, listing_count INTEGER)"
    )
    lconn.execute(
        "CREATE TABLE listings (listing_id TEXT, search_id TEXT, indexed_at TEXT, first_seen_at TEXT, "
        "last_seen_at TEXT, gone_at TEXT, estimated_sold INTEGER, price_amount REAL, price_currency TEXT, "
        "price_exalt REAL, fx_status TEXT, has_buyout_fee INTEGER, source TEXT, features_json TEXT, "
        "raw_json TEXT, PRIMARY KEY (search_id, listing_id))"
    )
    lconn.commit()
    lconn.close()

    init_db(legacy)
    init_db(legacy)
    mconn = connect(legacy)
    try:
        tables = {r[0] for r in mconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        indexes = {r[0] for r in mconn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        l_cols = {r["name"] for r in mconn.execute("PRAGMA table_info(listings)").fetchall()}
        assert "listing_price_history" in tables
        assert "idx_price_history_lookup" in indexes
        assert "last_verified_at" in l_cols
    finally:
        mconn.close()
    assert len(list((tmp_path / "backups").glob("legacy_*.db"))) == 1


def test_append_only_price_history_recording_and_summary(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "ph.db")
    try:
        repo.upsert_watchlist("s1", "S1", LEAGUE, "https://example.com/s1")
        t0 = datetime(2026, 12, 26, 1, 0, 0, tzinfo=timezone.utc)

        # Unpriced listing inserts no history row.
        _seed_listing(
            repo, "s1", "unpriced", now=t0,
            price_amount=None, price_currency=None, price_exalt=None,
        )
        assert repo.get_listing_price_history("unpriced", "s1") == []

        # First insert records initial row.
        _seed_listing(
            repo, "s1", "l1", now=t0,
            price_amount=200.0, price_currency="exalted", price_exalt=200.0, source="bootstrap",
        )
        # Unchanged price refresh must NOT bloat table.
        _seed_listing(
            repo, "s1", "l1", now=t0 + timedelta(hours=1),
            price_amount=200.0, price_currency="exalted", price_exalt=205.0, source="live",
        )
        # First price drop (200 -> 160).
        _seed_listing(
            repo, "s1", "l1", now=t0 + timedelta(hours=2),
            price_amount=160.0, price_currency="exalted", price_exalt=160.0, source="live",
        )
        # Currency change that drops exalt price (160 ex -> 1 divine = 150 ex).
        _seed_listing(
            repo, "s1", "l1", now=t0 + timedelta(hours=3),
            price_amount=1.0, price_currency="divine", price_exalt=150.0, source="live",
        )

        # Duplicate identical entry inside a single batch must only record once.
        repo.upsert_listings(
            "s1",
            [
                {
                    "listing_id": "batch_dup", "league": LEAGUE,
                    "price_amount": 50.0, "price_currency": "exalted", "price_exalt": 50.0,
                    "last_seen_at": _iso(t0), "source": "bootstrap",
                },
                {
                    "listing_id": "batch_dup", "league": LEAGUE,
                    "price_amount": 50.0, "price_currency": "exalted", "price_exalt": 50.0,
                    "last_seen_at": _iso(t0 + timedelta(minutes=5)), "source": "bootstrap",
                },
            ],
        )
        assert len(repo.get_listing_price_history("batch_dup", "s1")) == 1

        summary = repo.get_listing_price_history_summary("l1", search_id="s1")
        hist = summary["history"]
        assert len(hist) == 3
        assert [h["price_amount"] for h in hist] == [200.0, 160.0, 1.0]
        assert [h["price_currency"] for h in hist] == ["exalted", "exalted", "divine"]
        assert summary["price_drops_count"] == 2
        assert summary["initial_price_exalt"] == pytest.approx(200.0)
        assert summary["latest_price_exalt"] == pytest.approx(150.0)
        assert summary["total_drop_pct"] == pytest.approx(25.0)
    finally:
        repo.close()


def test_interval_censored_tts_bounds_and_verify_sold_preserves_last_verified(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "tts.db")
    try:
        repo.upsert_watchlist("s1", "S1", LEAGUE, "https://example.com/s1")
        t_idx = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)
        t_ver_present = t_idx + timedelta(hours=2)
        t_ver_gone = t_idx + timedelta(hours=8)

        _seed_listing(
            repo, "s1", "l1", now=t_idx,
            indexed_at=_iso(t_idx), price_amount=100.0, price_currency="exalted", price_exalt=100.0,
        )
        # First verify confirms present -> stamps last_verified_at = t_ver_present and logs price drop.
        r1 = repo.apply_verify_sold_results(
            "s1",
            [{"listing_id": "l1", "status": "present", "price_amount": 85.0, "price_currency": "exalted"}],
            _iso(t_ver_present),
        )
        assert r1["verified_present"] == 1
        with repo._lock, repo._tx() as conn:
            row1 = conn.execute(
                "SELECT last_verified_at, price_amount FROM listings WHERE search_id='s1' AND listing_id='l1'"
            ).fetchone()
        assert row1["last_verified_at"] == _iso(t_ver_present)
        assert row1["price_amount"] == pytest.approx(85.0)
        hist = repo.get_listing_price_history("l1", "s1")
        assert len(hist) == 2 and hist[-1]["source"] == "verify_sold"

        # Second verify confirms gone -> preserves last_verified_at (t_ver_present) for TTS interval!
        r2 = repo.apply_verify_sold_results(
            "s1",
            [{"listing_id": "l1", "status": "gone"}],
            _iso(t_ver_gone),
        )
        assert r2["verified_gone"] == 1
        bounds = repo.compute_listing_tts_bounds("s1", "l1")
        assert bounds["tts_lower_hours"] == pytest.approx(2.0)
        assert bounds["tts_upper_hours"] == pytest.approx(8.0)

        # Direct helper handles missing last_verified_at and clamps negatives to 0.
        assert compute_tts_bounds(_iso(t_idx), None, _iso(t_ver_gone)) == (None, pytest.approx(8.0))
        assert compute_tts_bounds(_iso(t_ver_gone), _iso(t_idx), _iso(t_idx)) == (0.0, 0.0)
    finally:
        repo.close()


def test_repriced_linking_72h_window_and_item_name_check(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "reprice72.db")
    try:
        now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
        now_iso = _iso(now)
        repo.upsert_watchlist("s1", "S1", LEAGUE, "https://example.com/s1", item_group="unique:liminal coil")

        # Active relist by same seller at higher price.
        _seed_listing(
            repo, "s1", "new_relist", now=now,
            price_exalt=150.0, account_name="Flipper", item_name="Liminal Coil",
        )
        # Gone 48h ago (within 72h) -> SHOULD link as repriced.
        _seed_listing(
            repo, "s1", "gone_48h", now=now,
            price_exalt=100.0, account_name="flipper", item_name="Liminal Coil",
            gone_at=_iso(now - timedelta(hours=48)),
        )
        # Gone 80h ago (outside 72h) -> must NOT link.
        _seed_listing(
            repo, "s1", "gone_80h", now=now,
            price_exalt=110.0, account_name="flipper", item_name="Liminal Coil",
            gone_at=_iso(now - timedelta(hours=80)),
        )
        # Gone 12h ago with DIFFERENT item_name -> must NOT link.
        _seed_listing(
            repo, "s1", "diff_name", now=now,
            price_exalt=120.0, account_name="flipper", item_name="Other Armor",
            gone_at=_iso(now - timedelta(hours=12)),
        )

        linked = repo.detect_and_link_repriced("s1", now_iso)
        assert linked == 1

        with repo._lock, repo._tx() as conn:
            rows = {
                str(r["listing_id"]): dict(r)
                for r in conn.execute("SELECT listing_id, lifecycle_status, repriced_to_id FROM listings WHERE search_id='s1'").fetchall()
            }
        assert rows["gone_48h"]["lifecycle_status"] == "repriced"
        assert rows["gone_48h"]["repriced_to_id"] == "new_relist"
        assert rows["gone_80h"]["repriced_to_id"] is None
        assert rows["diff_name"]["repriced_to_id"] is None
    finally:
        repo.close()


def test_bucket_velocity_splits_verified_gone_vs_removed_fast(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "split.db")
    try:
        now = datetime.now(timezone.utc)
        repo.upsert_watchlist("s1", "S1", LEAGUE, "https://example.com/s1", item_group="unique:liminal coil")

        _seed_listing(
            repo, "s1", "vg1", now=now, price_exalt=100.0,
            indexed_at=_iso(now - timedelta(hours=5)), gone_at=_iso(now - timedelta(hours=2)),
            lifecycle_status="gone_verified", sold_confidence=0.90, estimated_sold=True,
        )
        _seed_listing(
            repo, "s1", "vg2", now=now, price_exalt=120.0,
            indexed_at=_iso(now - timedelta(hours=6)), gone_at=_iso(now - timedelta(hours=3)),
            lifecycle_status="gone_verified", sold_confidence=0.65, estimated_sold=True,
        )
        _seed_listing(
            repo, "s1", "rf1", now=now, price_exalt=140.0,
            indexed_at=_iso(now - timedelta(hours=4)), gone_at=_iso(now - timedelta(hours=1)),
            lifecycle_status="removed_fast", sold_confidence=0.55, estimated_sold=True,
        )
        # Older than 24h -> excluded from 24h counters.
        _seed_listing(
            repo, "s1", "vg_old", now=now, price_exalt=160.0,
            indexed_at=_iso(now - timedelta(hours=50)), gone_at=_iso(now - timedelta(hours=48)),
            lifecycle_status="gone_verified", sold_confidence=0.90, estimated_sold=True,
        )
        # Repriced -> excluded.
        _seed_listing(
            repo, "s1", "rep", now=now, price_exalt=90.0,
            indexed_at=_iso(now - timedelta(hours=3)), gone_at=_iso(now - timedelta(hours=1)),
            lifecycle_status="repriced", sold_confidence=0.0, estimated_sold=False,
        )

        vel = repo.get_bucket_sales_velocity("s1")
        b = vel["skill0|sock2|corr0|enc:none"]
        assert b["sold_24h"] == 3
        assert b["verified_gone_24h"] == 2
        assert b["removed_fast_24h"] == 1
    finally:
        repo.close()


def test_api_listing_price_history_endpoint(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "api_ph.db")
    try:
        app = FastAPI()
        app.state.repo = repo
        app.include_router(api_router)

        repo.upsert_watchlist("s1", "S1", LEAGUE, "https://example.com/s1")
        repo.upsert_watchlist("s2", "S2", LEAGUE, "https://example.com/s2")
        t0 = datetime(2026, 12, 26, 8, 0, 0, tzinfo=timezone.utc)
        _seed_listing(repo, "s1", "item_x", now=t0, price_amount=100.0, price_currency="exalted", price_exalt=100.0)
        _seed_listing(repo, "s1", "item_x", now=t0 + timedelta(hours=1), price_amount=90.0, price_currency="exalted", price_exalt=90.0)
        _seed_listing(repo, "s1", "item_x", now=t0 + timedelta(hours=2), price_amount=75.0, price_currency="exalted", price_exalt=75.0)
        _seed_listing(repo, "s2", "item_x", now=t0 + timedelta(hours=3), price_amount=75.0, price_currency="exalted", price_exalt=75.0)

        with TestClient(app) as client:
            r = client.get("/api/listings/item_x/price-history?search_id=s1")
            assert r.status_code == 200
            body = r.json()
            assert body["listing_id"] == "item_x"
            assert len(body["history"]) == 3
            assert body["price_drops"] == 2
            assert body["total_drop_pct"] == pytest.approx(25.0)

            r_all = client.get("/api/listings/item_x/price-history")
            assert r_all.status_code == 200
            assert len(r_all.json()["history"]) == 4

            r_empty = client.get("/api/listings/unknown_id/price-history")
            assert r_empty.status_code == 200
            assert r_empty.json() == {
                "listing_id": "unknown_id",
                "history": [],
                "price_drops": 0,
                "total_drop_pct": None,
            }
    finally:
        repo.close()
