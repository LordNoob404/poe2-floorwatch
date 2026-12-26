"""Unit tests for SQLite database, repository, FX providers/service, and FastAPI routes."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import SSEEventBus, router as api_router
from app.db.database import connect, init_db
from app.db.repository import Repository
from app.fx.providers import (
    Poe2ScoutProvider,
    parse_poe2scout_currencies,
    parse_poeninja_overview,
)
from app.fx.service import FXService, MIN_LIQUID_VOLUME_EXALT
from app.fx.slugs import canonicalize_slug, is_known_slug
from app.schemas import (
    AlertTestResponse,
    ExtractedItem,
    ModelDiagnostics,
    ModRollSummary,
    ScoredHit,
    TierThresholds,
    WatchlistConfig,
    WatchlistConfigPatch,
)

FIXTURE_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "fx_poeninja_sample.json"
LEAGUE = "Conquerors of Wraeclast"


def _load_poeninja_fixture() -> dict[str, Any]:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Lightweight mocks for FastAPI route tests
# ---------------------------------------------------------------------------


class FakeProvider:
    def __init__(
        self,
        name: str,
        rates: dict[str, float] | None = None,
        volumes: dict[str, float] | None = None,
        leagues: list[dict[str, Any]] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.name = name
        self._rates = rates or {}
        self._volumes = volumes or {}
        self._leagues = leagues or [{"name": LEAGUE, "id": LEAGUE}]
        self._error = error
        self.calls = 0

    async def fetch_leagues(self, client: Any) -> list[dict[str, Any]]:
        if self._error:
            raise self._error
        return self._leagues

    async def resolve_league(self, client: Any, requested: str | None) -> str:
        if self._error:
            raise self._error
        return requested or LEAGUE

    async def fetch_rates(
        self,
        client: Any,
        league: str,
    ) -> tuple[dict[str, float], dict[str, float]]:
        self.calls += 1
        if self._error:
            raise self._error
        return dict(self._rates), dict(self._volumes)


class MockExtractor:
    def extract(self, entry: dict[str, Any], now: datetime | None = None) -> ExtractedItem:
        price = entry.get("listing", {}).get("price") or {}
        acct = (entry.get("listing", {}).get("account") or {}).get("name")
        return ExtractedItem(
            listing_id=entry["id"],
            item_name=entry.get("item", {}).get("name", "Test Item"),
            base_type=entry.get("item", {}).get("baseType", "Test Base"),
            rarity=entry.get("item", {}).get("rarity", "unique"),
            indexed_at=entry.get("listing", {}).get("indexed", "2026-12-25T12:00:00Z"),
            age_hours=1.0,
            price_amount=price.get("amount"),
            price_currency=price.get("currency"),
            has_buyout_fee=bool(entry.get("listing", {}).get("fee")),
            ilvl=80,
            mod_values={"life": float(entry.get("item", {}).get("life", 50))},
            account_name=acct,
        )


class MockScorer:
    def __init__(self) -> None:
        self.tier_by_id: dict[str, int] = {}
        self.last_config: WatchlistConfig | None = None
        self.last_train_listings: list[dict[str, Any]] = []
        self.last_score_comparables: list[dict[str, Any]] = []
        self.evicted_ids: list[str] = []

    def evict(self, search_id: str) -> None:
        self.evicted_ids.append(search_id)

    def train(
        self,
        search_id: str,
        listings: list[dict[str, Any]],
        config: WatchlistConfig,
        instant_buyout_only: bool = True,
    ) -> ModelDiagnostics:
        self.last_config = config
        self.last_train_listings = list(listings)
        return ModelDiagnostics(
            sample_count=len(listings),
            mode="dual" if len(listings) >= 2 else "pareto_only",
            cv_pinball_loss=4.2,
            cv_mdape=0.11,
            cv_coverage=0.82,
            cv_skill_score=0.24,
            oof_sigma=0.18,
            cal_shift_log=0.03,
            feature_schema={"mods": ["life"]},
            artifact_path=None,
            trained_at="2026-12-25T12:00:00+00:00",
        )

    def score(
        self,
        search_id: str,
        extracted: ExtractedItem,
        listed_exalt: float | None,
        listed_raw: str,
        fx_status: str,
        config: WatchlistConfig,
        active_listings: list[dict[str, Any]],
        instant_buyout_only: bool = True,
    ) -> ScoredHit:
        tier = self.tier_by_id.get(extracted.listing_id, 0)
        self.last_score_comparables = list(active_listings)
        return ScoredHit(
            listing_id=extracted.listing_id,
            search_id=search_id,
            item_name=extracted.item_name,
            base_type=extracted.base_type,
            listed_raw=listed_raw,
            listed_exalt=listed_exalt,
            pareto_floor_exalt=150.0 if fx_status == "ok" else None,
            model_floor_exalt=140.0 if fx_status == "ok" else None,
            effective_floor_exalt=140.0 if fx_status == "ok" else None,
            discount_pct=0.35 if tier >= 1 else 0.0,
            abs_savings_exalt=40.0 if tier >= 1 else 0.0,
            roll_top_pct=4.5,
            tier=tier,
            mode="dual",
            bucket_key="unique|clean|s0",
            bucket_fallback=False,
            mod_summary=[ModRollSummary(label="Max Life", value=50.0, range=[40.0, 60.0], top_pct=50.0)],
            received_at="2026-12-25T12:05:00+00:00",
            new_market_high_roll=False,
            comparable_ids=[l["listing_id"] for l in active_listings],
            fx_status=fx_status,
            alert_dispatched=False,
        )


class MockAlerts:
    def __init__(self) -> None:
        self._muted = False
        self.dispatched_hits: list[tuple[ScoredHit, str | None]] = []

    async def dispatch(self, hit: ScoredHit, search_url: str | None = None) -> bool:
        if self._muted:
            return False
        self.dispatched_hits.append((hit, search_url))
        return True

    async def test_alert(self, tier: int) -> AlertTestResponse:
        return AlertTestResponse(dispatched=not self._muted, sound=f"tier{tier}.wav")

    def set_muted(self, muted: bool) -> None:
        self._muted = muted

    def is_muted(self) -> bool:
        return self._muted


def _build_test_app(tmp_path: Path, fx_service: FXService | None = None) -> tuple[FastAPI, Repository, MockScorer, MockAlerts, SSEEventBus]:
    db_path = tmp_path / "test_floorwatch.db"
    repo = Repository(db_path)
    if fx_service is None:
        rates, volumes = parse_poeninja_overview(_load_poeninja_fixture(), LEAGUE)
        provider = FakeProvider("poe.ninja", rates=rates, volumes=volumes)
        fx_service = FXService(repo, primary_provider=provider, fallback_provider=provider)
    scorer = MockScorer()
    alerts = MockAlerts()
    sse_bus = SSEEventBus()

    app = FastAPI()
    app.state.repo = repo
    app.state.fx = fx_service
    app.state.extractor = MockExtractor()
    app.state.scorer = scorer
    app.state.alerts = alerts
    app.state.sse_bus = sse_bus
    app.include_router(api_router)
    return app, repo, scorer, alerts, sse_bus


def _make_entry(
    listing_id: str,
    amount: float | None,
    currency: str | None,
    fee: bool = True,
    name: str = "Liminal Coil",
) -> dict[str, Any]:
    listing: dict[str, Any] = {"indexed": "2026-12-25T12:00:00Z"}
    if amount is not None and currency is not None:
        listing["price"] = {"amount": amount, "currency": currency}
    if fee:
        listing["fee"] = 100
    return {
        "id": listing_id,
        "item": {"name": name, "baseType": "Chain Mail", "rarity": "unique"},
        "listing": listing,
    }


# ---------------------------------------------------------------------------
# 1. Database Schema & WAL Mode Tests
# ---------------------------------------------------------------------------


def test_db_init_wal_fk_and_idempotency(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "floorwatch.db"
    init_db(db_path)
    init_db(db_path)  # idempotent second call

    conn = connect(db_path)
    try:
        journal = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(journal).lower() == "wal"

        fk = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        assert fk == 1

        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {
            "watchlists",
            "fx_rates",
            "listings",
            "model_snapshots",
            "live_events",
        }.issubset(tables)

        indexes = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert "idx_listings_search_fx" in indexes
        assert "idx_listings_search_gone" in indexes
        assert "idx_live_events_dedup" in indexes
        assert "idx_live_events_feed" in indexes

        listing_cols = {
            r["name"] for r in conn.execute("PRAGMA table_info(listings)").fetchall()
        }
        assert {"last_seen_at", "gone_at", "estimated_sold", "raw_json"}.issubset(listing_cols)

        # Foreign key enforcement check
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO listings (
                    listing_id, search_id, first_seen_at, last_seen_at, fx_status
                ) VALUES ('x', 'nonexistent', 't', 't', 'ok')
                """
            )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. Slugs & FX Provider Parsing Tests
# ---------------------------------------------------------------------------


def test_slug_canonicalization() -> None:
    assert canonicalize_slug("divine-orb") == "divine"
    assert canonicalize_slug("Divine Orb") == "divine"
    assert canonicalize_slug("div") == "divine"
    assert canonicalize_slug("exalt") == "exalted"
    assert canonicalize_slug("ex") == "exalted"
    assert canonicalize_slug("c") == "chaos"
    assert canonicalize_slug("orb-of-alchemy") == "alch"
    assert canonicalize_slug("gemcutters-prism") == "gcp"
    assert canonicalize_slug("Mirror Shard") == "mirror-shard"
    assert canonicalize_slug("artificers") == "artificers"
    assert canonicalize_slug("definitely-not-real-orb") is None
    assert canonicalize_slug(None) is None
    assert is_known_slug("divine")
    assert not is_known_slug("banana-orb")


