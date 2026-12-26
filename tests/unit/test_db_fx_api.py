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
        )


class MockScorer:
    def __init__(self) -> None:
        self.tier_by_id: dict[str, int] = {}
        self.last_config: WatchlistConfig | None = None
        self.last_train_listings: list[dict[str, Any]] = []
        self.last_score_comparables: list[dict[str, Any]] = []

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
    # Duplicate INSERT OR IGNORE must return False and not raise
    assert repo.save_live_event(hit, 2, "divine", alert_dispatched=True) is False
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

    # Duplicate ignored
    inserted_dup = repo.save_live_events([(hit, 100.0, "exalted", True)])
    assert inserted_dup == 0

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
