"""Unit tests for V2 sold lifecycle verification, repricing, velocity, API, and ML weighting."""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import SSEEventBus, router as api_router
from app.db.repository import Repository
from app.fx.providers import parse_poeninja_overview
from app.fx.service import FXService
from app.ml.quantile_model import _filter_clean_rows_with_weights, _sold_weight_mult, train_quantile_model
from app.schemas import ExtractedItem, ModelDiagnostics, ScoredHit, WatchlistConfig

LEAGUE = "Conquerors of Wraeclast"
FIXTURE_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "fx_poeninja_sample.json"


_CAPTURED_WEIGHTS: list[np.ndarray] = []


class _SpyReg:
    def fit(self, X: Any, y: Any, sample_weight: np.ndarray | None = None) -> _SpyReg:
        if sample_weight is not None:
            _CAPTURED_WEIGHTS.append(np.array(sample_weight, copy=True))
        return self

    def predict(self, X: Any) -> np.ndarray:
        return np.zeros(len(X), dtype=np.float64)


class _FakeProvider:
    name = "poe.ninja"

    def __init__(self, rates: dict[str, float], volumes: dict[str, float]) -> None:
        self._rates = rates
        self._volumes = volumes

    async def fetch_leagues(self, client: Any) -> list[dict[str, Any]]:
        return [{"name": LEAGUE, "id": LEAGUE}]

    async def resolve_league(self, client: Any, requested: str | None) -> str:
        return requested or LEAGUE

    async def fetch_rates(self, client: Any, league: str) -> tuple[dict[str, float], dict[str, float]]:
        return dict(self._rates), dict(self._volumes)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _make_feats(
    item_name: str = "Liminal Coil",
    account_name: str = "SellerA",
    skill: int = 0,
    sock: int = 2,
    corr: bool = False,
    encs: list[str] | None = None,
    mod_values: dict[str, float] | None = None,
) -> dict[str, Any]:
    return {
        "item_name": item_name,
        "base_type": "Chain Mail",
        "rarity": "unique",
        "identified": True,
        "account_name": account_name,
        "granted_skill_level": skill,
        "socket_count": sock,
        "corrupted": corr,
        "enchant_hashes": encs if encs is not None else [],
        "mod_values": mod_values if mod_values is not None else {"mod.life": 80.0},
    }


def _seed_listing(
    repo: Repository,
    search_id: str,
    listing_id: str,
    *,
    now: datetime,
    price_exalt: float | None = 100.0,
    price_amount: float | None = 100.0,
    price_currency: str | None = "exalted",
    has_buyout_fee: bool = True,
    indexed_at: str | None = None,
    first_seen_at: str | None = None,
    last_seen_at: str | None = None,
    gone_at: str | None = None,
    estimated_sold: bool = False,
    lifecycle_status: str = "active",
    last_verified_at: str | None = None,
    sold_confidence: float | None = None,
    repriced_to_id: str | None = None,
    item_name: str = "Liminal Coil",
    item_group: str = "unique:liminal coil",
    account_name: str = "SellerA",
    skill: int = 0,
    sock: int = 2,
    corr: bool = False,
    encs: list[str] | None = None,
    mod_values: dict[str, float] | None = None,
) -> None:
    feats = _make_feats(
        item_name=item_name,
        account_name=account_name,
        skill=skill,
        sock=sock,
        corr=corr,
        encs=encs,
        mod_values=mod_values,
    )
    ts = _iso(now)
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
            "fx_status": "ok",
            "has_buyout_fee": has_buyout_fee,
            "features": feats,
        },
    )
    with repo._lock, repo._tx() as conn:
        conn.execute(
            "UPDATE listings SET gone_at = ?, estimated_sold = ?, lifecycle_status = ?, "
            "last_verified_at = ?, sold_confidence = ?, repriced_to_id = ? "
            "WHERE search_id = ? AND listing_id = ?",
            (
                gone_at,
                1 if estimated_sold else 0,
                lifecycle_status,
                last_verified_at,
                sold_confidence,
                repriced_to_id,
                search_id,
                listing_id,
            ),
        )


