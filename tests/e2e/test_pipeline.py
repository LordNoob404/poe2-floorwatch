"""End-to-end integration tests verifying all 6 poe2-floorwatch acceptance gates."""

from __future__ import annotations

import json
import random
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.alerts.dispatcher import AlertDispatcher
from app.db.database import init_db
from app.db.repository import Repository
from app.fx.providers import parse_poeninja_overview
from app.fx.service import FXService
from app.main import create_app

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"
LEAGUE = "Conquerors of Wraeclast"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _seed_fx_from_fixture(db_path: Path) -> None:
    init_db(db_path)
    repo = Repository(db_path)
    payload = json.loads((FIXTURES / "fx_poeninja_sample.json").read_text(encoding="utf-8"))
    rates, volumes = parse_poeninja_overview(payload, LEAGUE)
    # Ensure illiquid currency test slug is absent or below 50 ex
    repo.save_fx_rates(
        league=LEAGUE,
        provider="poe.ninja",
        fetched_at=_now_iso(),
        rates=rates,
        volumes=volumes,
    )


def _make_liminal_coil(
    listing_id: str,
    skill_level: int,
    price_amount: float,
    price_currency: str,
    chaos_curse: int,
    phys_curse: int,
    cast_speed: int,
    more_spell: int,
    *,
    corrupted: bool = False,
    enchant_spell: bool = False,
    fee: dict[str, Any] | None = None,
    indexed_at: str | None = None,
) -> dict[str, Any]:
    enchant_mods = ["+1 to Level of all Spell Skills"] if enchant_spell else []
    enchant_hashes = [["enchant.stat_124131830", [0]]] if enchant_spell else []
    enchant_meta = (
        [{"magnitudes": [{"hash": "enchant.stat_124131830", "min": "1", "max": "1"}]}]
        if enchant_spell
        else []
    )
    listing: dict[str, Any] = {
        "method": "instant" if fee is not None else "psapi",
        "indexed": indexed_at or _now_iso(),
        "price": {"type": "~price", "amount": price_amount, "currency": price_currency},
    }
    if fee is not None:
        listing["fee"] = fee
    return {
        "id": listing_id,
        "listing": listing,
        "item": {
            "name": "Liminal Coil",
            "typeLine": "Twisted Wand",
            "baseType": "Twisted Wand",
            "rarity": "Unique",
            "frameType": 3,
            "ilvl": 82,
            "corrupted": corrupted,
            "sockets": [],
            "properties": [{"name": "Quality", "values": [["+20%", 1]], "displayMode": 0}],
            "grantedSkills": [
                {"name": f"Grants Skill: Level {skill_level} Coiling Bolts", "values": [], "displayMode": 0}
            ],
            "enchantMods": enchant_mods,
            "explicitMods": [
                f"Hits gain {chaos_curse}% of Damage as Extra Chaos Damage per Curse on target",
                f"Hits gain {phys_curse}% of Damage as Extra Physical Damage per Curse on target",
                f"{cast_speed}% increased Cast Speed",
                f"{more_spell}% more Spell Damage",
            ],
            "extended": {
                "hashes": {
                    "explicit": [
                        ["explicit.stat_chaos_per_curse", [0]],
                        ["explicit.stat_phys_per_curse", [1]],
                        ["explicit.stat_cast_speed", [2]],
                        ["explicit.stat_more_spell_dmg", [3]],
                    ],
                    "enchant": enchant_hashes,
                    "implicit": [],
                },
                "mods": {
                    "explicit": [
                        {"magnitudes": [{"hash": "explicit.stat_chaos_per_curse", "min": "23", "max": "31"}]},
                        {"magnitudes": [{"hash": "explicit.stat_phys_per_curse", "min": "23", "max": "31"}]},
                        {"magnitudes": [{"hash": "explicit.stat_cast_speed", "min": "15", "max": "25"}]},
                        {"magnitudes": [{"hash": "explicit.stat_more_spell_dmg", "min": "20", "max": "30"}]},
                    ],
                    "enchant": enchant_meta,
                },
            },
        },
    }


