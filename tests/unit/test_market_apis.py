"""Offline unit tests for public market APIs, caching, rune valuation, and listing import."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.db.repository import Repository
from app.main import create_app
from app.market.ggg_static import FILTERS_URL, STATS_URL, GGGStaticCache
from app.market.http_cache import USER_AGENT, fetch_json_cached
from app.market.ninja_items import (
    EXCHANGE_URL,
    STASH_ITEM_URL,
    UNIQUE_STASH_CATEGORIES,
    fetch_ninja_exchange_priors,
    fetch_ninja_unique_priors,
    parse_ninja_exchange,
    parse_ninja_stash_uniques,
)
from app.market.poe2scout_market import (
    SCOUT_BASE_URL,
    fetch_scout_item_prior,
    infer_scout_categories,
    parse_scout_daily_history,
)
from app.market.rune_valuer import RuneValuer
from app.market.service import MarketService
from app.schemas import AlertTestResponse, FXSnapshot, ModelDiagnostics, ScoredHit

LEAGUE = "Dawn of the Hunt"


def _make_repo(tmp_path: Path) -> Repository:
    repo = Repository(tmp_path / "market.db")
    repo.save_fx_rates(
        league=LEAGUE,
        provider="test",
        fetched_at="2026-12-26T00:00:00+00:00",
        rates={"exalted": 1.0, "divine": 300.0, "chaos": 10.0},
        volumes={"exalted": 1e9, "divine": 50000.0, "chaos": 20000.0},
    )
    return repo


def _ninja_runes_payload(*, include_core_rate: bool = True) -> dict[str, Any]:
    core: dict[str, Any] = {"primary": "divine", "secondary": "exalted"}
    if include_core_rate:
        core["rates"] = {"exalted": 300.0}
    return {
        "core": core,
        "items": [
            {"id": "perfect-iron-rune", "name": "Perfect Iron Rune", "detailsId": "perfect-iron-rune"},
            {"id": "exalted", "name": "Exalted Orb", "detailsId": "exalted-orb"},
        ],
        "lines": [
            {
                "id": "perfect-iron-rune",
                "primaryValue": 0.05,
                "volumePrimaryValue": 12.0,
                "sparkline": {"data": [0.04, 0.05], "totalChange": 25.0},
            },
            {
                "id": "exalted",
                "primaryValue": 1.0 / 300.0,
                "volumePrimaryValue": 500.0,
            },
        ],
    }


def _ninja_unique_weapons_payload() -> dict[str, Any]:
    return {
        "lines": [
            {
                "name": "Pillar of the Caged God",
                "baseType": "Long Quarterstaff",
                "exaltedValue": 45.0,
                "listingCount": 120,
                "sparkLine": {"data": [40.0, 42.5, None, 45.0], "totalChange": 12.5},
            },
            {
                "name": "Pillar of the Caged God",
                "baseType": "Long Quarterstaff",
                "exaltedValue": 999.0,
                "listingCount": 2,
                "variant": "Relic",
                "sparkLine": {"data": [999.0], "totalChange": 0.0},
            },
        ]
    }


def _scout_handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    assert url.startswith(f"{SCOUT_BASE_URL}/")
    assert "poe2scout.com/api/" not in url
    if "Uniques/ByCategory" in url:
        cat = request.url.params.get("category")
        if cat == "weapon":
            return httpx.Response(200, json={
                "Items": [
                    {"ItemId": 777, "Name": "Pillar of the Caged God", "CurrentPrice": 46.0},
                ]
            })
        return httpx.Response(200, json={"Items": []})
    if "Items/777/DailyStatsHistory" in url:
        assert request.url.params.get("dayCount") == "14"
        return httpx.Response(200, json=[
            {"Date": "2026-12-26", "Open": 48.0, "High": 55.0, "Low": 45.0, "Close": 50.0, "Average": 50.0, "Volume": 30},
            {"Date": "2026-12-19", "Open": 39.0, "High": 42.0, "Low": 38.0, "Close": 40.0, "Average": 40.0, "Volume": 20},
        ])
    return httpx.Response(404)


def _stats_payload() -> dict[str, Any]:
    return {
        "result": [
            {
                "id": "explicit",
                "label": "Explicit",
                "entries": [
                    {"id": "explicit.stat_3299347043", "text": "+# to maximum Life"},
                ],
            }
        ]
    }


def _filters_payload() -> dict[str, Any]:
    return {
        "result": [
            {
                "id": "type_filters",
                "filters": [{"id": "category", "text": "Item Category"}],
            }
        ]
    }


def _full_market_transport(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if url.startswith(EXCHANGE_URL):
        t = request.url.params.get("type")
        if t == "Runes":
            return httpx.Response(200, json=_ninja_runes_payload())
        if t == "SoulCores":
            return httpx.Response(200, json={
                "core": {"primary": "exalted"},
                "items": [{"id": "soul-core-of-azcapa", "name": "Soul Core of Azcapa"}],
                "lines": [{"id": "soul-core-of-azcapa", "primaryValue": 25.0, "volumePrimaryValue": 200.0}],
            })
        return httpx.Response(200, json={"core": {"primary": "exalted"}, "items": [], "lines": []})
    if url.startswith(STASH_ITEM_URL):
        t = request.url.params.get("type")
        assert t in UNIQUE_STASH_CATEGORIES
        if t == "UniqueWeapons":
            return httpx.Response(200, json=_ninja_unique_weapons_payload())
        return httpx.Response(200, json={"lines": []})
    if url == STATS_URL:
        return httpx.Response(200, json=_stats_payload(), headers={"ETag": '"stats-v1"'})
    if url == FILTERS_URL:
        return httpx.Response(200, json=_filters_payload(), headers={"ETag": '"filters-v1"'})
    if url.startswith(SCOUT_BASE_URL):
        return _scout_handler(request)
    return httpx.Response(404)


def test_http_cache_200_304_and_offline_stale(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    seen_headers: list[tuple[str | None, str | None]] = []
    mode = {"state": "200"}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append((request.headers.get("user-agent"), request.headers.get("if-none-match")))
        if mode["state"] == "200":
            return httpx.Response(200, json={"ok": 1}, headers={"ETag": '"abc"'})
        if mode["state"] == "304":
            assert request.headers.get("if-none-match") == '"abc"'
            return httpx.Response(304, headers={"ETag": '"abc"'})
        raise httpx.ConnectError("offline")

    transport = httpx.MockTransport(handler)
    url = "https://example.test/data.json"

    async def run() -> None:
        r1 = await fetch_json_cached(repo, url, cache_key="k1", ttl_hours=24.0, transport=transport)
        assert r1 is not None and r1.status_code == 200 and not r1.stale and not r1.from_cache
        assert seen_headers[0][0] == USER_AGENT

        # Fresh cache hit skips network.
        r2 = await fetch_json_cached(repo, url, cache_key="k1", ttl_hours=24.0, transport=transport)
        assert r2 is not None and r2.from_cache and not r2.stale and len(seen_headers) == 1

        # Conditional refresh gets 304 and refreshes fetched_at.
        repo.save_static_cache("k1", '"abc"', json.dumps({"ok": 1}), "2020-01-01T00:00:00+00:00")
        mode["state"] = "304"
        r3 = await fetch_json_cached(repo, url, cache_key="k1", ttl_hours=24.0, transport=transport)
        assert r3 is not None and r3.status_code == 304 and r3.data == {"ok": 1} and not r3.stale
        assert r3.fetched_at != "2020-01-01T00:00:00+00:00"

        # Offline stale fallback.
        mode["state"] = "offline"
        r4 = await fetch_json_cached(repo, url, cache_key="k1", force=True, transport=transport)
        assert r4 is not None and r4.stale and r4.from_cache and r4.data == {"ok": 1}

    asyncio.run(run())
    repo.close()


def test_ninja_items_exchange_runes_and_plural_uniques(tmp_path: Path) -> None:
    # Exchange parsing with core.rates.exalted AND fallback to exalted line.
    rows_core = parse_ninja_exchange(_ninja_runes_payload(include_core_rate=True), LEAGUE, "Runes")
    rune_row = next(r for r in rows_core if r["item_key"] == "perfect iron rune")
    assert rune_row["primary_exalt"] == pytest.approx(15.0)
    assert rune_row["volume_exalt"] == pytest.approx(3600.0)
    assert rune_row["trend_7d_pct"] == pytest.approx(25.0)

    rows_fb = parse_ninja_exchange(_ninja_runes_payload(include_core_rate=False), LEAGUE, "Runes")
    rune_fb = next(r for r in rows_fb if r["item_key"] == "perfect iron rune")
    assert rune_fb["primary_exalt"] == pytest.approx(15.0)

    # Stash unique parsing keeps main 120-listing row over 2-listing Relic variant.
    uq_rows = parse_ninja_stash_uniques(_ninja_unique_weapons_payload(), LEAGUE, "UniqueWeapons")
    assert len(uq_rows) == 1
    assert uq_rows[0]["item_key"] == "pillar of the caged god"
    assert uq_rows[0]["primary_exalt"] == pytest.approx(45.0)
    assert uq_rows[0]["listing_count"] == 120
    assert uq_rows[0]["trend_7d_pct"] == pytest.approx(12.5)
    assert uq_rows[0]["sparkline"] == [40.0, 42.5, 45.0]

    # Verify plural category URLs requested over transport.
    repo = _make_repo(tmp_path)
    requested_types: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_types.append(request.url.params.get("type") or "")
        return _full_market_transport(request)

    async def run() -> None:
        t = httpx.MockTransport(handler)
        ex = await fetch_ninja_exchange_priors(repo, LEAGUE, transport=t)
        uq = await fetch_ninja_unique_priors(repo, LEAGUE, transport=t)
        assert any(r["item_key"] == "perfect iron rune" for r in ex)
        assert any(r["item_key"] == "pillar of the caged god" for r in uq)

    asyncio.run(run())
    for cat in UNIQUE_STASH_CATEGORIES:
        assert cat in requested_types
    repo.close()


def test_poe2scout_market_ohlc_and_volume(tmp_path: Path) -> None:
    assert infer_scout_categories("Pillar of the Caged God", "Long Quarterstaff")[0] == "weapon"
    assert infer_scout_categories("Alpha's Howl", "Armoured Cap")[0] == "armour"
    assert infer_scout_categories("Ingenuity", "Utility Belt")[0] == "accessory"

    repo = _make_repo(tmp_path)
    prior = asyncio.run(
        fetch_scout_item_prior(
            repo, LEAGUE, "Pillar of the Caged God", "Long Quarterstaff",
            transport=httpx.MockTransport(_scout_handler),
        )
    )
    assert prior is not None
    assert prior["source"] == "poe2scout"
    assert prior["category"] == "weapon"
    assert prior["volume_exalt"] == pytest.approx(50.0)
    assert prior["primary_exalt"] == pytest.approx(50.0)
    assert prior["sparkline"] == [40.0, 50.0]
    assert prior["trend_7d_pct"] == pytest.approx(25.0)
    assert len(prior["meta"]["ohlc"]) == 2
    assert prior["meta"]["ohlc"][1]["high"] == 55.0

    # Dict wrapper payload also supported.
    wrapped = parse_scout_daily_history(
        {"Items": [{"Date": "2026-12-26", "Open": 10, "High": 12, "Low": 9, "Close": 11, "Volume": 7}]},
        LEAGUE, "Test", "weapon", 99,
    )
    assert wrapped is not None and wrapped["volume_exalt"] == pytest.approx(7.0)
    repo.close()


def test_ggg_static_lookup_and_offline_hydration(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    cache = GGGStaticCache(repo)
    ok_stats, ok_filters = asyncio.run(cache.refresh(transport=httpx.MockTransport(_full_market_transport)))
    assert (ok_stats, ok_filters) == (True, True)
    assert cache.get_stat_label("explicit.stat_3299347043") == "+# to maximum Life"
    assert cache.get_stat_label("stat_3299347043") == "+# to maximum Life"
    assert cache.has_filter("type_filters", "category") is True
    assert cache.has_filter("type_filters", "nonexistent") is False

    # Fresh instance hydrates directly from SQLite cache offline.
    cache2 = GGGStaticCache(repo)
    assert cache2.get_stat_label("stat_3299347043") == "+# to maximum Life"
    assert cache2.has_filter("type_filters", "category") is True
    assert cache2.cache_status() == (True, True)
    repo.close()


def test_rune_valuer_matched_partial_unmatched_and_refresh(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    repo.upsert_market_priors([
        {"league": LEAGUE, "source": "poe.ninja", "category": "Runes", "item_key": "perfect iron rune", "primary_exalt": 15.0},
        {"league": LEAGUE, "source": "poe.ninja", "category": "SoulCores", "item_key": "soul core of azcapa", "primary_exalt": 25.0},
    ])
    valuer = RuneValuer(repo)
    assert valuer.get_rune_price_exalt(LEAGUE, "Perfect Iron Rune") == (15.0, "poe.ninja")
    assert valuer.value_runes(LEAGUE, ["Perfect Iron Rune", "Soul Core of Azcapa"]) == pytest.approx(40.0)
    assert valuer.value_runes(LEAGUE, ["Perfect Iron Rune", "Unknown Rune"]) == pytest.approx(15.0)
    assert valuer.value_runes(LEAGUE, ["Unknown Rune"]) is None
    assert valuer.value_runes(LEAGUE, []) is None

    # Direct repo upsert invalidates in-memory cache via version bump.
    repo.upsert_market_priors([
        {"league": LEAGUE, "source": "poe.ninja", "category": "Runes", "item_key": "perfect iron rune", "primary_exalt": 22.5},
    ])
    assert valuer.value_runes(LEAGUE, ["Perfect Iron Rune"]) == pytest.approx(22.5)
    repo.close()


class _FakeAlerts:
    def __init__(self) -> None:
        self.dispatched: list[ScoredHit] = []
        self._muted = False

    async def dispatch(self, hit: ScoredHit, search_url: str | None = None) -> bool:
        self.dispatched.append(hit)
        return True

    async def test_alert(self, tier: int) -> AlertTestResponse:
        return AlertTestResponse(dispatched=True, sound="test")

    def set_muted(self, muted: bool) -> None:
        self._muted = muted

    def is_muted(self) -> bool:
        return self._muted


class _FakeFX:
    def __init__(self) -> None:
        self.snap = FXSnapshot(
            league=LEAGUE, fetched_at="2026-12-26T00:00:00+00:00", stale=False,
            provider="test", rates={"exalted": 1.0, "divine": 300.0}, volumes={"exalted": 1e9, "divine": 50000.0},
        )

    def is_stale(self, league: str | None = None) -> bool:
        return False

    def get_snapshot(self, league: str | None = None) -> FXSnapshot:
        return self.snap

    async def refresh_if_stale(self, league: str | None = None, force: bool = False) -> FXSnapshot:
        return self.snap

    def normalize(self, league: str, amount: float | None, currency: str | None) -> tuple[float | None, str]:
        if amount is None or not currency:
            return None, "missing_price"
        cur = currency.strip().lower()
        if cur == "exalted":
            return float(amount), "ok"
        if cur == "divine":
            return float(amount) * 300.0, "ok"
        return None, "quarantined"


class _SpyScorer:
    def __init__(self) -> None:
        self.train_calls = 0
        self.score_calls: list[dict[str, Any]] = []

    def train(self, search_id: str, listings: list[dict[str, Any]], config: Any, instant_buyout_only: bool = True, model_key: str | None = None) -> ModelDiagnostics:
        self.train_calls += 1
        return ModelDiagnostics(
            sample_count=len(listings), mode="dual" if len(listings) >= 20 else "pareto_only",
            trained_at="2026-12-26T00:00:00+00:00",
        )

    def score(
        self, search_id: str, extracted: Any, listed_exalt: float | None, listed_raw: str,
        fx_status: str, config: Any, active_listings: list[dict[str, Any]],
        instant_buyout_only: bool = True, model_key: str | None = None,
        rune_valuer: Any = None, league: str | None = None,
    ) -> ScoredHit:
        self.score_calls.append({"league": league, "rune_valuer": rune_valuer})
        return ScoredHit(
            listing_id=extracted.listing_id, search_id=search_id, item_name=extracted.item_name,
            base_type=extracted.base_type, listed_raw=listed_raw, listed_exalt=listed_exalt,
            bucket_key="exact", received_at="2026-12-26T00:00:00+00:00", fx_status=fx_status, tier=0,
        )


def _raw_entry(lid: str, amount: float | None, currency: str | None = "exalted") -> dict[str, Any]:
    return {
        "id": lid,
        "listing": {
            "indexed": "2026-12-26T00:00:00Z",
            "price": {"amount": amount, "currency": currency} if currency else {},
            "fee": 100,
        },
        "item": {
            "name": "Pillar of the Caged God",
            "typeLine": "Long Quarterstaff",
            "rarity": "unique",
            "identified": True,
        },
    }


def test_market_endpoints_watchlist_enrichment_and_live_hit_extras(tmp_path: Path) -> None:
    alerts = _FakeAlerts()
    scorer = _SpyScorer()
    app = create_app(
        db_path=tmp_path / "app.db",
        models_dir=tmp_path / "models",
        fx_service=_FakeFX(),
        alert_dispatcher=alerts,
        scorer=scorer,
        enable_startup_fx_refresh=False,
    )
    with TestClient(app) as client:
        app.state.market = MarketService(app.state.repo, transport=httpx.MockTransport(_full_market_transport))
        app.state.rune_valuer = app.state.market.value_runes

        # Seed a watchlist so refresh pulls its poe2scout prior and GET /api/watchlists enriches it.
        app.state.repo.upsert_watchlist(
            search_id="s-pillar", label="Pillar", league=LEAGUE, search_url="",
            item_name="Pillar of the Caged God", item_group="unique:pillar of the caged god",
        )
        # Refresh market data.
        resp = client.post("/api/market/refresh", json={"league": LEAGUE, "force": True})
        assert resp.status_code == 200
        status = resp.json()
        assert status["ninja_runes_count"] == 2
        assert status["ninja_items_count"] == 1
        assert status["poe2scout_priors_count"] == 1
        assert status["static_stats_cached"] is True
        assert status["static_filters_cached"] is True

        st = client.get("/api/market/status", params={"league": LEAGUE})
        assert st.status_code == 200 and st.json()["poe2scout_priors_count"] == 1

        priors = client.get("/api/market/priors", params={"league": LEAGUE, "item_name": "Pillar of the Caged God"})
        assert priors.status_code == 200
        p = priors.json()[0]
        assert p["source"] == "poe.ninja+poe2scout"
        assert p["primary_exalt"] == pytest.approx(45.0)
        assert p["volume_exalt"] == pytest.approx(50.0)
        assert p["sparkline"] == [40.0, 50.0]

        rv = client.get("/api/market/rune-value", params={"league": LEAGUE, "rune_name": "Perfect Iron Rune"})
        assert rv.status_code == 200
        assert rv.json()["exalt_value"] == pytest.approx(15.0)
        assert rv.json()["source"] == "poe.ninja"

        # Discrepancy calculation check on MarketService directly.
        merged = app.state.market.get_item_prior(LEAGUE, "Pillar of the Caged God", reference_p50_exalt=54.0)
        assert merged is not None and merged.discrepancy_pct == pytest.approx(20.0)

        wls = client.get("/api/watchlists")
        assert wls.status_code == 200
        assert wls.json()[0]["market_prior"]["primary_exalt"] == pytest.approx(45.0)

        # Verify /live-hit forwards league and rune_valuer to scorer.score.
        lh = client.post("/api/watchlists/s-pillar/live-hit", json={
            "league": LEAGUE, "search_url": "", "source": "live",
            "items": [_raw_entry("lh-1", 10.0), _raw_entry("lh-2", 12.0)],
        })
        assert lh.status_code == 200
        assert len(scorer.score_calls) == 2
        assert scorer.score_calls[0]["league"] == LEAGUE
        assert scorer.score_calls[0]["rune_valuer"] is app.state.rune_valuer


def test_import_raw_normalized_csv_dedup_quarantine_and_zero_alerts(tmp_path: Path) -> None:
    alerts = _FakeAlerts()
    scorer = _SpyScorer()
    app = create_app(
        db_path=tmp_path / "import.db",
        models_dir=tmp_path / "models",
        fx_service=_FakeFX(),
        alert_dispatcher=alerts,
        scorer=scorer,
        enable_startup_fx_refresh=False,
    )
    with TestClient(app) as client:
        # 1) raw_fetch: valid, dup, empty ID, non-positive, unknown currency (quarantined), invalid non-dict.
        r1 = client.post("/api/listings/import", json={
            "search_id": "imp-raw",
            "league": LEAGUE,
            "raw_items": [
                _raw_entry("r1", 10.0, "exalted"),
                _raw_entry("r1", 9.0, "exalted"),
                _raw_entry("", 10.0, "exalted"),
                _raw_entry("r-zero", 0.0, "exalted"),
                _raw_entry("r-neg", -5.0, "exalted"),
                _raw_entry("r-q", 3.0, "mirror-shard-fake"),
                {},
            ],
            "retrain": True,
        })
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1 == {"search_id": "imp-raw", "imported": 2, "skipped": 5, "quarantined": 1, "retrained": False, "model_mode": None}
        stored = app.state.repo.get_listings_for_renorm("imp-raw")
        assert len(stored) == 2

        # 2) normalized (auto-detected) with 20 items triggers retrain.
        norm_items = [
            {
                "listing_id": f"n{i}", "item_name": "Pillar of the Caged God", "base_type": "Long Quarterstaff",
                "price_amount": 10.0 + i, "price_currency": "exalted", "mods": {"m1": float(i)},
            }
            for i in range(20)
        ] + [
            {"listing_id": "", "item_name": "Bad", "price_amount": 5.0, "price_currency": "exalted"},
            {"listing_id": "n-bad", "item_name": "Bad", "price_amount": 0.0, "price_currency": "exalted"},
        ]
        r2 = client.post("/api/listings/import", json={
            "search_id": "imp-norm", "league": LEAGUE, "normalized_items": norm_items, "retrain": True,
        })
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["imported"] == 20 and d2["skipped"] == 2 and d2["retrained"] is True and d2["model_mode"] == "dual"
        assert scorer.train_calls == 1

        # 3) csv (auto-detected) with UTF-8 BOM, dup, non-positive price, unknown currency.
        csv_text = (
            "\ufeffitem_name,base_type,price_amount,price_currency,corrupted,socket_count,quality,ilvl,granted_skill_level,indexed_at,account_name,listing_id\n"
            "Alpha's Howl,Armoured Cap,50,exalted,true,2,20,82,0,2026-12-26T00:00:00Z,sellerA,c1\n"
            "Alpha's Howl,Armoured Cap,45,exalted,false,1,0,80,0,2026-12-26T00:00:00Z,sellerA,c1\n"
            "Alpha's Howl,Armoured Cap,0,exalted,false,0,0,80,0,2026-12-26T00:00:00Z,sellerB,c-zero\n"
            "Alpha's Howl,Armoured Cap,2,fake-coin,false,0,0,80,0,2026-12-26T00:00:00Z,sellerC,c-q\n"
        )
        r3 = client.post("/api/listings/import", json={
            "search_id": "imp-csv", "league": LEAGUE, "csv_text": csv_text, "retrain": False,
        })
        assert r3.status_code == 200
        assert r3.json() == {"search_id": "imp-csv", "imported": 2, "skipped": 2, "quarantined": 1, "retrained": False, "model_mode": None}

        # Verify source='import' and zero alerts / zero live_events.
        assert all(r["source"] == "import" for r in app.state.repo.get_training_listings("imp-csv", instant_buyout_only=False))
        assert alerts.dispatched == []
        assert app.state.repo.list_events(limit=50) == []

        # 4) Over 1000 rows rejected with 422.
        r_big = client.post("/api/listings/import", json={
            "search_id": "imp-big", "league": LEAGUE,
            "raw_items": [_raw_entry(f"b{i}", 5.0) for i in range(1001)],
        })
        assert r_big.status_code == 422