def _seed_tier_event(repo: Repository, search_id: str, listing_id: str, tier: int, now: datetime) -> None:
    hit = ScoredHit(
        listing_id=listing_id,
        search_id=search_id,
        item_name="Liminal Coil",
        base_type="Chain Mail",
        listed_raw="100 exalted",
        listed_exalt=100.0,
        tier=tier,
        bucket_key="skill0|sock2|corr0|enc:none",
        received_at=_iso(now),
    )
    repo.save_live_event(hit, 100.0, "exalted", alert_dispatched=False)


def _build_api_app(tmp_path: Path) -> tuple[FastAPI, Repository]:
    repo = Repository(tmp_path / "sold_api.db")
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    rates, volumes = parse_poeninja_overview(fixture, LEAGUE)
    fx = FXService(repo, primary_provider=_FakeProvider(rates, volumes), fallback_provider=_FakeProvider(rates, volumes))
    app = FastAPI()
    app.state.repo = repo
    app.state.fx = fx
    app.state.sse_bus = SSEEventBus()
    app.include_router(api_router)
    return app, repo


def test_verify_candidates_ordering_and_exclusions(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "cand.db")
    now = datetime(2026, 12, 26, 6, 0, 0, tzinfo=timezone.utc)
    repo.upsert_watchlist("s1", "S1", LEAGUE, "https://example.com/s1")

    _seed_listing(repo, "s1", "act_recent", now=now, last_verified_at=_iso(now - timedelta(minutes=10)))
    _seed_listing(repo, "s1", "act_old", now=now, last_verified_at=_iso(now - timedelta(hours=5)))
    _seed_listing(repo, "s1", "act_null", now=now, last_verified_at=None, last_seen_at=_iso(now - timedelta(hours=1)))
    _seed_listing(repo, "s1", "tier_act", now=now, last_verified_at=_iso(now - timedelta(minutes=5)))
    _seed_listing(repo, "s1", "rem_fast", now=now, gone_at=_iso(now - timedelta(minutes=30)), lifecycle_status="removed_fast", estimated_sold=True, sold_confidence=0.55)
    _seed_listing(repo, "s1", "rem_slow", now=now, gone_at=_iso(now - timedelta(hours=10)), lifecycle_status="removed_slow", sold_confidence=0.15)
    _seed_listing(repo, "s1", "gone_ver", now=now, gone_at=_iso(now - timedelta(hours=2)), lifecycle_status="gone_verified", sold_confidence=0.90)
    _seed_listing(repo, "s1", "repriced_row", now=now, gone_at=_iso(now - timedelta(hours=1)), lifecycle_status="repriced", repriced_to_id="act_recent", sold_confidence=0.0)

    _seed_tier_event(repo, "s1", "tier_act", tier=2, now=now)
    _seed_tier_event(repo, "s1", "gone_ver", tier=3, now=now)
    _seed_tier_event(repo, "s1", "repriced_row", tier=3, now=now)
    _seed_tier_event(repo, "s1", "act_recent", tier=0, now=now)

    cands = repo.get_verify_candidates("s1", limit=10)
    assert [c["listing_id"] for c in cands] == ["rem_fast", "tier_act", "act_null", "act_old", "act_recent"]
    assert all(c["query_id"] == "s1" and c["search_id"] == "s1" for c in cands)
    assert len(repo.get_verify_candidates("s1", limit=2)) == 2
    assert repo.get_verify_candidates("s1", limit=0) == []
    repo.close()