def _make_alphas_howl(
    listing_id: str,
    sockets: int,
    price_amount: float,
    price_currency: str,
    spirit: int,
    evasion: int,
    cold_res: int,
    *,
    corrupted: bool = False,
    spirit_enchant: int | None = None,
    indexed_at: str | None = None,
) -> dict[str, Any]:
    enchant_mods = [f"+{spirit_enchant} to Spirit"] if spirit_enchant is not None else []
    enchant_hashes = [["enchant.stat_3981240776", [0]]] if spirit_enchant is not None else []
    enchant_meta = (
        [{"magnitudes": [{"hash": "enchant.stat_3981240776", "min": "20", "max": "30"}]}]
        if spirit_enchant is not None
        else []
    )
    return {
        "id": listing_id,
        "listing": {
            "method": "instant",
            "indexed": indexed_at or _now_iso(),
            "price": {"type": "~price", "amount": price_amount, "currency": price_currency},
            "fee": {"amount": 12000, "currency": "gold"},
        },
        "item": {
            "name": "Alpha's Howl",
            "typeLine": "Plumed Cap",
            "baseType": "Plumed Cap",
            "rarity": "Unique",
            "frameType": 3,
            "ilvl": 81,
            "corrupted": corrupted,
            "sockets": [{"group": 0, "type": "S"} for _ in range(sockets)],
            "properties": [{"name": "Quality", "values": [["+20%", 1]], "displayMode": 0}],
            "enchantMods": enchant_mods,
            "explicitMods": [
                f"+{spirit} to Spirit",
                f"{evasion}% increased Evasion Rating",
                f"+{cold_res}% to Cold Resistance",
            ],
            "extended": {
                "hashes": {
                    "explicit": [
                        ["explicit.stat_spirit", [0]],
                        ["explicit.stat_evasion_pct", [1]],
                        ["explicit.stat_cold_res", [2]],
                    ],
                    "enchant": enchant_hashes,
                },
                "mods": {
                    "explicit": [
                        {"magnitudes": [{"hash": "explicit.stat_spirit", "min": "80", "max": "100"}]},
                        {"magnitudes": [{"hash": "explicit.stat_evasion_pct", "min": "100", "max": "140"}]},
                        {"magnitudes": [{"hash": "explicit.stat_cold_res", "min": "25", "max": "40"}]},
                    ],
                    "enchant": enchant_meta,
                },
            },
        },
    }


def _build_liminal_pool(seed: int = 42) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    now = datetime.now(timezone.utc)

    def _rand_indexed() -> str:
        return (now - timedelta(hours=rng.uniform(0.5, 72.0))).isoformat().replace("+00:00", "Z")

    items: list[dict[str, Any]] = []
    # Mix in real fixture items first (note lc_009 has no fee)
    raw_fixture = json.loads((FIXTURES / "liminal_coil_fetch.json").read_text(encoding="utf-8"))
    for entry in raw_fixture["result"]:
        cloned = json.loads(json.dumps(entry))
        cloned["listing"]["indexed"] = _rand_indexed()
        items.append(cloned)

    # 130 Level 20 Coiling Bolts priced 12-25 divines
    for i in range(130):
        c = rng.randint(23, 31)
        p = rng.randint(23, 31)
        cs = rng.randint(15, 25)
        ms = rng.randint(20, 30)
        roll_frac = ((c - 23) / 8 + (p - 23) / 8 + (cs - 15) / 10 + (ms - 20) / 10) / 4.0
        div_price = round(12.0 + roll_frac * 13.0 + rng.uniform(-0.4, 0.4), 2)
        items.append(
            _make_liminal_coil(
                f"syn_lc20_{i:03d}",
                skill_level=20,
                price_amount=max(12.0, div_price),
                price_currency="divine",
                chaos_curse=c,
                phys_curse=p,
                cast_speed=cs,
                more_spell=ms,
                fee={"amount": 22000, "currency": "gold"},
                indexed_at=_rand_indexed(),
            )
        )

    # 60 Level 18-19 Coiling Bolts priced 1-4 divines
    for i in range(60):
        lvl = 19 if i < 35 else 18
        c = rng.randint(23, 31)
        p = rng.randint(23, 31)
        cs = rng.randint(15, 25)
        ms = rng.randint(20, 30)
        roll_frac = ((c - 23) / 8 + (p - 23) / 8 + (cs - 15) / 10 + (ms - 20) / 10) / 4.0
        div_price = round((1.5 if lvl == 19 else 1.0) + roll_frac * 2.2 + rng.uniform(-0.2, 0.2), 2)
        items.append(
            _make_liminal_coil(
                f"syn_lc_low_{i:03d}",
                skill_level=lvl,
                price_amount=max(1.0, div_price),
                price_currency="divine",
                chaos_curse=c,
                phys_curse=p,
                cast_speed=cs,
                more_spell=ms,
                fee={"amount": 8000, "currency": "gold"},
                indexed_at=_rand_indexed(),
            )
        )
    return items