def test_parse_poeninja_overview_live_fixture() -> None:
    payload = _load_poeninja_fixture()
    rates, volumes = parse_poeninja_overview(payload, LEAGUE)

    assert rates["exalted"] == pytest.approx(1.0)
    assert rates["divine"] == pytest.approx(351.0)
    assert rates["chaos"] == pytest.approx(0.03976 * 351.0, rel=1e-6)
    assert rates["alch"] == pytest.approx(0.003205 * 351.0, rel=1e-6)
    assert rates["annul"] == pytest.approx(0.3688 * 351.0, rel=1e-6)
    assert volumes["divine"] == pytest.approx(269750 * 351.0, rel=1e-6)
    # Regal shard is ultra-low liquidity in the live capture (< 50 exalt)
    assert volumes["regal-shard"] < MIN_LIQUID_VOLUME_EXALT


def test_parse_poeninja_overview_fallback_without_core_rates() -> None:
    payload = _load_poeninja_fixture()
    payload["core"]["rates"] = {}  # Force fallback to 1.0 / exalted line primaryValue
    rates, _ = parse_poeninja_overview(payload, LEAGUE)
    assert rates["exalted"] == pytest.approx(1.0)
    assert rates["divine"] == pytest.approx(1.0 / 0.002849, rel=1e-5)


def test_parse_poe2scout_currencies_pascal_case() -> None:
    payload = {
        "CurrentPage": 1,
        "Pages": 1,
        "Total": 3,
        "Items": [
            {"ApiId": "divine", "Text": "Divine Orb", "CurrentPrice": 340.0, "CurrentQuantity": 500},
            {"ApiId": "chaos", "Text": "Chaos Orb", "CurrentPrice": 14.0, "CurrentQuantity": 1000},
            {"ApiId": "regal-shard", "Text": "Regal Shard", "CurrentPrice": 0.2, "CurrentQuantity": 5},
        ],
    }
    rates, volumes = parse_poe2scout_currencies(payload, LEAGUE)
    assert rates["exalted"] == pytest.approx(1.0)
    assert rates["divine"] == pytest.approx(340.0)
    assert rates["chaos"] == pytest.approx(14.0)
    assert volumes["divine"] == pytest.approx(170000.0)
    assert volumes["regal-shard"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 3. FXService Fallback, Staleness, and Quarantine Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fx_service_fallback_and_offline_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FX_TTL_HOURS", "100")  # Should clamp to 24
    repo = Repository(tmp_path / "fx.db")
    primary = FakeProvider("poe.ninja", error=RuntimeError("poe.ninja down"))
    fallback = FakeProvider(
        "poe2scout",
        rates={"divine": 320.0, "chaos": 12.5, "regal-shard": 0.3},
        volumes={"divine": 5000.0, "chaos": 2000.0, "regal-shard": 10.0},
    )
    fx = FXService(repo, primary_provider=primary, fallback_provider=fallback)
    assert fx.ttl_hours == 24.0

    snap = await fx.refresh_if_stale(LEAGUE)
    assert snap.provider == "poe2scout"
    assert snap.stale is False
    assert snap.rates["divine"] == pytest.approx(320.0)
    assert primary.calls == 1
    assert fallback.calls == 1

    # Calling again while fresh should NOT hit providers
    snap2 = await fx.refresh_if_stale(LEAGUE)
    assert snap2.stale is False
    assert primary.calls == 1
    assert fallback.calls == 1

    # Now make both fail and force refresh -> must NOT raise, returns cached stale snapshot
    fx.primary_provider = FakeProvider("poe.ninja", error=RuntimeError("offline"))
    fx.fallback_provider = FakeProvider("poe2scout", error=RuntimeError("offline"))
    stale_snap = await fx.refresh_if_stale(LEAGUE, force=True)
    assert stale_snap.stale is True
    assert stale_snap.rates["divine"] == pytest.approx(320.0)


@pytest.mark.asyncio
async def test_fx_normalization_and_quarantine(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "norm.db")
    rates, volumes = parse_poeninja_overview(_load_poeninja_fixture(), LEAGUE)
    provider = FakeProvider("poe.ninja", rates=rates, volumes=volumes)
    fx = FXService(repo, primary_provider=provider, fallback_provider=None)
    await fx.refresh_if_stale(LEAGUE)

    # Normal conversions
    val, status = fx.normalize(LEAGUE, 2, "divine")
    assert status == "ok" and val == pytest.approx(702.0)

    val, status = fx.normalize(LEAGUE.lower(), 10, "exalt")
    assert status == "ok" and val == pytest.approx(10.0)

    val, status = fx.normalize(LEAGUE, 5, "Divine Orb")
    assert status == "ok" and val == pytest.approx(1755.0)

    # Low liquidity (< 50 exalt) -> quarantined
    val, status = fx.normalize(LEAGUE, 100, "regal-shard")
    assert val is None and status == "quarantined"

    # Unknown currency -> quarantined
    val, status = fx.normalize(LEAGUE, 10, "mystery-orb")
    assert val is None and status == "quarantined"

    # Missing price
    val, status = fx.normalize(LEAGUE, None, "divine")
    assert val is None and status == "missing_price"

    val, status = fx.normalize(LEAGUE, 10, None)
    assert val is None and status == "missing_price"


# ---------------------------------------------------------------------------
# 4. Repository Persistence & Idempotency Tests
# ---------------------------------------------------------------------------


def test_repository_listings_and_events_roundtrip(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "repo.db")
    repo.upsert_watchlist("s1", "Liminal Coil", LEAGUE, "https://www.pathofexile.com/trade2/search/poe2/s1")

    t1 = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    t2 = datetime.now(timezone.utc).isoformat()
    repo.upsert_listing(
        "s1",
        {
            "listing_id": "l1",
            "indexed_at": "2026-12-25T10:00:00Z",
            "first_seen_at": t1,
            "last_seen_at": t1,
            "price_amount": 2,
            "price_currency": "divine",
            "price_exalt": 702.0,
            "fx_status": "ok",
            "has_buyout_fee": True,
            "features": {"item_name": "Liminal Coil"},
            "raw": {"id": "l1"},
        },
    )
    # Re-upsert updates last_seen_at while preserving first_seen_at and raw price fields
    repo.upsert_listing(
        "s1",
        {
            "listing_id": "l1",
            "indexed_at": "2026-12-25T10:00:00Z",
            "first_seen_at": t2,
            "last_seen_at": t2,
            "price_amount": 2,
            "price_currency": "divine",
            "price_exalt": 702.0,
            "fx_status": "ok",
            "has_buyout_fee": True,
            "features": {"item_name": "Liminal Coil"},
            "raw": {"id": "l1"},
        },
    )
    # Non-buyout listing & quarantined listing
    repo.upsert_listing(
        "s1",
        {
            "listing_id": "l2",
            "price_amount": 50,
            "price_currency": "exalted",
            "price_exalt": 50.0,
            "fx_status": "ok",
            "has_buyout_fee": False,
        },
    )
    repo.upsert_listing(
        "s1",
        {
            "listing_id": "l3",
            "price_amount": 10,
            "price_currency": "regal-shard",
            "price_exalt": None,
            "fx_status": "quarantined",
            "has_buyout_fee": True,
        },
    )

    active_buyout = repo.get_active_listings("s1", instant_buyout_only=True)
    assert [r["listing_id"] for r in active_buyout] == ["l1"]
    assert active_buyout[0]["first_seen_at"] == t1
    assert active_buyout[0]["last_seen_at"] == t2
    assert active_buyout[0]["price_amount"] == 2
    assert active_buyout[0]["price_currency"] == "divine"
    assert active_buyout[0]["features"] == {"item_name": "Liminal Coil"}

    active_all = repo.get_active_listings("s1", instant_buyout_only=False)
    assert {r["listing_id"] for r in active_all} == {"l1", "l2"}

    hit = ScoredHit(
        listing_id="l1",
        search_id="s1",
        item_name="Liminal Coil",
        base_type="Chain Mail",
        listed_raw="2 divine",
        listed_exalt=702.0,
        pareto_floor_exalt=900.0,
        model_floor_exalt=850.0,
        effective_floor_exalt=850.0,
        discount_pct=0.174,
        abs_savings_exalt=148.0,
        roll_top_pct=3.0,
        tier=2,
        mode="dual",
        bucket_key="unique|clean|s0",
        bucket_fallback=False,
        mod_summary=[ModRollSummary(label="Life", value=80, range=[60, 85], top_pct=80.0)],
        received_at=t2,
        new_market_high_roll=True,
        comparable_ids=["c1", "c2"],
        fx_status="ok",
        alert_dispatched=True,
    )
    assert repo.save_live_event(hit, 2, "divine", alert_dispatched=True) is True
    # Duplicate ON CONFLICT DO UPDATE updates in place without creating a second row
    assert repo.save_live_event(hit, 2, "divine", alert_dispatched=False) is True
    assert repo.get_last_alerted_price("s1", "l1") == pytest.approx(702.0)

    events = repo.list_events(search_id="s1", min_tier=2, limit=10)
    assert len(events) == 1
    assert events[0] == hit


# ---------------------------------------------------------------------------
# 5. API Routes, Dedup, and SSEEventBus Tests
# ---------------------------------------------------------------------------


def test_api_routes_bootstrap_live_hit_dedup_config_fx_alerts(tmp_path: Path) -> None:
    app, repo, scorer, alerts, sse_bus = _build_test_app(tmp_path)
    sub_queue = sse_bus.subscribe()

    with TestClient(app) as client:
        # Health before bootstrap
        r = client.get("/api/health")
        assert r.status_code == 200
        assert r.json()["status"] == "ok"
        assert r.json()["watchlists"] == 0

        # Bootstrap watchlist with 1 exalted, 1 divine, 1 quarantined regal-shard, 1 missing price
        boot_resp = client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": "abc123",
                "label": "Liminal Coil",
                "league": LEAGUE,
                "search_url": "https://www.pathofexile.com/trade2/search/poe2/abc123",
                "instant_buyout_only": True,
                "items": [
                    _make_entry("b1", 100, "exalted"),
                    _make_entry("b2", 1, "divine"),
                    _make_entry("b3", 5, "regal-shard"),
                    _make_entry("b4", None, None),
                ],
            },
        )
        assert boot_resp.status_code == 200
        body = boot_resp.json()
        assert body["search_id"] == "abc123"
        assert body["ingested"] == 4
        assert body["quarantined"] == 1
        assert body["model_mode"] == "dual"
        assert body["cv_mdape"] == pytest.approx(0.11)

        # SSE received bootstrap_done
        msg = sub_queue.get_nowait()
        assert msg["event"] == "bootstrap_done"
        assert msg["data"]["search_id"] == "abc123"

        # Watchlists endpoint joins model diagnostics
        wls = client.get("/api/watchlists").json()
        assert len(wls) == 1
        assert wls[0]["model_mode"] == "dual"
        assert wls[0]["listing_count"] == 4
        assert wls[0]["model_sample_count"] == 2

        # PATCH config
        patch_resp = client.patch(
            "/api/watchlists/abc123/config",
            json={
                "label": "Liminal Coil (Edited)",
                "min_savings_exalt": 25.0,
                "polarity_overrides": {"life": "higher"},
                "tiers": TierThresholds(t1_discount_pct=0.18).model_dump(),
            },
        )
        assert patch_resp.status_code == 200
        patched = patch_resp.json()
        assert patched["label"] == "Liminal Coil (Edited)"
        assert patched["config"]["min_savings_exalt"] == 25.0
        assert patched["config"]["polarity_overrides"] == {"life": "higher"}
        assert patched["config"]["tiers"]["t1_discount_pct"] == pytest.approx(0.18)

        assert client.patch("/api/watchlists/missing/config", json={"label": "x"}).status_code == 404

        # Live hit: Tier 0 never dispatches alerts
        scorer.tier_by_id["h0"] = 0
        r0 = client.post(
            "/api/watchlists/abc123/live-hit",
            json={"league": LEAGUE, "search_url": "https://example.com", "items": [_make_entry("h0", 200, "exalted")]},
        )
        assert r0.status_code == 200
        assert r0.json()["results"][0]["alert_dispatched"] is False
        assert len(alerts.dispatched_hits) == 0

        # Live hit: Tier 2 at 100 ex -> dispatches
        scorer.tier_by_id["h1"] = 2
        r1 = client.post(
            "/api/watchlists/abc123/live-hit",
            json={"league": LEAGUE, "search_url": "https://example.com", "items": [_make_entry("h1", 100, "exalted")]},
        )
        assert r1.status_code == 200
        assert r1.json()["results"][0]["alert_dispatched"] is True
        assert len(alerts.dispatched_hits) == 1

        # Exact duplicate hit -> suppressed, no IntegrityError
        r_dup = client.post(
            "/api/watchlists/abc123/live-hit",
            json={"league": LEAGUE, "search_url": "https://example.com", "items": [_make_entry("h1", 100, "exalted")]},
        )
        assert r_dup.status_code == 200
        assert r_dup.json()["results"][0]["alert_dispatched"] is False
        assert len(alerts.dispatched_hits) == 1

        # Small drop (< 5%: 100 -> 96) -> suppressed
        r_small = client.post(
            "/api/watchlists/abc123/live-hit",
            json={"league": LEAGUE, "search_url": "https://example.com", "items": [_make_entry("h1", 96, "exalted")]},
        )
        assert r_small.status_code == 200
        assert r_small.json()["results"][0]["alert_dispatched"] is False
        assert len(alerts.dispatched_hits) == 1

        # Meaningful drop (>= 5%: 100 -> 95) -> re-alerts!
        r_drop = client.post(
            "/api/watchlists/abc123/live-hit",
            json={"league": LEAGUE, "search_url": "https://example.com", "items": [_make_entry("h1", 95, "exalted")]},
        )
        assert r_drop.status_code == 200
        assert r_drop.json()["results"][0]["alert_dispatched"] is True
        assert len(alerts.dispatched_hits) == 2

        # Unknown watchlist -> 404
        assert (
            client.post(
                "/api/watchlists/nope/live-hit",
                json={"league": LEAGUE, "search_url": "https://example.com", "items": []},
            ).status_code
            == 404
        )

        # Events endpoint filtering & ordering
        all_events = client.get("/api/events?search_id=abc123").json()
        assert len(all_events) == 4  # h0, h1@100, h1@96, h1@95 (dup ignored)
        assert all_events[0]["listed_exalt"] == pytest.approx(95.0)
        tier2_events = client.get("/api/events?search_id=abc123&min_tier=2&limit=2").json()
        assert len(tier2_events) == 2
        assert all(ev["tier"] >= 2 for ev in tier2_events)

        # FX endpoints
        fx_get = client.get(f"/api/fx?league={LEAGUE}")
        assert fx_get.status_code == 200
        assert fx_get.json()["rates"]["divine"] == pytest.approx(351.0)

        fx_ref = client.post("/api/fx/refresh", json={"league": LEAGUE})
        assert fx_ref.status_code == 200
        assert fx_ref.json()["stale"] is False

        # Alerts endpoints
        assert client.get("/api/alerts/status").json() == {"muted": False}
        assert client.post("/api/alerts/test", json={"tier": 3}).json() == {
            "dispatched": True,
            "sound": "tier3.wav",
        }
        assert client.post("/api/alerts/mute", json={"muted": True}).json() == {"muted": True}
        assert client.get("/api/alerts/status").json() == {"muted": True}
        assert client.post("/api/alerts/test", json={"tier": 1}).json() == {
            "dispatched": False,
            "sound": "tier1.wav",
        }

    # Verify SSEEventBus received live_hit & fx_updated events
    emitted_types = []
    while not sub_queue.empty():
        emitted_types.append(sub_queue.get_nowait()["event"])
    assert "live_hit" in emitted_types
    assert "fx_updated" in emitted_types

    sse_bus.unsubscribe(sub_queue)


