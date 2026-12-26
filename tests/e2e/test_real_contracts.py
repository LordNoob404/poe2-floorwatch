"""Real unmocked cross-module integration tests (P0 #5).

Uses real Repository, PoE2FeatureExtractor, FloorScorer, MarketService, FXService,
LogBus, query_decoder, auto_watchlist, and create_app(). Only outbound HTTP (FX)
uses httpx.MockTransport so tests run offline deterministically.
"""

from __future__ import annotations

import base64
import gzip
import json
import math
import random
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.alerts.dispatcher import AlertDispatcher
from app.db.database import init_db
from app.db.maintenance import gc_orphan_model_artifacts, prune_model_snapshots
from app.db.repository import Repository
from app.fx.providers import PoeNinjaProvider
from app.fx.service import FXService
from app.main import create_app

LEAGUE = "Conquerors of Wraeclast"


def _now_iso(offset_hours: float = 0.0) -> str:
    dt = datetime.now(timezone.utc) - timedelta(hours=offset_hours)
    return dt.isoformat().replace("+00:00", "Z")


def _encode_gzip_query(query: dict[str, Any]) -> str:
    raw = json.dumps(query, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(gzip.compress(raw)).decode("ascii").rstrip("=")


def _seed_fx(repo: Repository, divine_ex: float = 100.0, chaos_ex: float = 1.0) -> None:
    repo.save_fx_rates(
        league=LEAGUE,
        provider="poe.ninja",
        fetched_at=_now_iso(),
        rates={"exalted": 1.0, "divine": divine_ex, "chaos": chaos_ex, "alch": 1.0, "regal": 1.0},
        volumes={"exalted": 100000.0, "divine": 50000.0, "chaos": 20000.0, "alch": 5000.0, "regal": 5000.0},
    )


def _seed_rune_prior(repo: Repository, name: str = "Perfect Iron Rune", exalt_value: float = 200.0) -> None:
    repo.upsert_market_priors(
        [
            {
                "league": LEAGUE,
                "source": "poe.ninja",
                "category": "Runes",
                "item_key": name.lower(),
                "primary_exalt": exalt_value,
                "volume_exalt": 1500.0,
                "listing_count": 40,
                "meta": {"name": name},
                "fetched_at": _now_iso(),
            }
        ]
    )


def _make_item_entry(
    listing_id: str,
    price_amount: float,
    price_currency: str = "exalted",
    *,
    name: str = "Liminal Coil",
    base_type: str = "Twisted Wand",
    skill_level: int = 20,
    sockets: int = 0,
    socketed_rune_name: str | None = None,
    chaos_curse: int = 27,
    cast_speed: int = 20,
    corrupted: bool = False,
    offset_hours: float = 2.0,
    account: str | None = None,
) -> dict[str, Any]:
    socket_list: list[dict[str, Any]] = []
    socketed_items: list[dict[str, Any]] = []
    for i in range(sockets):
        socket_list.append({"group": 0, "type": "S"})
        if socketed_rune_name and i == 0:
            socketed_items.append(
                {
                    "socket": 0,
                    "frameType": 5,
                    "typeLine": socketed_rune_name,
                    "baseType": socketed_rune_name,
                    "properties": [],
                }
            )
    return {
        "id": listing_id,
        "listing": {
            "method": "instant",
            "indexed": _now_iso(offset_hours),
            "price": {"type": "~price", "amount": price_amount, "currency": price_currency},
            "fee": {"amount": 8000, "currency": "gold"},
            "account": {"name": account or f"Seller_{listing_id}#1000"},
        },
        "item": {
            "name": name,
            "typeLine": base_type,
            "baseType": base_type,
            "rarity": "Unique",
            "frameType": 3,
            "identified": True,
            "ilvl": 82,
            "corrupted": corrupted,
            "sockets": socket_list,
            "socketedItems": socketed_items,
            "properties": [{"name": "Quality", "values": [["+20%", 1]], "displayMode": 0}],
            "grantedSkills": [
                {"name": f"Grants Skill: Level {skill_level} Coiling Bolts", "values": [], "displayMode": 0}
            ],
            "explicitMods": [
                f"Hits gain {chaos_curse}% of Damage as Extra Chaos Damage per Curse on target",
                f"{cast_speed}% increased Cast Speed",
            ],
            "extended": {
                "hashes": {
                    "explicit": [
                        ["explicit.stat_chaos_per_curse", [0]],
                        ["explicit.stat_cast_speed", [1]],
                    ],
                    "enchant": [],
                    "implicit": [],
                },
                "mods": {
                    "explicit": [
                        {"magnitudes": [{"hash": "explicit.stat_chaos_per_curse", "min": "23", "max": "31"}]},
                        {"magnitudes": [{"hash": "explicit.stat_cast_speed", "min": "15", "max": "25"}]},
                    ],
                },
            },
        },
    }


def _build_silent_alerts() -> AlertDispatcher:
    return AlertDispatcher(audio_player=lambda _p, _t: None, webhook_url="", muted=True)


def test_real_bootstrap_suggestions_and_query_decode_roundtrip(tmp_path: Path) -> None:
    db_path = tmp_path / "real_sug.db"
    models_dir = tmp_path / "models"
    init_db(db_path)
    repo = Repository(db_path)
    _seed_fx(repo)
    repo.close()

    rng = random.Random(101)
    items: list[dict[str, Any]] = []
    for i in range(60):
        c = rng.randint(23, 31)
        s = rng.randint(15, 25)
        items.append(
            _make_item_entry(
                f"lc_{i}",
                price_amount=round(400.0 + (c - 23) * 35.0 + (s - 15) * 20.0 + rng.uniform(-30.0, 30.0), 1),
                chaos_curse=c,
                cast_speed=s,
                offset_hours=rng.uniform(0.5, 48.0),
            )
        )
    encoded_id = _encode_gzip_query(
        {
            "status": {"option": "securable"},
            "name": "Liminal Coil",
            "type": "Twisted Wand",
            "filters": {"misc_filters": {"filters": {"corrupted": {"option": "false"}}}},
        }
    )
    search_url = f"https://pathofexile2.com/trade/search/poe2/Conquerors%20of%20Wraeclast/{encoded_id}"

    app = create_app(
        db_path=db_path,
        models_dir=models_dir,
        alert_dispatcher=_build_silent_alerts(),
        enable_startup_fx_refresh=False,
    )
    with TestClient(app) as client:
        boot = client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": encoded_id,
                "label": "Liminal Coil Real",
                "league": LEAGUE,
                "search_url": search_url,
                "instant_buyout_only": True,
                "items": items,
            },
        )
        assert boot.status_code == 200, boot.text
        bdata = boot.json()
        assert bdata["ingested"] == 60
        assert bdata["model_mode"] == "dual"

        wls = client.get("/api/watchlists").json()
        assert len(wls) == 1
        sq = wls[0]["search_query"]
        assert sq is not None
        assert sq["item_name"] == "Liminal Coil"
        assert sq["corrupted"] is False
        assert sq["is_filtered"] is True

        gen = client.post("/api/suggestions/generate", params={"search_id": encoded_id, "min_samples": 40})
        assert gen.status_code == 200, gen.text
        sugs = gen.json()
        assert isinstance(sugs, list) and len(sugs) >= 1
        assert sugs[0]["sample_count"] >= 40
        assert sugs[0]["trade_url"]
        assert "t1_discount_pct" in sugs[0]["suggested_tiers"]