def _build_alphas_howl_pool(seed: int = 99) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    now = datetime.now(timezone.utc)

    def _rand_indexed() -> str:
        return (now - timedelta(hours=rng.uniform(0.5, 72.0))).isoformat().replace("+00:00", "Z")

    items: list[dict[str, Any]] = []
    # 80 1-socket plain ~1 div
    for i in range(80):
        s = rng.randint(80, 100)
        e = rng.randint(100, 140)
        r = rng.randint(25, 40)
        price = round(0.9 + ((s - 80) / 20) * 0.5 + rng.uniform(-0.1, 0.1), 2)
        items.append(_make_alphas_howl(f"ah1_{i:03d}", 1, max(0.7, price), "divine", s, e, r, indexed_at=_rand_indexed()))

    # 70 2-socket plain ~5 div
    for i in range(70):
        s = rng.randint(80, 100)
        e = rng.randint(100, 140)
        r = rng.randint(25, 40)
        price = round(4.5 + ((s - 80) / 20) * 1.6 + rng.uniform(-0.2, 0.2), 2)
        items.append(_make_alphas_howl(f"ah2_{i:03d}", 2, max(4.0, price), "divine", s, e, r, indexed_at=_rand_indexed()))

    # 50 2-socket +Spirit corrupted ~18 div
    for i in range(50):
        s = rng.randint(80, 100)
        e = rng.randint(100, 140)
        r = rng.randint(25, 40)
        enc = rng.randint(20, 30)
        price = round(16.5 + ((s - 80) / 20) * 3.0 + ((enc - 20) / 10) * 2.0 + rng.uniform(-0.3, 0.3), 2)
        items.append(
            _make_alphas_howl(
                f"ah2s_{i:03d}",
                2,
                max(15.5, price),
                "divine",
                s,
                e,
                r,
                corrupted=True,
                spirit_enchant=enc,
                indexed_at=_rand_indexed(),
            )
        )
    return items


@pytest.fixture
def env(tmp_path: Path):
    db_path = tmp_path / "floorwatch_e2e.db"
    models_dir = tmp_path / "models"
    sounds_dir = tmp_path / "sounds"
    _seed_fx_from_fixture(db_path)

    played: list[tuple[str, int]] = []

    def spy_player(wav_path: Path, tier: int) -> None:
        played.append((wav_path.name, tier))

    repo = Repository(db_path)
    fx = FXService(repo=repo, ttl_hours=24.0)
    alerts = AlertDispatcher(sounds_dir=sounds_dir, webhook_url="", audio_player=spy_player)
    app = create_app(
        db_path=db_path,
        models_dir=models_dir,
        fx_service=fx,
        alert_dispatcher=alerts,
        enable_startup_fx_refresh=False,
    )
    with TestClient(app) as client:
        yield client, app, played