@pytest.mark.asyncio
async def test_sse_event_bus_overflow_and_unsubscribe() -> None:
    bus = SSEEventBus(max_queue_size=2)
    q = bus.subscribe()
    bus.publish("live_hit", {"n": 1})
    bus.publish("live_hit", {"n": 2})
    bus.publish("live_hit", {"n": 3})  # drops oldest (1)
    assert q.get_nowait()["data"]["n"] == 2
    assert q.get_nowait()["data"]["n"] == 3
    bus.unsubscribe(q)
    bus.publish("live_hit", {"n": 4})
    assert q.empty()


# ---------------------------------------------------------------------------
# 6. V1.1 Enhancement Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_poe2scout_multipage_pagination_and_cap() -> None:
    requested_pages: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = request.url.params.get("page")
        requested_pages.append(page)
        if page is None or page == "1":
            return httpx.Response(
                200,
                json={
                    "CurrentPage": 1,
                    "Pages": 2,
                    "Total": 2,
                    "Items": [
                        {
                            "ApiId": "divine",
                            "Text": "Divine Orb",
                            "CurrentPrice": 350.0,
                            "CurrentQuantity": 100,
                        }
                    ],
                },
            )
        if page == "2":
            return httpx.Response(
                200,
                json={
                    "CurrentPage": 2,
                    "Pages": 2,
                    "Total": 2,
                    "Items": [
                        {
                            "ApiId": "chaos",
                            "Text": "Chaos Orb",
                            "CurrentPrice": 14.0,
                            "CurrentQuantity": 500,
                        }
                    ],
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    provider = Poe2ScoutProvider()
    async with httpx.AsyncClient(transport=transport) as client:
        rates, volumes = await provider.fetch_rates(client, LEAGUE)

    assert requested_pages == [None, "2"]
    assert rates["exalted"] == pytest.approx(1.0)
    assert rates["divine"] == pytest.approx(350.0)
    assert rates["chaos"] == pytest.approx(14.0)
    assert volumes["chaos"] == pytest.approx(7000.0)

    # Verify page cap at 5 when server advertises Pages: 12
    cap_pages: list[str | None] = []

    def cap_handler(request: httpx.Request) -> httpx.Response:
        page = request.url.params.get("page")
        cap_pages.append(page)
        return httpx.Response(
            200,
            json={
                "CurrentPage": int(page) if page else 1,
                "Pages": 12,
                "Total": 1200,
                "Items": [
                    {
                        "ApiId": "divine",
                        "Text": "Divine Orb",
                        "CurrentPrice": 350.0,
                        "CurrentQuantity": 100,
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(cap_handler)) as client:
        await provider.fetch_rates(client, LEAGUE)

    assert cap_pages == [None, "2", "3", "4", "5"]


@pytest.mark.asyncio
async def test_fx_no_cross_league_fallback_and_serialized_refresh(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "fx_v11.db")

    class SlowProvider(FakeProvider):
        async def fetch_rates(
            self,
            client: Any,
            league: str,
        ) -> tuple[dict[str, float], dict[str, float]]:
            await asyncio.sleep(0.05)
            return await super().fetch_rates(client, league)

    provider = SlowProvider(
        "poe.ninja",
        rates={"divine": 350.0, "chaos": 15.0},
        volumes={"divine": 10000.0, "chaos": 5000.0},
    )
    fx = FXService(repo, primary_provider=provider, fallback_provider=None)

    # Concurrent refreshes should serialize cleanly and hit provider exactly once
    snaps = await asyncio.gather(
        fx.refresh_if_stale("Standard"),
        fx.refresh_if_stale("Standard"),
        fx.refresh_if_stale("Standard"),
    )
    assert provider.calls == 1
    assert all(s.league == "Standard" and not s.stale for s in snaps)

    # Cached league normalizes properly
    val, status = fx.normalize("Standard", 2, "divine")
    assert status == "ok" and val == pytest.approx(700.0)

    # Uncached challenge league MUST NOT reuse Standard rates
    val_other, status_other = fx.normalize("Dawn of the Hunt", 2, "divine")
    assert val_other is None
    assert status_other == "quarantined"

    # Exalted stays 1:1 even without league FX cache
    val_ex, status_ex = fx.normalize("Dawn of the Hunt", 12, "exalted")
    assert status_ex == "ok" and val_ex == pytest.approx(12.0)


def test_v11_passive_gating_batch_dedup_cache_and_diagnostics_roundtrip(tmp_path: Path) -> None:
    app, repo, scorer, alerts, sse_bus = _build_test_app(tmp_path)

    with TestClient(app) as client:
        # Bootstrap with 2 items
        boot = client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": "v11",
                "label": "Alpha's Howl",
                "league": LEAGUE,
                "search_url": "https://www.pathofexile.com/trade2/search/poe2/v11",
                "instant_buyout_only": True,
                "items": [
                    _make_entry("b1", 100, "exalted"),
                    _make_entry("b2", 1, "divine"),
                ],
            },
        )
        assert boot.status_code == 200

        # WatchlistSummary exposes V1.1 CV diagnostics stored in feature_schema_json
        wls = client.get("/api/watchlists").json()
        wl = next(w for w in wls if w["search_id"] == "v11")
        assert wl["cv_coverage"] == pytest.approx(0.82)
        assert wl["cv_skill_score"] == pytest.approx(0.24)
        assert wl["oof_sigma"] == pytest.approx(0.18)
        assert set(app.state.active_cache["v11"].keys()) == {"b1", "b2"}

        # Passive hit scores & persists with source="passive" but does NOT alert when alert_on_passive=False
        scorer.tier_by_id["p1"] = 2
        r_passive = client.post(
            "/api/watchlists/v11/live-hit",
            json={
                "league": LEAGUE,
                "search_url": "https://example.com",
                "source": "passive",
                "items": [_make_entry("p1", 80, "exalted")],
            },
        )
        assert r_passive.status_code == 200
        hit_p1 = r_passive.json()["results"][0]
        assert hit_p1["source"] == "passive"
        assert hit_p1["alert_dispatched"] is False
        assert len(alerts.dispatched_hits) == 0

        # Patch alert_on_passive=True and min_snr_sigma
        patch = client.patch(
            "/api/watchlists/v11/config",
            json={"alert_on_passive": True, "min_snr_sigma": 2.0},
        )
        assert patch.status_code == 200
        assert patch.json()["config"]["alert_on_passive"] is True
        assert patch.json()["config"]["min_snr_sigma"] == pytest.approx(2.0)

        # Now passive hit dispatches alert
        scorer.tier_by_id["p2"] = 2
        r_passive2 = client.post(
            "/api/watchlists/v11/live-hit",
            json={
                "league": LEAGUE,
                "search_url": "https://example.com",
                "source": "passive",
                "items": [_make_entry("p2", 80, "exalted")],
            },
        )
        assert r_passive2.status_code == 200
        assert r_passive2.json()["results"][0]["alert_dispatched"] is True
        assert len(alerts.dispatched_hits) == 1

        # Multi-item batch dedup within the SAME request:
        # dup1@100 alerts, dup1@98 (<5% drop) suppressed, dup1@90 (>=5% drop) re-alerts
        scorer.tier_by_id["dup1"] = 2
        r_batch = client.post(
            "/api/watchlists/v11/live-hit",
            json={
                "league": LEAGUE,
                "search_url": "https://example.com",
                "source": "live",
                "items": [
                    _make_entry("dup1", 100, "exalted"),
                    _make_entry("dup1", 98, "exalted"),
                    _make_entry("dup1", 90, "exalted"),
                ],
            },
        )
        assert r_batch.status_code == 200
        batch_flags = [h["alert_dispatched"] for h in r_batch.json()["results"]]
        assert batch_flags == [True, False, True]
        assert len(alerts.dispatched_hits) == 3

        # active_cache was updated incrementally with ok buyout items (b1, b2, p1, p2, dup1)
        assert set(app.state.active_cache["v11"].keys()) == {"b1", "b2", "p1", "p2", "dup1"}

        # Patching instant_buyout_only invalidates active_cache
        patch_bo = client.patch(
            "/api/watchlists/v11/config",
            json={"instant_buyout_only": False},
        )
        assert patch_bo.status_code == 200
        assert "v11" not in app.state.active_cache

        # Events endpoint round-trips V1.1 fields
        events = client.get("/api/events?search_id=v11&limit=10").json()
        assert any(e["source"] == "passive" for e in events)
        assert any(e["source"] == "live" for e in events)


def test_v11_scored_hit_fields_roundtrip_and_batch_dedup(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "repo_v11.db")
    repo.upsert_watchlist("s1", "Item", LEAGUE, "https://example.com/s1")
    now = datetime.now(timezone.utc).isoformat()

    hit = ScoredHit(
        listing_id="l1",
        search_id="s1",
        item_name="Item",
        base_type="Base",
        listed_raw="100 exalted",
        listed_exalt=100.0,
        pareto_floor_exalt=150.0,
        model_floor_exalt=140.0,
        model_median_exalt=180.0,
        spread_ratio=1.28,
        effective_floor_exalt=140.0,
        discount_pct=0.28,
        abs_savings_exalt=40.0,
        roll_top_pct=5.0,
        tier=2,
        mode="dual",
        bucket_key="skill0|sock0|corr0|enc:none",
        bucket_fallback=False,
        pareto_soft=True,
        pareto_outlier_trimmed=True,
        snr_sigma=2.3,
        source="passive",
        received_at=now,
        fx_status="ok",
        alert_dispatched=True,
    )
    inserted = repo.save_live_events([(hit, 100.0, "exalted", True)])
    assert inserted == 1

    # Duplicate updates in place without creating a second row or clearing alert_dispatched
    updated = repo.save_live_events([(hit, 100.0, "exalted", False)])
    assert updated == 1

    events = repo.list_events(search_id="s1")
    assert len(events) == 1
    assert events[0] == hit

    # Batch get_last_alerted_prices returns most recent alerted price per ID
    assert repo.get_last_alerted_prices("s1", []) == {}
    assert repo.get_last_alerted_prices("s1", ["l1", "l1", "missing"]) == {"l1": 100.0}

    # Older event with higher price shouldn't override newer alerted price
    hit_drop = hit.model_copy(update={"listed_exalt": 90.0, "listed_raw": "90 exalted"})
    repo.save_live_events([(hit_drop, 90.0, "exalted", True)])
    assert repo.get_last_alerted_prices("s1", ["l1"]) == {"l1": 90.0}


def test_bootstrap_renormalizes_stored_listings_on_fx_change(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "renorm.db")
    provider = FakeProvider(
        "poe.ninja",
        rates={"divine": 300.0},
        volumes={"divine": 50000.0},
    )
    fx = FXService(repo, primary_provider=provider, fallback_provider=None)
    scorer = MockScorer()
    app = FastAPI()
    app.state.repo = repo
    app.state.fx = fx
    app.state.extractor = MockExtractor()
    app.state.scorer = scorer
    app.state.alerts = MockAlerts()
    app.state.sse_bus = SSEEventBus()
    app.include_router(api_router)

    with TestClient(app) as client:
        # First bootstrap at 1 divine = 300 ex
        r1 = client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": "fxdrift",
                "label": "Drift Test",
                "league": LEAGUE,
                "search_url": "https://example.com/fxdrift",
                "instant_buyout_only": True,
                "items": [_make_entry("old_div", 2, "divine")],
            },
        )
        assert r1.status_code == 200
        active1 = repo.get_active_listings("fxdrift", include_raw=False)
        assert active1[0]["price_exalt"] == pytest.approx(600.0)

        # FX moves to 1 divine = 450 ex and force refresh
        provider._rates["divine"] = 450.0
        assert client.post("/api/fx/refresh", json={"league": LEAGUE}).status_code == 200

        # Second bootstrap sends a different item; old_div must be re-normalized to 900 ex before training
        r2 = client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": "fxdrift",
                "label": "Drift Test",
                "league": LEAGUE,
                "search_url": "https://example.com/fxdrift",
                "instant_buyout_only": True,
                "items": [_make_entry("new_ex", 100, "exalted")],
            },
        )
        assert r2.status_code == 200
        by_id = {row["listing_id"]: row for row in scorer.last_train_listings}
        assert by_id["old_div"]["price_exalt"] == pytest.approx(900.0)
        assert by_id["new_ex"]["price_exalt"] == pytest.approx(100.0)