def test_real_net_rune_price_end_to_end_persistence_and_scoring(tmp_path: Path) -> None:
    db_path = tmp_path / "real_rune.db"
    models_dir = tmp_path / "models"
    init_db(db_path)
    repo = Repository(db_path)
    _seed_fx(repo)
    _seed_rune_prior(repo, "Perfect Iron Rune", exalt_value=200.0)
    repo.close()

    rng = random.Random(202)
    # Bare copies sit around 300 ex; copies with a 200 ex rune sit around 460 ex (net ~300 ex).
    items: list[dict[str, Any]] = []
    for i in range(30):
        has_rune = i % 2 == 0
        c = rng.randint(24, 30)
        s = rng.randint(16, 24)
        gross = 300.0 + (c - 24) * 10.0 + (s - 16) * 8.0 + (160.0 if has_rune else 0.0)
        items.append(
            _make_item_entry(
                f"rn_{i}",
                price_amount=round(gross, 1),
                sockets=1,
                socketed_rune_name="Perfect Iron Rune" if has_rune else None,
                chaos_curse=c,
                cast_speed=s,
                offset_hours=rng.uniform(1.0, 24.0),
            )
        )

    app = create_app(
        db_path=db_path,
        models_dir=models_dir,
        alert_dispatcher=_build_silent_alerts(),
        enable_startup_fx_refresh=False,
    )
    with TestClient(app) as client:
        sid = "REAL_RUNE_TEST"
        boot = client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": sid,
                "label": "Rune Test",
                "league": LEAGUE,
                "search_url": f"https://www.pathofexile.com/trade2/search/poe2/Standard/{sid}",
                "instant_buyout_only": True,
                "items": items,
            },
        )
        assert boot.status_code == 200, boot.text

        # Confirm DB persisted socketed_value_exalt and net_price_exalt.
        conn = sqlite3.connect(str(db_path))
        row_rune = conn.execute(
            "SELECT price_exalt, socketed_value_exalt, net_price_exalt FROM listings WHERE listing_id = 'rn_0'"
        ).fetchone()
        row_bare = conn.execute(
            "SELECT price_exalt, socketed_value_exalt, net_price_exalt FROM listings WHERE listing_id = 'rn_1'"
        ).fetchone()
        conn.close()
        assert row_rune is not None and row_rune[1] == pytest.approx(200.0)
        assert row_rune[2] == pytest.approx(max(0.0, row_rune[0] - 0.8 * 200.0))
        assert row_bare is not None and row_bare[1] == pytest.approx(0.0)
        assert row_bare[2] == pytest.approx(row_bare[0])

        patch = client.patch(f"/api/watchlists/{sid}/config", json={"use_net_rune_price": True})
        assert patch.status_code == 200, patch.text
        retrain = client.post(f"/api/watchlists/{sid}/retrain")
        assert retrain.status_code == 200, retrain.text

        # Live hit: gross 340 ex with a 200 ex rune -> net 180 ex (cheap vs net floor ~300 ex!).
        cand = _make_item_entry(
            "rn_cand",
            price_amount=340.0,
            sockets=1,
            socketed_rune_name="Perfect Iron Rune",
            chaos_curse=29,
            cast_speed=22,
            offset_hours=0.1,
        )
        hit_resp = client.post(
            f"/api/watchlists/{sid}/live-hit",
            json={"league": LEAGUE, "search_url": "", "source": "live", "items": [cand]},
        )
        assert hit_resp.status_code == 200, hit_resp.text
        hit = hit_resp.json()["results"][0]
        assert hit["listed_exalt"] == pytest.approx(340.0)
        assert hit["socketed_value_exalt"] == pytest.approx(200.0)
        assert hit["net_price_exalt"] == pytest.approx(180.0)
        assert hit["effective_floor_exalt"] is not None and hit["effective_floor_exalt"] > 220.0
        expected_abs = hit["effective_floor_exalt"] - 180.0
        assert hit["abs_savings_exalt"] == pytest.approx(expected_abs, rel=1e-3)
        assert hit["discount_pct"] == pytest.approx(expected_abs / hit["effective_floor_exalt"], rel=1e-3)
        assert hit["tier"] >= 1