def test_apply_verify_sold_present_and_gone_confidence_tiers(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "verify.db")
    now = datetime(2026, 12, 26, 6, 0, 0, tzinfo=timezone.utc)
    now_iso = _iso(now)
    repo.upsert_watchlist("s1", "S1", LEAGUE, "https://example.com/s1")

    # 6 priced rows so p40 = 40th percentile of [50, 100, 150, 200, 250, 300] = 150.0 (distinct sellers)
    _seed_listing(repo, "s1", "g_90", now=now, account_name="S_90", price_exalt=50.0, price_amount=50.0, has_buyout_fee=True, indexed_at=_iso(now - timedelta(hours=3)), gone_at=_iso(now - timedelta(hours=1)), lifecycle_status="removed_fast", estimated_sold=True, sold_confidence=0.55)
    _seed_listing(repo, "s1", "g_65_price", now=now, account_name="S_65p", price_exalt=200.0, price_amount=200.0, has_buyout_fee=True, indexed_at=_iso(now - timedelta(hours=2)))
    _seed_listing(repo, "s1", "g_65_age", now=now, account_name="S_65a", price_exalt=100.0, price_amount=100.0, has_buyout_fee=True, indexed_at=_iso(now - timedelta(hours=24)))
    _seed_listing(repo, "s1", "g_25_nobuy", now=now, account_name="S_25n", price_exalt=150.0, price_amount=150.0, has_buyout_fee=False, indexed_at=_iso(now - timedelta(hours=1)))
    _seed_listing(repo, "s1", "g_25_old", now=now, account_name="S_25o", price_exalt=250.0, price_amount=250.0, has_buyout_fee=True, indexed_at=_iso(now - timedelta(hours=72)))
    _seed_listing(repo, "s1", "p_resurrect", now=now, account_name="S_res", price_exalt=300.0, price_amount=300.0, gone_at=_iso(now - timedelta(hours=2)), lifecycle_status="gone_verified", sold_confidence=0.90, estimated_sold=True, repriced_to_id="x")

    summary = repo.apply_verify_sold_results(
        "s1",
        [
            {"listing_id": "g_90", "status": "gone"},
            {"listing_id": "g_65_price", "status": "gone"},
            {"listing_id": "g_65_age", "status": "gone"},
            {"listing_id": "g_25_nobuy", "status": "gone"},
            {"listing_id": "g_25_old", "status": "gone"},
            {"listing_id": "p_resurrect", "status": "present", "price_amount": 2, "price_currency": "divine"},
            {"listing_id": "missing_id", "status": "gone"},
        ],
        now_iso,
    )
    assert summary == {"verified_present": 1, "verified_gone": 5, "high_confidence_sold": 3, "repriced": 0}

    with repo._lock, repo._tx() as conn:
        rows = {str(r["listing_id"]): dict(r) for r in conn.execute("SELECT * FROM listings WHERE search_id = 's1'").fetchall()}

    assert rows["g_90"]["lifecycle_status"] == "gone_verified"
    assert rows["g_90"]["sold_confidence"] == pytest.approx(0.90)
    assert rows["g_90"]["estimated_sold"] == 1
    assert rows["g_90"]["gone_at"] == _iso(now - timedelta(hours=1))  # COALESCE preserved earlier gone_at
    assert rows["g_90"]["gone_verified_at"] == now_iso

    assert rows["g_65_price"]["sold_confidence"] == pytest.approx(0.65)
    assert rows["g_65_price"]["estimated_sold"] == 1
    assert rows["g_65_age"]["sold_confidence"] == pytest.approx(0.65)
    assert rows["g_65_age"]["estimated_sold"] == 1

    assert rows["g_25_nobuy"]["sold_confidence"] == pytest.approx(0.25)
    assert rows["g_25_nobuy"]["estimated_sold"] == 0
    assert rows["g_25_old"]["sold_confidence"] == pytest.approx(0.25)
    assert rows["g_25_old"]["estimated_sold"] == 0

    pr = rows["p_resurrect"]
    assert pr["lifecycle_status"] == "active"
    assert pr["gone_at"] is None
    assert pr["gone_verified_at"] is None
    assert pr["sold_confidence"] is None
    assert pr["estimated_sold"] == 0
    assert pr["repriced_to_id"] is None
    assert pr["last_verified_at"] == now_iso
    assert pr["price_amount"] == pytest.approx(2.0)
    assert pr["price_currency"] == "divine"

    # When < 5 priced rows exist, p40_threshold is None so buyout + <=6h qualifies for 0.90
    repo.upsert_watchlist("s2", "S2", LEAGUE, "https://example.com/s2")
    _seed_listing(repo, "s2", "solo", now=now, price_exalt=9999.0, has_buyout_fee=True, indexed_at=_iso(now - timedelta(hours=1)), item_group="search:s2")
    res2 = repo.apply_verify_sold_results("s2", [{"listing_id": "solo", "status": "gone"}], now_iso)
    assert res2 == {"verified_present": 0, "verified_gone": 1, "high_confidence_sold": 1, "repriced": 0}
    with repo._lock, repo._tx() as conn:
        solo_row = conn.execute("SELECT sold_confidence FROM listings WHERE search_id = 's2' AND listing_id = 'solo'").fetchone()
    assert solo_row["sold_confidence"] == pytest.approx(0.90)
    repo.close()