# ---------------------------------------------------------------------------
# 7. V1.2 / V1.3 Enhancement Tests
# ---------------------------------------------------------------------------


def test_v12_passive_then_live_dedup_upgrades_and_suppresses_realert(tmp_path: Path) -> None:
    app, repo, scorer, alerts, sse_bus = _build_test_app(tmp_path)

    with TestClient(app) as client:
        client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": "dedup12",
                "label": "Dedup Test",
                "league": LEAGUE,
                "search_url": "https://example.com/dedup12",
                "instant_buyout_only": True,
                "items": [_make_entry("b1", 200, "exalted")],
            },
        )
        scorer.tier_by_id["p_to_l"] = 2

        # 1. Passive hit arrives first -> saved with alert_dispatched=0
        r_passive = client.post(
            "/api/watchlists/dedup12/live-hit",
            json={
                "league": LEAGUE,
                "search_url": "https://example.com/dedup12",
                "source": "passive",
                "items": [_make_entry("p_to_l", 100, "exalted")],
            },
        )
        assert r_passive.status_code == 200
        assert r_passive.json()["results"][0]["alert_dispatched"] is False
        assert len(alerts.dispatched_hits) == 0

        # 2. Same listing/price arrives via live -> alerts AND upgrades alert_dispatched 0 -> 1
        r_live1 = client.post(
            "/api/watchlists/dedup12/live-hit",
            json={
                "league": LEAGUE,
                "search_url": "https://example.com/dedup12",
                "source": "live",
                "items": [_make_entry("p_to_l", 100, "exalted")],
            },
        )
        assert r_live1.status_code == 200
        assert r_live1.json()["results"][0]["alert_dispatched"] is True
        assert len(alerts.dispatched_hits) == 1
        assert repo.get_last_alerted_price("dedup12", "p_to_l") == pytest.approx(100.0)

        # 3. Same listing/price arrives via live again -> MUST NOT re-alert!
        r_live2 = client.post(
            "/api/watchlists/dedup12/live-hit",
            json={
                "league": LEAGUE,
                "search_url": "https://example.com/dedup12",
                "source": "live",
                "items": [_make_entry("p_to_l", 100, "exalted")],
            },
        )
        assert r_live2.status_code == 200
        assert r_live2.json()["results"][0]["alert_dispatched"] is False
        assert len(alerts.dispatched_hits) == 1

        # Only one row exists in live_events and its alert_dispatched remains True
        events = repo.list_events(search_id="dedup12")
        assert len(events) == 1
        assert events[0].alert_dispatched is True
        assert events[0].source == "live"