def test_real_fx_refresh_drift_renorms_and_retrains(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "real_fx.db"
    models_dir = tmp_path / "models"
    init_db(db_path)
    repo = Repository(db_path)
    _seed_fx(repo, divine_ex=100.0)

    # Stub only outbound HTTP via httpx.MockTransport so real FXService + PoeNinjaProvider run.
    fx_payload = {
        "core": {"primary": "exalted", "items": [{"id": "exalted"}, {"id": "divine"}, {"id": "chaos"}]},
        "lines": [
            {"id": "divine", "primaryValue": 125.0, "volumePrimaryValue": 50000.0},
            {"id": "chaos", "primaryValue": 1.0, "volumePrimaryValue": 20000.0},
        ],
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        if "leagues" in str(request.url):
            return httpx.Response(200, json=[{"name": LEAGUE}])
        return httpx.Response(200, json=fx_payload)

    real_async_client = httpx.AsyncClient

    def _patched_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(_handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("app.fx.service.httpx.AsyncClient", _patched_client)
    fx_service = FXService(repo=repo, primary_provider=PoeNinjaProvider())

    items = [
        _make_item_entry(f"fx_{i}", price_amount=2.0 + (i % 5) * 0.5, price_currency="divine", offset_hours=1.0)
        for i in range(25)
    ]

    app = create_app(
        db_path=db_path,
        models_dir=models_dir,
        fx_service=fx_service,
        alert_dispatcher=_build_silent_alerts(),
        enable_startup_fx_refresh=False,
    )
    with TestClient(app) as client:
        sid = "REAL_FX_TEST"
        assert client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": sid,
                "label": "FX Drift Test",
                "league": LEAGUE,
                "search_url": "",
                "instant_buyout_only": True,
                "items": items,
            },
        ).status_code == 200

        # Refresh FX: divine jumped 100 -> 125 (+25% >= 10%).
        resp = client.post("/api/fx/refresh", json={"league": LEAGUE})
        assert resp.status_code == 200, resp.text
        assert resp.json()["rates"]["divine"] == pytest.approx(125.0)

        # Wait briefly for background retrain task scheduled by handle_fx_update.
        for _ in range(40):
            conn = sqlite3.connect(str(db_path))
            snaps = conn.execute("SELECT COUNT(*) FROM model_snapshots WHERE search_id = ?", (sid,)).fetchone()[0]
            px = conn.execute("SELECT price_exalt FROM listings WHERE listing_id = 'fx_0'").fetchone()[0]
            conn.close()
            if snaps >= 2 and math.isclose(px, 250.0, rel_tol=1e-4):
                break
            time.sleep(0.1)

        conn = sqlite3.connect(str(db_path))
        px_after = conn.execute("SELECT price_exalt FROM listings WHERE listing_id = 'fx_0'").fetchone()[0]
        snaps_after = conn.execute("SELECT COUNT(*) FROM model_snapshots WHERE search_id = ?", (sid,)).fetchone()[0]
        conn.close()
        assert px_after == pytest.approx(250.0)
        assert snaps_after >= 2


def test_real_verify_sold_retrain_maintenance_and_logs_export(tmp_path: Path) -> None:
    db_path = tmp_path / "real_sold.db"
    models_dir = tmp_path / "models"
    init_db(db_path)
    repo = Repository(db_path)
    _seed_fx(repo)
    repo.close()

    # Create orphan pickle file to verify GC cleans it up on maintenance/startup.
    models_dir.mkdir(parents=True, exist_ok=True)
    orphan = models_dir / "orphan_dead.pkl"
    orphan.write_bytes(b"stale")

    items = [
        _make_item_entry(f"sd_{i}", price_amount=100.0 + i * 5.0, offset_hours=1.5)
        for i in range(25)
    ]
    app = create_app(
        db_path=db_path,
        models_dir=models_dir,
        alert_dispatcher=_build_silent_alerts(),
        enable_startup_fx_refresh=False,
    )
    with TestClient(app) as client:
        assert not orphan.exists()  # startup GC removed orphan_dead.pkl
        sid = "REAL_SOLD_TEST"
        assert client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": sid,
                "label": "Sold Cycle Test",
                "league": LEAGUE,
                "search_url": "",
                "instant_buyout_only": True,
                "items": items,
            },
        ).status_code == 200

        cands = client.get(f"/api/watchlists/{sid}/verify-candidates?limit=5")
        assert cands.status_code == 200, cands.text
        cand_ids = [c["listing_id"] for c in cands.json()["candidates"]]
        assert len(cand_ids) >= 2

        ver = client.post(
            f"/api/watchlists/{sid}/verify-sold",
            json={
                "results": [
                    {"listing_id": cand_ids[0], "status": "gone"},
                    {"listing_id": cand_ids[1], "status": "present"},
                ]
            },
        )
        assert ver.status_code == 200, ver.text
        assert ver.json()["verified_gone"] == 1
        assert ver.json()["verified_present"] == 1

        retrain = client.post(f"/api/watchlists/{sid}/retrain")
        assert retrain.status_code == 200, retrain.text
        assert retrain.json()["model_mode"] == "dual"

        bundle = client.get("/api/logs/export?limit=50")
        assert bundle.status_code == 200
        assert "floorwatch-diagnostics.json" in bundle.headers.get("content-disposition", "")
        bjson = bundle.json()
        assert bjson["health"]["status"] == "ok"
        assert bjson["watchlists_count"] == 1

        # Also test direct pre-migration backup rotation on a legacy DB copy.
        legacy_db = tmp_path / "legacy.db"
        lconn = sqlite3.connect(str(legacy_db))
        lconn.execute(
            "CREATE TABLE watchlists (search_id TEXT PRIMARY KEY, label TEXT NOT NULL, league TEXT NOT NULL, search_url TEXT NOT NULL, instant_buyout_only INTEGER NOT NULL DEFAULT 1, config_json TEXT NOT NULL, created_at TEXT NOT NULL, last_bootstrapped_at TEXT, listing_count INTEGER NOT NULL DEFAULT 0)"
        )
        lconn.execute(
            "CREATE TABLE listings (listing_id TEXT NOT NULL, search_id TEXT NOT NULL, indexed_at TEXT, first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, gone_at TEXT, estimated_sold INTEGER NOT NULL DEFAULT 0, price_amount REAL, price_currency TEXT, price_exalt REAL, fx_status TEXT NOT NULL, has_buyout_fee INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT 'bootstrap', features_json TEXT, raw_json TEXT, PRIMARY KEY (search_id, listing_id))"
        )
        lconn.commit()
        lconn.close()
        init_db(legacy_db)
        backups = list((tmp_path / "backups").glob("legacy_*.db"))
        assert len(backups) == 1

        # Direct maintenance smoke check.
        mconn = sqlite3.connect(str(db_path))
        mconn.row_factory = sqlite3.Row
        assert prune_model_snapshots(mconn, keep_per_watchlist=5) >= 0
        assert gc_orphan_model_artifacts(mconn, models_dir) == 0
        mconn.close()