def test_gate1_liminal_coil_cliff_separation_and_gate6_latency_sse_dedup(env) -> None:
    client, app, played = env
    pool = _build_liminal_pool()

    # Bootstrap 200 Liminal Coils
    boot = client.post(
        "/api/watchlists/bootstrap",
        json={
            "search_id": "EB3jnpzzt5",
            "label": "Liminal Coil",
            "league": LEAGUE,
            "search_url": "https://www.pathofexile.com/trade2/search/poe2/Conquerors%20of%20Wraeclast/EB3jnpzzt5",
            "instant_buyout_only": True,
            "items": pool,
        },
    )
    assert boot.status_code == 200, boot.text
    bdata = boot.json()
    assert bdata["ingested"] == 200
    assert bdata["model_mode"] == "dual"
    assert bdata["cv_mdape"] is not None

    # Subscribe to SSE bus to verify live_hit emission (Gate 6)
    sse_queue = app.state.sse_bus.subscribe()
    try:
        # Gate 1a: Level 19 Liminal Coil with 99th-pct rolls @ 3 div must NOT trigger Tier 2/3
        lvl19_hit = _make_liminal_coil(
            "probe_lvl19_high",
            skill_level=19,
            price_amount=3.0,
            price_currency="divine",
            chaos_curse=31,
            phys_curse=31,
            cast_speed=25,
            more_spell=30,
            fee={"amount": 9000, "currency": "gold"},
        )
        r1 = client.post(
            "/api/watchlists/EB3jnpzzt5/live-hit",
            json={"league": LEAGUE, "search_url": "https://www.pathofexile.com/trade2/search/poe2/EB3jnpzzt5/live", "source": "live", "items": [lvl19_hit]},
        )
        assert r1.status_code == 200
        hit19 = r1.json()["results"][0]
        assert hit19["bucket_key"].startswith("skill19|"), hit19
        assert hit19["tier"] < 2, f"False alarm on Level 19: {hit19}"

        # Gate 1b + Gate 6 latency: warm Level 20 top-1% roll @ 7 div must fire Tier 3 in < 50 ms
        lvl20_jackpot = _make_liminal_coil(
            "probe_lvl20_jackpot",
            skill_level=20,
            price_amount=7.0,
            price_currency="divine",
            chaos_curse=31,
            phys_curse=31,
            cast_speed=25,
            more_spell=30,
            fee={"amount": 22000, "currency": "gold"},
        )
        t0 = time.perf_counter()
        r2 = client.post(
            "/api/watchlists/EB3jnpzzt5/live-hit",
            json={"league": LEAGUE, "search_url": "https://www.pathofexile.com/trade2/search/poe2/EB3jnpzzt5/live", "source": "live", "items": [lvl20_jackpot]},
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert r2.status_code == 200
        hit20 = r2.json()["results"][0]
        assert hit20["bucket_key"].startswith("skill20|"), hit20
        assert hit20["tier"] == 3, f"Expected Tier 3 jackpot on Level 20 @ 7 div: {hit20}"
        assert hit20["alert_dispatched"] is True
        assert elapsed_ms < 50.0, f"Live-hit latency {elapsed_ms:.1f} ms exceeded 50 ms"

        # Matching WAV chime played
        assert played[-1] == ("tier3.wav", 3)

        # SSE live_hit emitted
        events_seen = []
        while not sse_queue.empty():
            events_seen.append(sse_queue.get_nowait())
        assert any(e["event"] == "live_hit" and e["data"]["listing_id"] == "probe_lvl20_jackpot" for e in events_seen)

        # Gate 6 dedup: identical listing_id + price must NOT re-alert
        played_count = len(played)
        r3 = client.post(
            "/api/watchlists/EB3jnpzzt5/live-hit",
            json={"league": LEAGUE, "search_url": "https://www.pathofexile.com/trade2/search/poe2/EB3jnpzzt5/live", "source": "live", "items": [lvl20_jackpot]},
        )
        assert r3.status_code == 200
        hit20_dup = r3.json()["results"][0]
        assert hit20_dup["alert_dispatched"] is False
        assert len(played) == played_count

        # >= 5% price drop MUST re-alert
        lvl20_drop = json.loads(json.dumps(lvl20_jackpot))
        lvl20_drop["listing"]["price"]["amount"] = 6.5  # ~7.1% drop
        r4 = client.post(
            "/api/watchlists/EB3jnpzzt5/live-hit",
            json={"league": LEAGUE, "search_url": "https://www.pathofexile.com/trade2/search/poe2/EB3jnpzzt5/live", "source": "live", "items": [lvl20_drop]},
        )
        assert r4.status_code == 200
        assert r4.json()["results"][0]["alert_dispatched"] is True
        assert len(played) == played_count + 1
    finally:
        app.state.sse_bus.unsubscribe(sse_queue)


def test_gate2_alphas_howl_socket_and_spirit_bucketing(env) -> None:
    client, _app, played = env
    pool = _build_alphas_howl_pool()

    boot = client.post(
        "/api/watchlists/bootstrap",
        json={
            "search_id": "AHowlTest1",
            "label": "Alpha's Howl",
            "league": LEAGUE,
            "search_url": "https://www.pathofexile.com/trade2/search/poe2/AHowlTest1",
            "instant_buyout_only": True,
            "items": pool,
        },
    )
    assert boot.status_code == 200
    assert boot.json()["ingested"] == 200
    assert boot.json()["model_mode"] == "dual"

    # 2-socket + +Spirit corrupted enchant @ 10 div -> must bucket with Spirit Tier (~18 div) and fire Tier 2 or 3
    probe = _make_alphas_howl(
        "ah_probe_2s_spirit",
        sockets=2,
        price_amount=10.0,
        price_currency="divine",
        spirit=96,
        evasion=132,
        cold_res=36,
        corrupted=True,
        spirit_enchant=28,
    )
    r = client.post(
        "/api/watchlists/AHowlTest1/live-hit",
        json={"league": LEAGUE, "search_url": "https://www.pathofexile.com/trade2/search/poe2/AHowlTest1/live", "source": "live", "items": [probe]},
    )
    assert r.status_code == 200
    hit = r.json()["results"][0]
    assert "sock2|corr1|enc:enchant.stat_3981240776" in hit["bucket_key"], hit
    assert hit["tier"] in (2, 3), f"Expected Tier 2 or 3 on Alpha's Howl deal: {hit}"
    assert hit["model_floor_exalt"] is not None and hit["model_floor_exalt"] >= 15.0 * 351.0, hit
    assert hit["model_median_exalt"] is not None and hit["model_median_exalt"] >= hit["model_floor_exalt"], hit
    assert hit["spread_ratio"] is not None and hit["spread_ratio"] >= 0.0, hit
    assert hit["alert_dispatched"] is True
    assert played[-1][1] == hit["tier"]

    wls = client.get("/api/watchlists").json()
    ah_wl = next(w for w in wls if w["search_id"] == "AHowlTest1")
    assert ah_wl["cv_coverage"] is not None and 0.0 < ah_wl["cv_coverage"] <= 1.0
    assert ah_wl["cv_skill_score"] is not None and ah_wl["cv_skill_score"] > 0.0
    assert ah_wl["oof_sigma"] is not None and ah_wl["oof_sigma"] > 0.0


def test_gate3_cross_currency_normalization_and_quarantine(env) -> None:
    client, app, _played = env
    pool = _build_liminal_pool()[:35]
    # Add an unknown/illiquid listing inside bootstrap to confirm quarantine count & exclusion
    unknown_item = _make_liminal_coil(
        "unknown_curr_boot",
        skill_level=20,
        price_amount=5.0,
        price_currency="imaginary-orb",
        chaos_curse=28,
        phys_curse=28,
        cast_speed=20,
        more_spell=25,
        fee={"amount": 10000, "currency": "gold"},
    )
    pool.append(unknown_item)

    boot = client.post(
        "/api/watchlists/bootstrap",
        json={
            "search_id": "FXTest001",
            "label": "FX Norm Test",
            "league": LEAGUE,
            "search_url": "https://www.pathofexile.com/trade2/search/poe2/FXTest001",
            "instant_buyout_only": True,
            "items": pool,
        },
    )
    assert boot.status_code == 200
    assert boot.json()["quarantined"] >= 1

    # Confirm quarantined listing is excluded from active_listings used for training/scoring
    active = app.state.repo.get_active_listings("FXTest001", instant_buyout_only=True)
    assert all(row["listing_id"] != "unknown_curr_boot" for row in active)

    chaos_hit = _make_liminal_coil(
        "fx_chaos",
        20, 200.0, "chaos", 28, 28, 20, 25,
        fee={"amount": 15000, "currency": "gold"},
    )
    divine_hit = _make_liminal_coil(
        "fx_divine",
        20, 12.0, "divine", 28, 28, 20, 25,
        fee={"amount": 15000, "currency": "gold"},
    )
    illiquid_hit = _make_liminal_coil(
        "fx_illiquid",
        20, 2.0, "mystery-shard", 28, 28, 20, 25,
        fee={"amount": 15000, "currency": "gold"},
    )

    r = client.post(
        "/api/watchlists/FXTest001/live-hit",
        json={
            "league": LEAGUE,
            "search_url": "https://www.pathofexile.com/trade2/search/poe2/FXTest001/live",
            "source": "live",
            "items": [chaos_hit, divine_hit, illiquid_hit],
        },
    )
    assert r.status_code == 200
    by_id = {h["listing_id"]: h for h in r.json()["results"]}
    assert by_id["fx_chaos"]["fx_status"] == "ok"
    assert by_id["fx_chaos"]["listed_exalt"] is not None and by_id["fx_chaos"]["listed_exalt"] > 0
    assert by_id["fx_divine"]["fx_status"] == "ok"
    assert by_id["fx_divine"]["listed_exalt"] == pytest.approx(12.0 * 351.0, rel=1e-3)
    assert by_id["fx_illiquid"]["fx_status"] == "quarantined"
    assert by_id["fx_illiquid"]["listed_exalt"] is None
    assert by_id["fx_illiquid"]["tier"] == 0


def test_gate4_low_sample_pareto_only_degradation(env) -> None:
    client, _app, _played = env
    small_pool = _build_liminal_pool()[:10]
    # Make all 10 instant-buyout Level 20 so Pareto comparables exist
    small_pool = [
        _make_liminal_coil(f"small_{i}", 20, 15.0 + i, "divine", 26, 26, 20, 25, fee={"amount": 15000, "currency": "gold"})
        for i in range(10)
    ]

    boot = client.post(
        "/api/watchlists/bootstrap",
        json={
            "search_id": "SmallPool1",
            "label": "Small Sample",
            "league": LEAGUE,
            "search_url": "https://www.pathofexile.com/trade2/search/poe2/SmallPool1",
            "instant_buyout_only": True,
            "items": small_pool,
        },
    )
    assert boot.status_code == 200
    assert boot.json()["model_mode"] == "pareto_only"

    probe = _make_liminal_coil("small_probe", 20, 8.0, "divine", 26, 26, 20, 25, fee={"amount": 15000, "currency": "gold"})
    r = client.post(
        "/api/watchlists/SmallPool1/live-hit",
        json={"league": LEAGUE, "search_url": "https://www.pathofexile.com/trade2/search/poe2/SmallPool1/live", "source": "live", "items": [probe]},
    )
    assert r.status_code == 200
    hit = r.json()["results"][0]
    assert hit["mode"] == "pareto_only"
    assert hit["pareto_floor_exalt"] is not None
    assert hit["model_floor_exalt"] is None
    assert hit["effective_floor_exalt"] == hit["pareto_floor_exalt"]


def test_gate5_extension_ratelimit_tests_pass() -> None:
    proc = subprocess.run(
        ["node", "--test", str(ROOT / "extension" / "tests" / "ratelimit.test.mjs")],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


def test_dashboard_and_health_endpoints(env) -> None:
    client, _app, _played = env
    h = client.get("/api/health")
    assert h.status_code == 200
    assert h.json()["status"] == "ok"

    idx = client.get("/")
    assert idx.status_code == 200
    assert "poe2-floorwatch" in idx.text.lower()

    css = client.get("/static/styles.css")
    assert css.status_code == 200

    js = client.get("/static/app.js")
    assert js.status_code == 200

    t3 = client.post("/api/alerts/test", json={"tier": 3})
    assert t3.status_code == 200
    assert t3.json() == {"dispatched": True, "sound": "tier3.wav"}


def test_v11_passive_gating_cross_league_fx_and_async_webhook(tmp_path: Path) -> None:
    import asyncio
    import httpx

    db_path = tmp_path / "v11_e2e.db"
    models_dir = tmp_path / "models"
    sounds_dir = tmp_path / "sounds"
    _seed_fx_from_fixture(db_path)

    played: list[tuple[str, int]] = []
    webhooks_received: list[dict[str, Any]] = []

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.25)
        webhooks_received.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(204)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(slow_handler))
    repo = Repository(db_path)
    fx = FXService(repo=repo, ttl_hours=24.0)
    alerts = AlertDispatcher(
        sounds_dir=sounds_dir,
        webhook_url="https://discord.example/webhook",
        audio_player=lambda p, t: played.append((p.name, t)),
        http_client=http_client,
    )
    app = create_app(
        db_path=db_path,
        models_dir=models_dir,
        fx_service=fx,
        alert_dispatcher=alerts,
        enable_startup_fx_refresh=False,
    )

    try:
        with TestClient(app) as client:
            pool = _build_liminal_pool()
            boot = client.post(
                "/api/watchlists/bootstrap",
                json={
                    "search_id": "V11Test",
                    "label": "Liminal V1.1",
                    "league": LEAGUE,
                    "search_url": "https://www.pathofexile.com/trade2/search/poe2/V11Test",
                    "instant_buyout_only": True,
                    "items": pool,
                },
            )
            assert boot.status_code == 200

            # 1. Cross-league FX safety: uncached league MUST quarantine instead of using Conquerors rates
            other_league_hit = _make_liminal_coil(
                "v11_other_league", 20, 7.0, "divine", 31, 31, 25, 30,
                fee={"amount": 22000, "currency": "gold"},
            )
            r_other = client.post(
                "/api/watchlists/V11Test/live-hit",
                json={
                    "league": "Standard",
                    "search_url": "https://www.pathofexile.com/trade2/search/poe2/V11Test",
                    "source": "live",
                    "items": [other_league_hit],
                },
            )
            assert r_other.status_code == 200
            h_other = r_other.json()["results"][0]
            assert h_other["fx_status"] == "quarantined"
            assert h_other["listed_exalt"] is None
            assert h_other["tier"] == 0

            # 2. Passive browsing must NOT dispatch alerts when alert_on_passive=False
            jackpot = _make_liminal_coil(
                "v11_passive_jackpot", 20, 7.0, "divine", 31, 31, 25, 30,
                fee={"amount": 22000, "currency": "gold"},
            )
            r_pass = client.post(
                "/api/watchlists/V11Test/live-hit",
                json={
                    "league": LEAGUE,
                    "search_url": "https://www.pathofexile.com/trade2/search/poe2/V11Test",
                    "source": "passive",
                    "items": [jackpot],
                },
            )
            assert r_pass.status_code == 200
            hp = r_pass.json()["results"][0]
            assert hp["source"] == "passive"
            assert hp["tier"] == 3
            assert hp["alert_dispatched"] is False
            assert played == []

            # 3. Opt in to passive alerts via PATCH /config -> slow 250ms Discord webhook MUST stay non-blocking (< 50 ms)
            patch = client.patch("/api/watchlists/V11Test/config", json={"alert_on_passive": True})
            assert patch.status_code == 200
            assert patch.json()["config"]["alert_on_passive"] is True

            t0 = time.perf_counter()
            r_pass2 = client.post(
                "/api/watchlists/V11Test/live-hit",
                json={
                    "league": LEAGUE,
                    "search_url": "https://www.pathofexile.com/trade2/search/poe2/V11Test",
                    "source": "passive",
                    "items": [jackpot],
                },
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert r_pass2.status_code == 200
            hp2 = r_pass2.json()["results"][0]
            assert hp2["alert_dispatched"] is True
            assert elapsed_ms < 50.0, f"Slow webhook blocked /live-hit: {elapsed_ms:.1f} ms"
            assert played == [("tier3.wav", 3)]
        assert len(webhooks_received) == 1
    finally:
        asyncio.run(http_client.aclose())
        repo.close()


def test_v12_v13_e2e_discrete_dp_dedup_survival_and_lifecycle(env) -> None:
    client, app, played = env
    raw_fixture = json.loads((FIXTURES / "liminal_coil_fetch.json").read_text(encoding="utf-8"))
    lc6_perfect = json.loads(json.dumps(raw_fixture["result"][5]))  # lc_006_lvl19_high (31/31/25/30)
    lc6_perfect["id"] = "lc6_dp_probe"
    lc6_perfect["listing"]["indexed"] = _now_iso()
    lc6_perfect["listing"]["price"]["amount"] = 10.0

    pool = _build_liminal_pool()
    # Add a clear ephemeral listing that will disappear on re-bootstrap
    vanishing = _make_liminal_coil(
        "vanish_sold_01", 20, 14.0, "divine", 28, 28, 21, 26, fee={"amount": 20000, "currency": "gold"}
    )
    pool.append(vanishing)
    boot = client.post(
        "/api/watchlists/bootstrap",
        json={
            "search_id": "V12LC",
            "label": "Liminal V1.2",
            "league": LEAGUE,
            "search_url": "https://www.pathofexile.com/trade2/search/poe2/V12LC",
            "instant_buyout_only": True,
            "items": pool,
        },
    )
    assert boot.status_code == 200
    all_ids_before = [it["id"] for it in pool]

    # 1. Exact discrete DP roll percentile: perfect 4-mod roll hits <= 0.02% (reachable Tier 3 roll gate!)
    r_perf = client.post(
        "/api/watchlists/V12LC/live-hit",
        json={
            "league": LEAGUE,
            "search_url": "https://www.pathofexile.com/trade2/search/poe2/V12LC",
            "source": "passive",
            "items": [lc6_perfect],
        },
    )
    assert r_perf.status_code == 200
    hp = r_perf.json()["results"][0]
    assert hp["roll_top_pct"] == pytest.approx(100.0 / (9 * 9 * 11 * 11), rel=1e-2)
    assert hp["roll_top_pct"] < 1.0
    assert hp["fee_gold"] == 8500
    assert hp["deal_score"] is not None

    # 2. Passive-then-live dedup (no infinite re-alert on second live hit!)
    jackpot = _make_liminal_coil(
        "v12_passive_then_live", 20, 7.0, "divine", 31, 31, 25, 30, fee={"amount": 22000, "currency": "gold"}
    )
    r_p = client.post(
        "/api/watchlists/V12LC/live-hit",
        json={"league": LEAGUE, "search_url": "https://www.pathofexile.com/trade2/search/poe2/V12LC", "source": "passive", "items": [jackpot]},
    )
    assert r_p.json()["results"][0]["alert_dispatched"] is False
    assert r_p.json()["results"][0]["exalt_per_10k_gold"] is not None
    assert r_p.json()["results"][0]["deal_score"] is not None
    assert len(played) == 0

    r_l1 = client.post(
        "/api/watchlists/V12LC/live-hit",
        json={"league": LEAGUE, "search_url": "https://www.pathofexile.com/trade2/search/poe2/V12LC", "source": "live", "items": [jackpot]},
    )
    assert r_l1.json()["results"][0]["alert_dispatched"] is True
    assert len(played) == 1

    r_l2 = client.post(
        "/api/watchlists/V12LC/live-hit",
        json={"league": LEAGUE, "search_url": "https://www.pathofexile.com/trade2/search/poe2/V12LC", "source": "live", "items": [jackpot]},
    )
    assert r_l2.json()["results"][0]["alert_dispatched"] is False
    assert len(played) == 1  # NO infinite re-alert!

    # 3. Disappearance tracking via all_result_ids: vanishing item becomes gone_at + estimated_sold=1 & evicted from active_cache
    remaining_ids = [lid for lid in all_ids_before if lid != "vanish_sold_01"]
    reboot = client.post(
        "/api/watchlists/bootstrap",
        json={
            "search_id": "V12LC",
            "label": "Liminal V1.2",
            "league": LEAGUE,
            "search_url": "https://www.pathofexile.com/trade2/search/poe2/V12LC",
            "instant_buyout_only": True,
            "items": pool[:10],
            "all_result_ids": remaining_ids,
        },
    )
    assert reboot.status_code == 200
    assert "vanish_sold_01" not in app.state.active_cache["V12LC"]
    training_rows = app.state.repo.get_training_listings("V12LC", instant_buyout_only=True)
    vanished = [r for r in training_rows if r["listing_id"] == "vanish_sold_01"]
    assert len(vanished) == 1 and vanished[0]["estimated_sold"] is True

    # 4. Watchlist diagnostics expose buckets, simulate, retrain, per-watchlist mute, delete
    wl_list = client.get("/api/watchlists").json()
    wl = next(w for w in wl_list if w["search_id"] == "V12LC")
    assert len(wl["buckets"]) >= 2

    sim = client.post("/api/watchlists/V12LC/simulate", json={"limit": 100})
    assert sim.status_code == 200
    assert sim.json()["evaluated"] >= 2
    assert sim.json()["would_alert_total"] >= 1

    ret = client.post("/api/watchlists/V12LC/retrain")
    assert ret.status_code == 200
    assert ret.json()["model_mode"] == "dual"

    # Per-watchlist mute suppresses alert even on live jackpot
    client.patch("/api/watchlists/V12LC/config", json={"muted": True})
    jackpot2 = _make_liminal_coil(
        "v12_muted_jackpot", 20, 6.0, "divine", 31, 31, 25, 30, fee={"amount": 22000, "currency": "gold"}
    )
    r_muted = client.post(
        "/api/watchlists/V12LC/live-hit",
        json={"league": LEAGUE, "search_url": "https://www.pathofexile.com/trade2/search/poe2/V12LC", "source": "live", "items": [jackpot2]},
    )
    assert r_muted.json()["results"][0]["tier"] == 3
    assert r_muted.json()["results"][0]["alert_dispatched"] is False

    # Delete cleans up DB, active_cache, and scorer bundle
    deleted = client.delete("/api/watchlists/V12LC")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "search_id": "V12LC"}
    assert "V12LC" not in app.state.active_cache
    assert client.get("/api/watchlists").json() == []