def test_v12_disappearance_sold_tracking_and_reappear(tmp_path: Path) -> None:
    app, repo, scorer, alerts, sse_bus = _build_test_app(tmp_path)
    now = datetime.now(timezone.utc)
    recent_iso = (now - timedelta(hours=2)).isoformat()
    old_seen_iso = (now - timedelta(hours=12)).isoformat()
    stale_idx_iso = (now - timedelta(hours=400)).isoformat()

    with TestClient(app) as client:
        # Bootstrap seeds b1 (recent), b2 (will be aged first_seen_at > 6h), b3 (stays), b4 (stale indexed_at)
        b4 = _make_entry("b4", 100, "exalted")
        b4["listing"]["indexed"] = stale_idx_iso
        client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": "gone_test",
                "label": "Gone Test",
                "league": LEAGUE,
                "search_url": "https://example.com/gone_test",
                "instant_buyout_only": True,
                "items": [
                    _make_entry("b1", 100, "exalted"),
                    _make_entry("b2", 110, "exalted"),
                    _make_entry("b3", 120, "exalted"),
                    b4,
                ],
            },
        )

        # Backdate b1 first_seen_at to 2h ago (<=6h -> estimated_sold=1) and b2 to 12h ago (>6h -> estimated_sold=0)
        with repo._lock, repo._tx() as conn:
            conn.execute(
                "UPDATE listings SET first_seen_at = ? WHERE search_id = 'gone_test' AND listing_id = 'b1'",
                (recent_iso,),
            )
            conn.execute(
                "UPDATE listings SET first_seen_at = ? WHERE search_id = 'gone_test' AND listing_id = 'b2'",
                (old_seen_iso,),
            )

        # Second bootstrap reports all_result_ids=["b3"] so b1, b2, b4 are missing
        client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": "gone_test",
                "label": "Gone Test",
                "league": LEAGUE,
                "search_url": "https://example.com/gone_test",
                "instant_buyout_only": True,
                "items": [_make_entry("b3", 120, "exalted")],
                "all_result_ids": ["b3"],
            },
        )

        # active_cache only contains active (non-gone) b3
        assert set(app.state.active_cache["gone_test"].keys()) == {"b3"}

        # get_training_listings includes b3 (active) + b1 (estimated_sold=True); excludes b2 (gone>6h) and b4 (stale)
        train_rows = {r["listing_id"]: r for r in repo.get_training_listings("gone_test")}
        assert set(train_rows.keys()) == {"b1", "b3"}
        assert train_rows["b1"]["estimated_sold"] is True
        assert train_rows["b1"]["gone_at"] is not None
        assert train_rows["b3"]["estimated_sold"] is False
        assert train_rows["b3"]["gone_at"] is None

        # Verify scorer.train received b1 with estimated_sold=True
        trained_ids = {r["listing_id"] for r in scorer.last_train_listings}
        assert trained_ids == {"b1", "b3"}

        # When b2 reappears on upsert, gone_at resets to NULL and estimated_sold resets to 0
        repo.upsert_listing(
            "gone_test",
            {
                "listing_id": "b2",
                "indexed_at": recent_iso,
                "price_amount": 110,
                "price_currency": "exalted",
                "price_exalt": 110.0,
                "fx_status": "ok",
                "has_buyout_fee": True,
            },
        )
        active_ids = {r["listing_id"] for r in repo.get_active_listings("gone_test", include_raw=False)}
        assert active_ids == {"b2", "b3"}
        train_after = {r["listing_id"]: r for r in repo.get_training_listings("gone_test")}
        assert train_after["b2"]["gone_at"] is None
        assert train_after["b2"]["estimated_sold"] is False


def test_v12_per_watchlist_mute_cooldown_and_structured_404(tmp_path: Path) -> None:
    app, repo, scorer, alerts, sse_bus = _build_test_app(tmp_path)

    with TestClient(app) as client:
        # Unbootstrapped live-hit returns structured 404 detail
        missing = client.post(
            "/api/watchlists/unbootstrapped/live-hit",
            json={"league": LEAGUE, "search_url": "https://example.com", "items": []},
        )
        assert missing.status_code == 404
        assert missing.json()["detail"]["code"] == "watchlist_not_found"
        assert missing.json()["detail"]["search_id"] == "unbootstrapped"

        client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": "cool",
                "label": "Cooldown Test",
                "league": LEAGUE,
                "search_url": "https://example.com/cool",
                "items": [_make_entry("b1", 200, "exalted")],
            },
        )

        # Negative cooldown clamps to 0
        p0 = client.patch("/api/watchlists/cool/config", json={"alert_cooldown_sec": -10, "muted": True})
        assert p0.status_code == 200
        assert p0.json()["config"]["alert_cooldown_sec"] == 0
        assert p0.json()["config"]["muted"] is True

        # Muted watchlist suppresses alerts
        scorer.tier_by_id["m1"] = 3
        rm = client.post(
            "/api/watchlists/cool/live-hit",
            json={"league": LEAGUE, "search_url": "https://example.com", "items": [_make_entry("m1", 80, "exalted")]},
        )
        assert rm.json()["results"][0]["alert_dispatched"] is False
        assert len(alerts.dispatched_hits) == 0

        # Unmute and set 60s cooldown
        client.patch("/api/watchlists/cool/config", json={"muted": False, "alert_cooldown_sec": 60})
        scorer.tier_by_id["c1"] = 2
        scorer.tier_by_id["c2"] = 2

        rc1 = client.post(
            "/api/watchlists/cool/live-hit",
            json={"league": LEAGUE, "search_url": "https://example.com", "items": [_make_entry("c1", 90, "exalted")]},
        )
        assert rc1.json()["results"][0]["alert_dispatched"] is True
        assert len(alerts.dispatched_hits) == 1

        # Second distinct hit inside cooldown window is suppressed
        rc2 = client.post(
            "/api/watchlists/cool/live-hit",
            json={"league": LEAGUE, "search_url": "https://example.com", "items": [_make_entry("c2", 85, "exalted")]},
        )
        assert rc2.json()["results"][0]["alert_dispatched"] is False
        assert len(alerts.dispatched_hits) == 1