def test_detect_and_link_repriced_and_listings_repo_lifecycle(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "reprice.db")
    now = datetime(2026, 12, 26, 6, 0, 0, tzinfo=timezone.utc)
    now_iso = _iso(now)
    repo.upsert_watchlist("s1", "S1", LEAGUE, "https://example.com/s1", item_group="unique:liminal coil")
    repo.upsert_watchlist("s2", "S2", LEAGUE, "https://example.com/s2", item_group="unique:liminal coil")

    # Gone row in s1 re-listed in sibling s2 by same seller (case-insensitive) with identical rolls at higher price
    _seed_listing(repo, "s1", "old_1", now=now, price_exalt=100.0, account_name="FlipMaster", mod_values={"life": 88.0, "es": 40.0}, indexed_at=_iso(now - timedelta(hours=2)))
    _seed_listing(repo, "s2", "new_1", now=now, price_exalt=140.0, account_name="flipmaster", mod_values={"es": 40.0, "life": 88.0})
    # Non-matches: different seller, different rolls, same price, stale gone_at
    _seed_listing(repo, "s1", "other_seller", now=now, price_exalt=100.0, account_name="SomeoneElse", gone_at=_iso(now - timedelta(hours=1)), mod_values={"life": 88.0, "es": 40.0})
    _seed_listing(repo, "s1", "diff_mod", now=now, price_exalt=100.0, account_name="FlipMaster", gone_at=_iso(now - timedelta(hours=1)), mod_values={"life": 89.0, "es": 40.0})
    _seed_listing(repo, "s1", "same_price", now=now, price_exalt=140.0, account_name="FlipMaster", gone_at=_iso(now - timedelta(hours=1)), mod_values={"life": 88.0, "es": 40.0})
    _seed_listing(repo, "s1", "too_old", now=now, price_exalt=90.0, account_name="FlipMaster", gone_at=_iso(now - timedelta(hours=80)), mod_values={"life": 88.0, "es": 40.0})

    # Verify old_1 gone -> immediately linked to new_1 as repriced, so high_confidence_sold adjusts to 0
    res = repo.apply_verify_sold_results("s1", [{"listing_id": "old_1", "status": "gone"}], now_iso)
    assert res == {"verified_present": 0, "verified_gone": 1, "high_confidence_sold": 0, "repriced": 1}

    with repo._lock, repo._tx() as conn:
        rows = {str(r["listing_id"]): dict(r) for r in conn.execute("SELECT * FROM listings WHERE search_id = 's1'").fetchall()}
    assert rows["old_1"]["lifecycle_status"] == "repriced"
    assert rows["old_1"]["repriced_to_id"] == "new_1"
    assert rows["old_1"]["sold_confidence"] == pytest.approx(0.0)
    assert rows["old_1"]["estimated_sold"] == 0
    for non_match in ("other_seller", "diff_mod", "same_price", "too_old"):
        assert rows[non_match]["repriced_to_id"] is None

    # mark_missing_listings_gone sets removed_fast/0.55 & removed_slow/0.15 without downgrading gone_verified/repriced
    _seed_listing(repo, "s1", "keep", now=now, first_seen_at=_iso(now - timedelta(hours=1)))
    _seed_listing(repo, "s1", "fast_m", now=now, first_seen_at=_iso(now - timedelta(hours=2)), indexed_at=_iso(now - timedelta(hours=3)))
    _seed_listing(repo, "s1", "slow_m", now=now, first_seen_at=_iso(now - timedelta(hours=12)), indexed_at=_iso(now - timedelta(hours=13)))
    _seed_listing(repo, "s1", "gv_keep", now=now, gone_at=_iso(now - timedelta(hours=1)), lifecycle_status="gone_verified", sold_confidence=0.90, estimated_sold=True)
    marked, est_cnt = repo.mark_missing_listings_gone("s1", {"keep"}, now_iso)
    assert marked == 2 and est_cnt == 1

    train = {r["listing_id"]: r for r in repo.get_training_listings("s1")}
    assert "old_1" not in train  # repriced excluded
    assert train["fast_m"]["lifecycle_status"] == "removed_fast"
    assert train["fast_m"]["sold_confidence"] == pytest.approx(0.55)
    assert train["gv_keep"]["lifecycle_status"] == "gone_verified"
    assert train["gv_keep"]["sold_confidence"] == pytest.approx(0.90)

    # Reappear via upsert resets lifecycle fields
    repo.upsert_listing("s1", {"listing_id": "old_1", "price_exalt": 105.0, "fx_status": "ok", "has_buyout_fee": True})
    with repo._lock, repo._tx() as conn:
        reapp = conn.execute("SELECT lifecycle_status, gone_at, gone_verified_at, sold_confidence, repriced_to_id, estimated_sold FROM listings WHERE search_id = 's1' AND listing_id = 'old_1'").fetchone()
    assert tuple(reapp) == ("active", None, None, None, None, 0)
    repo.close()