def test_item_name_pooling_across_searches_and_auto_attach(env) -> None:
    client, app, _ = env
    pool_full = _build_liminal_pool()
    # 15 items in Search A, 15 in Search B with 5 overlapping listing_ids -> 25 unique pooled
    search_a_items = pool_full[:15]
    search_b_items = pool_full[10:25]

    r_a = client.post(
        "/api/watchlists/bootstrap",
        json={
            "search_id": "LC_Search_A",
            "label": "Liminal Coil Cheap",
            "league": LEAGUE,
            "search_url": "https://www.pathofexile.com/trade2/search/poe2/LC_Search_A",
            "items": search_a_items,
        },
    )
    assert r_a.status_code == 200
    assert r_a.json()["model_mode"] == "pareto_only"  # only 15 items so far

    r_b = client.post(
        "/api/watchlists/bootstrap",
        json={
            "search_id": "LC_Search_B",
            "label": "Liminal Coil High",
            "league": LEAGUE,
            "search_url": "https://www.pathofexile.com/trade2/search/poe2/LC_Search_B",
            "items": search_b_items,
        },
    )
    assert r_b.status_code == 200
    assert r_b.json()["model_mode"] == "dual"  # 25 unique pooled >= 20!

    wls = {w["search_id"]: w for w in client.get("/api/watchlists").json()}
    assert wls["LC_Search_A"]["item_group"] == "unique:liminal coil"
    assert wls["LC_Search_B"]["item_group"] == "unique:liminal coil"
    assert wls["LC_Search_A"]["pool_listing_count"] == 25
    assert wls["LC_Search_B"]["pool_listing_count"] == 25
    assert wls["LC_Search_A"]["model_mode"] == "dual"
    assert wls["LC_Search_B"]["model_mode"] == "dual"

    # Unbootstrapped 3rd Live Search for Liminal Coil auto-attaches to the shared pool
    live_item = pool_full[30]
    r_c = client.post(
        "/api/watchlists/LC_Live_Filtered/live-hit",
        json={
            "league": LEAGUE,
            "search_url": "https://www.pathofexile.com/trade2/search/poe2/LC_Live_Filtered/live",
            "source": "live",
            "items": [live_item],
        },
    )
    assert r_c.status_code == 200
    assert r_c.json()["results"][0]["item_name"] == "Liminal Coil"
    assert r_c.json()["results"][0]["mode"] == "dual"

    # Item-name events filter aggregates across searches
    r_ev = client.get("/api/events?item_name=Liminal%20Coil")
    assert r_ev.status_code == 200
    ev_ids = {e["search_id"] for e in r_ev.json()}
    assert "LC_Live_Filtered" in ev_ids

    # Rare items stay isolated by search_id (never merged by random rare name)
    rare_items = [
        {
            "id": f"rare_{i}",
            "listing": {
                "method": "psapi",
                "indexed": _now_iso(),
                "price": {"type": "~b/o", "amount": 50 + i, "currency": "exalted"},
                "fee": 5000,
            },
            "item": {
                "name": "Dread Band",
                "baseType": "Gold Ring",
                "rarity": "Rare",
                "frameType": 2,
                "ilvl": 82,
                "identified": True,
            },
        }
        for i in range(3)
    ]
    rr = client.post(
        "/api/watchlists/bootstrap",
        json={
            "search_id": "Rare_Search_1",
            "label": "Rare Ring",
            "league": LEAGUE,
            "search_url": "https://www.pathofexile.com/trade2/search/poe2/Rare_Search_1",
            "items": rare_items,
        },
    )
    assert rr.status_code == 200
    wls_after = {w["search_id"]: w for w in client.get("/api/watchlists").json()}
    assert wls_after["Rare_Search_1"]["item_group"] == "search:Rare_Search_1"