def test_v12_retrain_delete_simulate_and_prune_endpoints(tmp_path: Path) -> None:
    app, repo, scorer, alerts, sse_bus = _build_test_app(tmp_path)
    sub_queue = sse_bus.subscribe()

    with TestClient(app) as client:
        client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": "life",
                "label": "Lifecycle Test",
                "league": LEAGUE,
                "search_url": "https://example.com/life",
                "items": [_make_entry("b1", 100, "exalted"), _make_entry("b2", 150, "exalted")],
            },
        )
        # Drain initial bootstrap_done
        sub_queue.get_nowait()

        # Retrain
        rt = client.post("/api/watchlists/life/retrain")
        assert rt.status_code == 200
        rt_body = rt.json()
        assert rt_body["search_id"] == "life"
        assert rt_body["sample_count"] == 2
        assert rt_body["model_mode"] == "dual"
        assert rt_body["cv_skill_score"] == pytest.approx(0.24)
        assert sub_queue.get_nowait()["event"] == "bootstrap_done"
        assert client.post("/api/watchlists/missing/retrain").status_code == 404

        # Seed events for simulate + prune
        now = datetime.now(timezone.utc)
        old_ts = (now - timedelta(days=45)).isoformat()
        fresh_ts = now.isoformat()
        hit_big = ScoredHit(
            listing_id="sim1",
            search_id="life",
            item_name="Big Deal",
            base_type="Chain Mail",
            listed_raw="50 exalted",
            listed_exalt=50.0,
            pareto_floor_exalt=None,
            model_floor_exalt=100.0,
            effective_floor_exalt=100.0,
            roll_top_pct=0.5,
            tier=0,
            mode="dual",
            bucket_key="b0",
            snr_sigma=1.0,  # Below default min_snr_sigma=1.5 with pareto_floor=None -> caps tier to 1
            received_at=fresh_ts,
            fx_status="ok",
        )
        hit_old = hit_big.model_copy(
            update={"listing_id": "old1", "received_at": old_ts, "listed_exalt": 75.0}
        )
        repo.save_live_event(hit_big, 50.0, "exalted", False)
        repo.save_live_event(hit_old, 75.0, "exalted", False)

        # Simulate with default min_snr_sigma=1.5 caps sim1 to Tier 1; with min_snr_sigma=0 it reaches Tier 3
        sim1 = client.post("/api/watchlists/life/simulate", json={"limit": 100})
        assert sim1.status_code == 200
        s1_body = sim1.json()
        assert s1_body["evaluated"] == 2
        assert s1_body["would_alert_total"] == 2
        assert s1_body["tier_counts"] == {"1": 2, "2": 0, "3": 0}

        sim2 = client.post(
            "/api/watchlists/life/simulate",
            json={"min_snr_sigma": 0.0, "min_savings_exalt": 30.0},
        )
        assert sim2.status_code == 200
        s2_body = sim2.json()
        assert s2_body["would_alert_total"] == 1
        assert s2_body["tier_counts"] == {"1": 0, "2": 0, "3": 1}
        assert s2_body["sample_hits"][0]["listing_id"] == "sim1"
        assert len(alerts.dispatched_hits) == 0  # simulate never alerts

        # Prune via JSON body
        pr = client.post("/api/maintenance/prune", json={"max_age_days": 30})
        assert pr.status_code == 200
        pr_data = pr.json()
        assert pr_data["pruned"] == 1
        assert isinstance(pr_data["snapshots_pruned"], int) and pr_data["snapshots_pruned"] >= 0
        assert isinstance(pr_data["artifacts_removed"], int) and pr_data["artifacts_removed"] >= 0
        remaining = repo.list_events(search_id="life")
        assert [e.listing_id for e in remaining] == ["sim1"]

        # Prune via query param
        pr2 = client.post("/api/maintenance/prune?max_age_days=1")
        assert pr2.status_code == 200
        pr2_data = pr2.json()
        assert pr2_data["pruned"] == 0
        assert isinstance(pr2_data["snapshots_pruned"], int) and pr2_data["snapshots_pruned"] >= 0
        assert isinstance(pr2_data["artifacts_removed"], int) and pr2_data["artifacts_removed"] >= 0

        # Delete watchlist
        app.state.last_watchlist_alert_ts = {"life": 123.0}
        dl = client.delete("/api/watchlists/life")
        assert dl.status_code == 200
        assert dl.json() == {"deleted": True, "search_id": "life"}
        assert "life" not in app.state.active_cache
        assert "life" not in app.state.last_watchlist_alert_ts
        assert "life" in scorer.evicted_ids
        assert client.delete("/api/watchlists/life").status_code == 404
        assert repo.list_events(search_id="life") == []

    sse_bus.unsubscribe(sub_queue)


def test_v12_drift_detection_buckets_warnings_and_scored_hit_fields(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "drift.db")
    repo.upsert_watchlist("w1", "Drift", LEAGUE, "https://example.com/w1")

    # Save snapshot with buckets & negative_mod_warnings inside diagnostics_extra
    diag = ModelDiagnostics(
        sample_count=50,
        mode="dual",
        cv_pinball_loss=3.1,
        cv_mdape=0.12,
        cv_coverage=0.80,
        cv_skill_score=0.22,
        oof_sigma=0.19,
        cal_shift_log=0.01,
        feature_schema={
            "mods": ["m1"],
            "diagnostics_extra": {
                "buckets": [
                    {
                        "bucket_key": "skill0|sock0|corr0|enc:none",
                        "sample_count": 30,
                        "p20_exalt": 100.0,
                        "p50_exalt": 140.0,
                        "oof_sigma": 0.18,
                    }
                ],
                "negative_mod_warnings": ["m_penalty has r=-0.42"],
            },
        },
        trained_at=datetime.now(timezone.utc).isoformat(),
    )
    repo.save_model_snapshot("w1", diag)

    wl = repo.get_watchlist("w1")
    assert wl is not None
    assert len(wl.buckets) == 1
    assert wl.buckets[0].p20_exalt == pytest.approx(100.0)
    assert wl.negative_mod_warnings == ["m_penalty has r=-0.42"]
    assert wl.drift is not None and wl.drift.drifted is False and wl.drift.sample_count == 0

    # V1.2/V1.3 ScoredHit fields round-trip cleanly
    rich_hit = ScoredHit(
        listing_id="rich1",
        search_id="w1",
        item_name="Rich Item",
        base_type="Chain Mail",
        listed_raw="80 exalted",
        listed_exalt=80.0,
        model_floor_exalt=100.0,
        effective_floor_exalt=100.0,
        weighted_roll_top_pct=2.5,
        fee_gold=25000,
        expected_profit_exalt=20.0,
        exalt_per_10k_gold=8.0,
        deal_score=74.5,
        bucket_sigma=0.17,
        tier=2,
        mode="dual",
        bucket_key="b0",
        received_at=datetime.now(timezone.utc).isoformat(),
        fx_status="ok",
    )
    repo.save_live_event(rich_hit, 80.0, "exalted", False)
    loaded = repo.list_events(search_id="w1")
    assert len(loaded) == 1
    assert loaded[0] == rich_hit

    # Populate 20 hits where 12 (60%) are <= model_floor_exalt -> drifted (market dropped)
    now_iso = datetime.now(timezone.utc).isoformat()
    for i in range(20):
        price = 80.0 if i < 12 else 130.0
        h = rich_hit.model_copy(
            update={"listing_id": f"drop_{i}", "listed_exalt": price, "model_floor_exalt": 100.0, "received_at": now_iso}
        )
        repo.save_live_event(h, price, "exalted", False)
    # Quarantined hit must be ignored by drift calc
    q_hit = rich_hit.model_copy(
        update={"listing_id": "quar_0", "listed_exalt": 10.0, "model_floor_exalt": 100.0, "fx_status": "quarantined"}
    )
    repo.save_live_event(q_hit, 10.0, "regal-shard", False)

    wl_drop = repo.get_watchlist("w1")
    assert wl_drop is not None and wl_drop.drift is not None
    assert wl_drop.drift.drifted is True
    assert wl_drop.drift.below_p20_rate is not None and wl_drop.drift.below_p20_rate > 0.45

    # Now test < 5% drift on a second watchlist (market rose)
    repo.upsert_watchlist("w2", "Rise", LEAGUE, "https://example.com/w2")
    for i in range(20):
        h = rich_hit.model_copy(
            update={"search_id": "w2", "listing_id": f"rise_{i}", "listed_exalt": 150.0, "model_floor_exalt": 100.0, "received_at": now_iso}
        )
        repo.save_live_event(h, 150.0, "exalted", False)
    wls = {w.search_id: w for w in repo.list_watchlists()}
    assert wls["w2"].drift is not None
    assert wls["w2"].drift.drifted is True
    assert wls["w2"].drift.below_p20_rate == pytest.approx(0.0)