def test_bucket_sales_velocity_and_watchlist_enrichment(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vel.db")
    now = datetime.now(timezone.utc)
    repo.upsert_watchlist("s1", "S1", LEAGUE, "https://example.com/s1", item_group="unique:liminal coil")

    # Bucket skill0|sock2|corr0|enc:none: 2 sold in 24h + 1 older sold (48h ago) + 1 repriced (excluded) + 1 removed_slow (excluded)
    _seed_listing(repo, "s1", "v1", now=now, price_exalt=100.0, indexed_at=_iso(now - timedelta(hours=6)), gone_at=_iso(now - timedelta(hours=2)), lifecycle_status="gone_verified", sold_confidence=0.90, estimated_sold=True)
    _seed_listing(repo, "s1", "v2", now=now, price_exalt=140.0, indexed_at=_iso(now - timedelta(hours=10)), gone_at=_iso(now - timedelta(hours=4)), lifecycle_status="removed_fast", sold_confidence=0.55, estimated_sold=True)
    _seed_listing(repo, "s1", "v3_old", now=now, price_exalt=180.0, indexed_at=_iso(now - timedelta(hours=56)), gone_at=_iso(now - timedelta(hours=48)), lifecycle_status="gone_verified", sold_confidence=0.65, estimated_sold=True)
    _seed_listing(repo, "s1", "v_rep", now=now, price_exalt=50.0, indexed_at=_iso(now - timedelta(hours=2)), gone_at=_iso(now - timedelta(hours=1)), lifecycle_status="repriced", sold_confidence=0.0)
    _seed_listing(repo, "s1", "v_slow", now=now, price_exalt=999.0, indexed_at=_iso(now - timedelta(hours=60)), gone_at=_iso(now - timedelta(hours=1)), lifecycle_status="removed_slow", sold_confidence=0.15)
    # Corrupted bucket lookup check (|vaal:good falls back to canonical skill0|sock2|corr1|enc:none)
    _seed_listing(repo, "s1", "vc1", now=now, corr=True, price_exalt=220.0, indexed_at=_iso(now - timedelta(hours=5)), gone_at=_iso(now - timedelta(hours=2)), lifecycle_status="gone_verified", sold_confidence=0.90, estimated_sold=True)

    vel = repo.get_bucket_sales_velocity("s1")
    b_clean = vel["skill0|sock2|corr0|enc:none"]
    assert b_clean["sold_24h"] == 2
    assert b_clean["median_time_to_sell_hours"] == pytest.approx(6.0, abs=0.05)  # median([4, 6, 8])
    assert b_clean["median_clearing_exalt"] == pytest.approx(140.0)

    # Save snapshot with clean and vaal-regime buckets and confirm get_watchlist/list_watchlists enrich them
    diag = ModelDiagnostics(
        sample_count=10,
        mode="dual",
        feature_schema={
            "diagnostics_extra": {
                "buckets": [
                    {"bucket_key": "skill0|sock2|corr0|enc:none", "sample_count": 5, "p20_exalt": 100.0, "p50_exalt": 130.0, "oof_sigma": 0.2},
                    {"bucket_key": "skill0|sock2|corr1|enc:none|vaal:good", "sample_count": 4, "p20_exalt": 200.0, "p50_exalt": 240.0, "oof_sigma": 0.25},
                ]
            }
        },
        trained_at=_iso(now),
    )
    repo.save_model_snapshot("s1", diag)
    wl = repo.get_watchlist("s1")
    assert wl is not None
    bmap = {b.bucket_key: b for b in wl.buckets}
    assert bmap["skill0|sock2|corr0|enc:none"].sold_24h == 2
    assert bmap["skill0|sock2|corr0|enc:none"].median_clearing_exalt == pytest.approx(140.0)
    assert bmap["skill0|sock2|corr1|enc:none|vaal:good"].sold_24h == 1
    assert bmap["skill0|sock2|corr1|enc:none|vaal:good"].median_clearing_exalt == pytest.approx(220.0)

    listed = repo.list_watchlists()
    assert listed[0].buckets[0].sold_24h == 2
    repo.close()


def test_sold_api_endpoints_and_cache_invalidation(tmp_path: Path) -> None:
    app, repo = _build_api_app(tmp_path)
    now = datetime.now(timezone.utc)
    repo.upsert_watchlist("s1", "S1", LEAGUE, "https://example.com/s1", item_group="unique:liminal coil")
    repo.upsert_watchlist("s2", "S2", LEAGUE, "https://example.com/s2", item_group="unique:liminal coil")
    _seed_listing(repo, "s1", "a1", now=now, account_name="SellerOne", price_exalt=100.0, price_amount=100.0, price_currency="exalted", gone_at=_iso(now - timedelta(hours=1)), lifecycle_status="removed_fast", estimated_sold=True, sold_confidence=0.55)
    _seed_listing(repo, "s1", "a2", now=now, account_name="SellerTwo", price_exalt=300.0, price_amount=300.0, price_currency="exalted")

    app.state.active_cache = {"s1": {"a2": {"listing_id": "a2"}}, "s2": {"b1": {"listing_id": "b1"}}, "other": {"z": {}}}

    with TestClient(app) as client:
        assert client.get("/api/watchlists/nope/verify-candidates").status_code == 404
        assert client.post("/api/watchlists/nope/verify-sold", json={"results": []}).status_code == 404

        rc = client.get("/api/watchlists/s1/verify-candidates?limit=10")
        assert rc.status_code == 200
        body = rc.json()
        assert body["search_id"] == "s1"
        assert [c["listing_id"] for c in body["candidates"]] == ["a1", "a2"]

        rv = client.post(
            "/api/watchlists/s1/verify-sold",
            json={
                "results": [
                    {"listing_id": "a1", "status": "gone"},
                    {"listing_id": "a2", "status": "present", "price_amount": 2, "price_currency": "divine"},
                ]
            },
        )
        assert rv.status_code == 200
        assert rv.json() == {"search_id": "s1", "verified_present": 1, "verified_gone": 1, "high_confidence_sold": 1, "repriced": 0}

    assert "s1" not in app.state.active_cache
    assert "s2" not in app.state.active_cache  # sibling invalidated
    assert "other" in app.state.active_cache
    with repo._lock, repo._tx() as conn:
        a2 = conn.execute("SELECT price_amount, price_currency, price_exalt, fx_status FROM listings WHERE search_id = 's1' AND listing_id = 'a2'").fetchone()
    assert a2["price_amount"] == pytest.approx(2.0)
    assert a2["price_currency"] == "divine"
    assert a2["price_exalt"] > 300.0  # re-normalized against fixture FX
    assert a2["fx_status"] == "ok"
    repo.close()


def test_quantile_model_sold_confidence_weighting_and_repriced_exclusion(tmp_path: Path) -> None:
    assert _sold_weight_mult({"lifecycle_status": "repriced", "sold_confidence": 0.9, "estimated_sold": True}) == pytest.approx(1.0)
    assert _sold_weight_mult({"lifecycle_status": "removed_slow", "sold_confidence": 0.15, "estimated_sold": True}) == pytest.approx(1.0)
    assert _sold_weight_mult({"lifecycle_status": "removed_fast", "sold_confidence": 0.55, "estimated_sold": True}) == pytest.approx(1.10)
    assert _sold_weight_mult({"lifecycle_status": "gone_verified", "sold_confidence": 0.98}) == pytest.approx(2.47)
    assert _sold_weight_mult({"lifecycle_status": "gone_verified", "sold_confidence": 0.90}) == pytest.approx(2.35)
    assert _sold_weight_mult({"lifecycle_status": "gone_verified", "sold_confidence": 0.65}) == pytest.approx(1.975)
    assert _sold_weight_mult({"lifecycle_status": "gone_verified", "sold_confidence": 0.25}) == pytest.approx(1.0)
    assert _sold_weight_mult({"lifecycle_status": "gone_verified", "sold_confidence": 1.2}) == pytest.approx(2.5)
    assert _sold_weight_mult({"lifecycle_status": None, "sold_confidence": None, "estimated_sold": True}) == pytest.approx(2.5)
    assert _sold_weight_mult({"lifecycle_status": "active", "sold_confidence": None, "estimated_sold": False}) == pytest.approx(1.0)

    now = datetime(2026, 12, 26, 6, 0, 0, tzinfo=timezone.utc)
    listings: list[dict[str, Any]] = []
    for i in range(25):
        item = ExtractedItem(
            listing_id=f"m{i}",
            item_name="Liminal Coil",
            base_type="Chain Mail",
            rarity="unique",
            indexed_at=_iso(now),
            age_hours=0.0,
            price_amount=100.0 + i * 2.0,
            price_currency="exalted",
            has_buyout_fee=True,
            mod_values={"mod.life": 50.0 + i},
        )
        row: dict[str, Any] = {
            "listing_id": item.listing_id,
            "indexed_at": item.indexed_at,
            "price_exalt": 100.0 + i * 2.0,
            "fx_status": "ok",
            "has_buyout_fee": True,
            "features": item.model_dump(),
            "lifecycle_status": "active",
            "gone_at": None,
            "sold_confidence": None,
            "estimated_sold": False,
        }
        if i == 0:
            row.update({"lifecycle_status": "gone_verified", "gone_at": _iso(now), "sold_confidence": 0.90, "estimated_sold": True})
        elif i == 1:
            row.update({"lifecycle_status": "removed_slow", "gone_at": _iso(now), "sold_confidence": 0.15, "estimated_sold": False})
        elif i == 2:
            row.update({"lifecycle_status": "repriced", "gone_at": _iso(now), "sold_confidence": 0.90, "estimated_sold": True})
        elif i == 3:
            row.update({"lifecycle_status": "removed_fast", "gone_at": _iso(now), "sold_confidence": 0.55, "estimated_sold": True})
        listings.append(row)

    kept, mults = _filter_clean_rows_with_weights(listings, True, {}, now)
    assert len(kept) == 24  # m2 (repriced with gone_at set) excluded
    assert mults[0] == pytest.approx(2.35)  # m0 gone_verified 0.90
    assert mults[1] == pytest.approx(1.0)   # m1 removed_slow no boost
    assert mults[2] == pytest.approx(1.10)  # m3 unverified removed_fast de-weighted

    _CAPTURED_WEIGHTS.clear()
    with patch("app.ml.quantile_model._make_regressor", side_effect=lambda *a, **kw: _SpyReg()):
        diag, _ = train_quantile_model("w_test", listings, models_dir=tmp_path, now=now)

    assert diag.mode == "dual"
    assert diag.sample_count == 24
    # Last two fits are final_q20 and final_q50 over full kept dataset
    final_w = _CAPTURED_WEIGHTS[-1]
    assert final_w[0] / final_w[3] == pytest.approx(2.35)
    assert final_w[1] / final_w[3] == pytest.approx(1.0)
    assert final_w[2] / final_w[3] == pytest.approx(1.10)