def test_retrain_reextracts_stored_raw_json(tmp_path: Path) -> None:
    app, repo, scorer, alerts, sse_bus = _build_test_app(tmp_path)

    class ReextractExtractor:
        def extract(self, entry: dict[str, Any], now: Any = None) -> ExtractedItem:
            item = entry["item"]
            return ExtractedItem(
                listing_id=entry["id"],
                item_name=item.get("name", "Wand"),
                base_type=item.get("baseType", "Wand"),
                rarity="unique",
                indexed_at="2026-12-26T00:00:00Z",
                age_hours=1.0,
                price_amount=10.0,
                price_currency="exalted",
                has_buyout_fee=True,
                explicit_stat_hashes=["explicit.stat_reextracted"],
                mod_values={"explicit.stat_reextracted": 42.0},
            )

    repo.upsert_watchlist("rx1", "Reextract Test", LEAGUE, "https://example.com/rx1")
    repo.upsert_listing(
        "rx1",
        {
            "listing_id": "item1",
            "indexed_at": "2026-12-26T00:00:00Z",
            "price_amount": 10.0,
            "price_currency": "exalted",
            "price_exalt": 10.0,
            "fx_status": "ok",
            "has_buyout_fee": False,
            "source": "bootstrap",
            "features": {"explicit_stat_hashes": [], "mod_values": {}},
            "raw": {"id": "item1", "item": {"name": "Liminal Coil", "baseType": "Twisted Wand"}, "listing": {"fee": 100}},
        },
    )

    app.state.extractor = ReextractExtractor()
    with TestClient(app) as client:
        resp = client.post("/api/watchlists/rx1/retrain")
        assert resp.status_code == 200
        assert resp.json()["sample_count"] == 1

    assert len(scorer.last_train_listings) == 1
    assert scorer.last_train_listings[0]["features"]["explicit_stat_hashes"] == ["explicit.stat_reextracted"]
    assert scorer.last_train_listings[0]["features"]["mod_values"] == {"explicit.stat_reextracted": 42.0}
    repo.close()


def test_passive_ingest_and_refresh_ids_endpoints(tmp_path: Path) -> None:
    app, repo, scorer, alerts, sse_bus = _build_test_app(tmp_path)

    with TestClient(app) as client:
        # 20 unique items harvested silently -> auto-trains dual pool model
        items = [
            {
                "id": f"pv_{i}",
                "listing": {
                    "indexed": "2026-12-26T00:00:00Z",
                    "price": {"amount": 20 + i, "currency": "exalted"},
                    "fee": 5000,
                },
                "item": {
                    "name": "Alpha's Howl",
                    "baseType": "Plumed Cap",
                    "rarity": "unique",
                    "identified": True,
                },
            }
            for i in range(20)
        ]
        r_p = client.post(
            "/api/listings/passive-ingest",
            json={
                "search_id": "passive_ah",
                "league": LEAGUE,
                "search_url": "https://pathofexile2.com/trade/search/poe2/passive_ah",
                "items": items,
            },
        )
        assert r_p.status_code == 200
        body = r_p.json()
        assert body["harvested"] == 20
        assert body["item_name"] == "Alpha's Howl"
        assert body["item_group"] == "unique:alpha's howl"
        assert body["pool_listing_count"] == 20
        assert body["auto_trained"] is True
        assert body["model_mode"] == "dual"
        assert len(alerts.dispatched_hits) == 0  # passive ingest NEVER alerts

        # Lightweight ID-only refresh marks absent listings gone / likely sold
        present = [f"pv_{i}" for i in range(15)]
        r_ref = client.post(
            "/api/watchlists/passive_ah/refresh-ids",
            json={"all_result_ids": present},
        )
        assert r_ref.status_code == 200
        rb = r_ref.json()
        assert rb["marked_gone"] == 5
        assert rb["estimated_sold"] == 5
    repo.close()


def test_v104_truncated_sold_tracking_dedup_and_direct_links(tmp_path: Path) -> None:
    app, repo, scorer, alerts, sse_bus = _build_test_app(tmp_path)
    now = datetime.now(timezone.utc)
    recent_idx = (now - timedelta(hours=2)).isoformat()
    old_idx = (now - timedelta(hours=96)).isoformat()

    with TestClient(app) as client:
        # Bootstrap with duplicate IDs, non-positive price, and an empty-id entry
        def mk_item(lid: str, amt: float, cur: str = "exalted", indexed: str = recent_idx, acct: str = "SellerOne"):
            e = _make_entry(lid, amt, cur)
            e["listing"]["indexed"] = indexed
            e["listing"]["account"] = {"name": acct}
            e["item"]["name"] = "Liminal Coil"
            e["item"]["baseType"] = "Twisted Wand"
            e["item"]["rarity"] = "Unique"
            e["item"]["identified"] = True
            return e

        r_boot = client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": "s_trunc",
                "label": "Liminal Coil A",
                "league": LEAGUE,
                "search_url": f"https://pathofexile2.com/trade/search/poe2/{LEAGUE}/abc",
                "items": [
                    mk_item("cheap_gone_fresh", 100, indexed=recent_idx),
                    mk_item("cheap_gone_old_idx", 120, indexed=old_idx),
                    mk_item("win_1", 200, indexed=recent_idx),
                    mk_item("win_2", 300, indexed=recent_idx),
                    mk_item("exp_keep", 5000, indexed=recent_idx),
                    mk_item("win_1", 200, indexed=recent_idx),  # duplicate inside batch
                    mk_item("", 50),  # empty id skipped
                    mk_item("bad_zero", 0),  # zero price -> missing_price
                ],
                "all_result_ids": ["win_1", "win_2"],
                "result_total": 500,
            },
        )
        assert r_boot.status_code == 200
        assert r_boot.json()["ingested"] == 6  # empty id + duplicate skipped

        # Add a missing row priced inside window and confirm truncated ceiling skips exp_keep + boundary win_2
        repo.upsert_listing(
            "s_trunc",
            {
                "listing_id": "boundary_keep",
                "league": LEAGUE,
                "item_name": "Liminal Coil",
                "item_group": "unique:liminal coil",
                "indexed_at": recent_idx,
                "first_seen_at": recent_idx,
                "last_seen_at": recent_idx,
                "price_amount": 300,
                "price_currency": "exalted",
                "price_exalt": 300.0,
                "fx_status": "ok",
                "has_buyout_fee": True,
            },
        )
        # Empty present_ids with result_total > 0 must NOT wipe anything
        r_empty = client.post(
            "/api/watchlists/s_trunc/refresh-ids",
            json={"all_result_ids": [], "result_total": 500},
        )
        assert r_empty.status_code == 200
        assert r_empty.json()["marked_gone"] == 0

        # Refresh with truncated 2-ID window (max price 300 ex) out of 500 total
        # Also test window_ids isolation via bootstrap: expensive newest item stays in present_ids but NOT window_ids
        r_boot2 = client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": "s_trunc",
                "label": "Liminal Coil A",
                "league": LEAGUE,
                "search_url": f"https://pathofexile2.com/trade/search/poe2/{LEAGUE}/abc",
                "items": [
                    mk_item("newest_huge", 150000, indexed=recent_idx),
                ],
                "all_result_ids": ["win_1", "win_2"],
                "result_total": 500,
            },
        )
        assert r_boot2.status_code == 200

        with repo._lock, repo._tx() as conn:
            rows = {
                r["listing_id"]: (r["gone_at"], r["estimated_sold"], r["fx_status"])
                for r in conn.execute(
                    "SELECT listing_id, gone_at, estimated_sold, fx_status FROM listings WHERE search_id = 's_trunc'"
                ).fetchall()
            }
        # bad_zero cleared to missing_price
        assert rows["bad_zero"][2] == "missing_price"
        assert rows["bad_zero"][0] is None  # NULL price preserved under truncated window
        # Above / at truncation ceiling preserved active
        assert rows["exp_keep"][0] is None
        assert rows["boundary_keep"][0] is None
        assert rows["newest_huge"][0] is None
        assert rows["win_1"][0] is None
        assert rows["win_2"][0] is None
        # Below ceiling missing: fresh indexed -> estimated_sold=1; old indexed (>48h) -> estimated_sold=0
        assert rows["cheap_gone_fresh"][0] is not None and rows["cheap_gone_fresh"][1] == 1
        assert rows["cheap_gone_old_idx"][0] is not None and rows["cheap_gone_old_idx"][1] == 0

        # Cross-search live_events dedup & direct_trade_url population + legacy backfill
        client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": "s_sib",
                "label": "Liminal Coil B",
                "league": LEAGUE,
                "search_url": f"https://www.pathofexile.com/trade2/search/poe2/{LEAGUE}/xyz",
                "items": [mk_item("shared_l1", 150, acct="SharedSeller")],
            },
        )
        h1 = client.post(
            "/api/watchlists/s_trunc/live-hit",
            json={
                "league": LEAGUE,
                "search_url": f"https://pathofexile2.com/trade/search/poe2/{LEAGUE}/abc",
                "source": "live",
                "items": [mk_item("shared_l1", 150, acct="SharedSeller")],
            },
        ).json()["results"][0]
        assert h1["account_name"] == "SharedSeller"
        assert h1["direct_trade_url"].startswith("https://pathofexile2.com/trade/search/poe2/")

        h2 = client.post(
            "/api/watchlists/s_sib/live-hit",
            json={
                "league": LEAGUE,
                "search_url": f"https://www.pathofexile.com/trade2/search/poe2/{LEAGUE}/xyz",
                "source": "live",
                "items": [mk_item("shared_l1", 150, acct="SharedSeller")],
            },
        ).json()["results"][0]
        assert h2["direct_trade_url"].startswith("https://www.pathofexile.com/trade2/search/poe2/")

        # Cross-search view ("All items" / item_name) collapses duplicates
        all_evs = client.get("/api/events?limit=20").json()
        shared_matches = [e for e in all_evs if e["listing_id"] == "shared_l1"]
        assert len(shared_matches) == 1
        by_name = client.get("/api/events?item_name=Liminal%20Coil&limit=20").json()
        assert len([e for e in by_name if e["listing_id"] == "shared_l1"]) == 1
        # Per-search view still returns that search's row
        assert len(client.get("/api/events?search_id=s_trunc&limit=20").json()) == 1
        assert len(client.get("/api/events?search_id=s_sib&limit=20").json()) == 1

        # Legacy event without direct_trade_url gets backfilled on GET /api/events
        legacy_hit = ScoredHit(
            listing_id="legacy_1",
            search_id="s_sib",
            item_name="Liminal Coil",
            base_type="Twisted Wand",
            listed_raw="90 exalted",
            listed_exalt=90.0,
            tier=0,
            mode="pareto_only",
            bucket_key="b0",
            received_at=now.isoformat(),
            fx_status="ok",
        )
        repo.save_live_event(legacy_hit, 90.0, "exalted", False)
        ev_legacy = [e for e in client.get("/api/events?search_id=s_sib").json() if e["listing_id"] == "legacy_1"][0]
        assert ev_legacy["direct_trade_url"] and ev_legacy["direct_trade_url"].startswith("https://www.pathofexile.com/trade2/search/poe2/")
    repo.close()


# ---------------------------------------------------------------------------
# 8. V2 Schema Migration, Backfill & Broad Seller URL Tests
# ---------------------------------------------------------------------------


def test_v2_additive_migration_from_legacy_db(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v1.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE watchlists (
                search_id TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                league TEXT NOT NULL,
                search_url TEXT NOT NULL,
                instant_buyout_only INTEGER NOT NULL DEFAULT 1,
                config_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                last_bootstrapped_at TEXT,
                listing_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE listings (
                listing_id TEXT NOT NULL,
                search_id TEXT NOT NULL,
                indexed_at TEXT,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                gone_at TEXT,
                estimated_sold INTEGER NOT NULL DEFAULT 0,
                price_amount REAL,
                price_currency TEXT,
                price_exalt REAL,
                fx_status TEXT NOT NULL,
                has_buyout_fee INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'bootstrap',
                features_json TEXT,
                raw_json TEXT,
                PRIMARY KEY (search_id, listing_id)
            );
            INSERT INTO watchlists VALUES (
                'old_s', 'Legacy WL', 'Standard', 'https://www.pathofexile.com/trade2/search/poe2/old_s',
                1, '{}', '2026-01-01T00:00:00+00:00', NULL, 1
            );
            INSERT INTO listings VALUES (
                'old_l', 'old_s', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00+00:00',
                '2026-01-01T00:00:00+00:00', NULL, 0, 100.0, 'exalted', 100.0, 'ok', 1,
                'bootstrap', '{"item_name":"Liminal Coil","base_type":"Twisted Wand","rarity":"unique"}', '{}'
            );
            """
        )
        conn.commit()
    finally:
        conn.close()

    init_db(db_path)
    init_db(db_path)  # idempotent second run

    conn = connect(db_path)
    try:
        listing_cols = {r["name"] for r in conn.execute("PRAGMA table_info(listings)").fetchall()}
        expected_v2_cols = {
            "lifecycle_status",
            "last_verified_at",
            "gone_verified_at",
            "sold_confidence",
            "repriced_to_id",
            "socketed_value_exalt",
            "net_price_exalt",
        }
        assert expected_v2_cols.issubset(listing_cols)

        row = conn.execute(
            "SELECT lifecycle_status, last_verified_at, sold_confidence, net_price_exalt, item_group "
            "FROM listings WHERE search_id = 'old_s' AND listing_id = 'old_l'"
        ).fetchone()
        assert row is not None
        assert row["lifecycle_status"] == "active"
        assert row["last_verified_at"] is None
        assert row["sold_confidence"] is None
        assert row["net_price_exalt"] is None
        assert row["item_group"] == "unique:liminal coil"

        tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {"app_logs", "market_priors", "static_trade_cache", "watchlist_suggestions"}.issubset(tables)

        indexes = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert {"idx_app_logs_ts", "idx_suggestions_status"}.issubset(indexes)
    finally:
        conn.close()


def test_v2_events_backfill_and_broad_seller_url(tmp_path: Path) -> None:
    import base64
    import gzip

    def _decode_trade_query(url: str) -> dict[str, Any]:
        encoded = url.rstrip("/").rsplit("/", 1)[-1]
        return json.loads(gzip.decompress(base64.urlsafe_b64decode(encoded)).decode("utf-8"))

    app, repo, scorer, alerts, sse_bus = _build_test_app(tmp_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    with TestClient(app) as client:
        client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": "v2_urls",
                "label": "Liminal Coil",
                "league": LEAGUE,
                "search_url": f"https://www.pathofexile.com/trade2/search/poe2/{LEAGUE}/v2",
                "items": [],
            },
        )

        # Seed a legacy listing row with rich features_json and has_buyout_fee=False (status -> "available")
        repo.upsert_listing(
            "v2_urls",
            {
                "listing_id": "leg_rich",
                "league": LEAGUE,
                "item_name": "Liminal Coil",
                "item_group": "unique:liminal coil",
                "indexed_at": now_iso,
                "price_amount": 150.0,
                "price_currency": "exalted",
                "price_exalt": 150.0,
                "fx_status": "ok",
                "has_buyout_fee": False,
                "features": {
                    "item_name": "Liminal Coil",
                    "base_type": "Chain Mail",
                    "rarity": "unique",
                    "identified": True,
                    "account_name": "LegacySeller",
                    "fee_gold": 42000,
                    "ilvl": 82,
                    "quality": 20,
                    "corrupted": True,
                    "socket_count": 2,
                    "mod_values": {"explicit.stat_1": 75.0},
                    "explicit_stat_hashes": ["explicit.stat_1"],
                },
            },
        )

        # Verify lookup_listing_features_map directly (empty, duplicates, hit)
        assert repo.lookup_listing_features_map([]) == {}
        fmap = repo.lookup_listing_features_map([("v2_urls", "leg_rich"), ("v2_urls", "leg_rich"), ("v2_urls", "missing")])
        assert list(fmap.keys()) == [("v2_urls", "leg_rich")]
        assert fmap[("v2_urls", "leg_rich")]["account_name"] == "LegacySeller"
        assert fmap[("v2_urls", "leg_rich")]["has_buyout_fee"] is False
        assert fmap[("v2_urls", "leg_rich")]["price_amount"] == pytest.approx(150.0)
        assert fmap[("v2_urls", "leg_rich")]["price_currency"] == "exalted"

        # Save legacy event missing account_name, direct_trade_url, and broad_seller_url
        legacy_ev = ScoredHit(
            listing_id="leg_rich",
            search_id="v2_urls",
            item_name="Liminal Coil",
            base_type="Chain Mail",
            listed_raw="150 exalted",
            listed_exalt=150.0,
            tier=1,
            mode="pareto_only",
            bucket_key="b0",
            received_at=now_iso,
            fx_status="ok",
        )
        repo.save_live_event(legacy_ev, 150.0, "exalted", False)

        # Also save a legacy event with no matching listings row -> defaults status_option to "securable"
        orphan_ev = legacy_ev.model_copy(update={"listing_id": "leg_orphan"})
        repo.save_live_event(orphan_ev, 150.0, "exalted", False)

        events = {e["listing_id"]: e for e in client.get("/api/events?search_id=v2_urls").json()}
        leg = events["leg_rich"]
        assert leg["account_name"] == "LegacySeller"
        assert leg["direct_trade_url"] and leg["broad_seller_url"]
        direct_q = _decode_trade_query(leg["direct_trade_url"])
        broad_q = _decode_trade_query(leg["broad_seller_url"])
        assert direct_q["status"]["option"] == "available"
        assert direct_q["filters"]["trade_filters"]["filters"]["account"]["input"] == "LegacySeller"
        assert broad_q["status"]["option"] == "available"
        assert broad_q["filters"]["trade_filters"]["filters"]["account"]["input"] == "LegacySeller"

        orphan_q = _decode_trade_query(events["leg_orphan"]["direct_trade_url"])
        assert orphan_q["status"]["option"] == "securable"

        # live-hit populates and persists both direct_trade_url and broad_seller_url
        live_entry = _make_entry("live_v2", 2, "divine", fee=True, name="Liminal Coil")
        live_entry["listing"]["account"] = {"name": "LiveSeller"}
        r_live = client.post(
            "/api/watchlists/v2_urls/live-hit",
            json={
                "league": LEAGUE,
                "search_url": f"https://www.pathofexile.com/trade2/search/poe2/{LEAGUE}/v2",
                "source": "live",
                "items": [live_entry],
            },
        )
        assert r_live.status_code == 200
        l_hit = r_live.json()["results"][0]
        assert l_hit["direct_trade_url"]
        assert l_hit["broad_seller_url"]

        persisted = [e for e in repo.list_events(search_id="v2_urls") if e.listing_id == "live_v2"][0]
        assert persisted.direct_trade_url == l_hit["direct_trade_url"]
        assert persisted.broad_seller_url == l_hit["broad_seller_url"]
    repo.close()
