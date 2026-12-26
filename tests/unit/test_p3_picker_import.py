"""Unit tests for P3 #28 (deterministic import IDs + help) and P3 #26 (poe.ninja item picker)."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.schemas import AlertTestResponse, FXSnapshot, ModelDiagnostics, ScoredHit

LEAGUE = "Dawn of the Hunt"
STATIC_DIR = Path(__file__).resolve().parents[2] / "backend" / "app" / "static"


class _FakeAlerts:
    def __init__(self) -> None:
        self._muted = False

    async def dispatch(self, hit: ScoredHit, search_url: str | None = None) -> bool:
        return True

    async def test_alert(self, tier: int) -> AlertTestResponse:
        return AlertTestResponse(dispatched=True, sound="test")

    def set_muted(self, muted: bool) -> None:
        self._muted = muted

    def is_muted(self) -> bool:
        return self._muted


class _FakeFX:
    def __init__(self, divine_rate: float = 300.0) -> None:
        self.snap = FXSnapshot(
            league=LEAGUE,
            fetched_at="2026-12-26T00:00:00+00:00",
            stale=False,
            provider="test",
            rates={"exalted": 1.0, "divine": divine_rate},
            volumes={"exalted": 1e9, "divine": 50000.0},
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
            return float(amount) * float(self.snap.rates["divine"]), "ok"
        return None, "quarantined"


class _NoopScorer:
    def train(self, search_id: str, listings: list[dict[str, Any]], config: Any, instant_buyout_only: bool = True, model_key: str | None = None) -> ModelDiagnostics:
        return ModelDiagnostics(sample_count=len(listings), mode="pareto_only", trained_at="2026-12-26T00:00:00+00:00")

    def score(self, *args: Any, **kwargs: Any) -> ScoredHit:
        raise NotImplementedError


def _make_app(tmp_path: Path, divine_rate: float = 300.0) -> Any:
    return create_app(
        db_path=tmp_path / "p3.db",
        models_dir=tmp_path / "models",
        fx_service=_FakeFX(divine_rate=divine_rate),
        alert_dispatcher=_FakeAlerts(),
        scorer=_NoopScorer(),
        enable_startup_fx_refresh=False,
    )


def _decode_trade_url(url: str) -> tuple[str, dict[str, Any]]:
    prefix = "https://www.pathofexile.com/trade2/search/poe2/"
    assert url.startswith(prefix)
    league_part, encoded = url[len(prefix):].split("/", 1)
    padded = encoded + "=" * (-len(encoded) % 4)
    raw = gzip.decompress(base64.urlsafe_b64decode(padded))
    return unquote(league_part), json.loads(raw.decode("utf-8"))


def _expected_imp_id(
    item_name: str,
    base_type: str,
    price_amount: float,
    price_currency: str,
    corrupted: bool = False,
    socket_count: int = 0,
    ilvl: int = 0,
    indexed_at: str = "",
    account_name: str = "",
    mods: dict[str, float] | None = None,
) -> str:
    sorted_mods = ",".join(f"{k}={float(v)}" for k, v in sorted((mods or {}).items()))
    payload = (
        f"{item_name}|{base_type}|{float(price_amount)}|{price_currency}|"
        f"{int(corrupted)}|{int(socket_count)}|{int(ilvl)}|{indexed_at}|{account_name}|{sorted_mods}"
    )
    return "imp_" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]


def test_import_deterministic_sha256_id_synthesis_and_dedup(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    expected_norm_id = _expected_imp_id(
        "Pillar of the Caged God", "Long Quarterstaff", 50.0, "exalted",
        corrupted=True, socket_count=2, ilvl=82,
        indexed_at="2026-12-26T00:00:00Z", account_name="sellerA",
        mods={"m_a": 10.0, "m_b": 20.0},
    )
    expected_csv_id = _expected_imp_id(
        "Alpha's Howl", "Armoured Cap", 100.0, "exalted",
        corrupted=False, socket_count=1, ilvl=80,
        indexed_at="2026-12-26T01:00:00Z", account_name="sellerB",
    )

    with TestClient(app) as client:
        # Normalized rows without listing_id: 2 identical (different mod dict order) + 1 invalid blank name + 1 invalid zero price.
        norm_payload = {
            "search_id": "synth-norm",
            "league": LEAGUE,
            "retrain": False,
            "normalized_items": [
                {
                    "item_name": "Pillar of the Caged God", "base_type": "Long Quarterstaff",
                    "price_amount": 50, "price_currency": "exalted", "corrupted": True,
                    "socket_count": 2, "ilvl": 82, "indexed_at": "2026-12-26T00:00:00Z",
                    "account_name": "sellerA", "mods": {"m_b": 20, "m_a": 10},
                },
                {
                    "listing_id": "   ",
                    "item_name": "Pillar of the Caged God", "base_type": "Long Quarterstaff",
                    "price_amount": 50.0, "price_currency": "exalted", "corrupted": True,
                    "socket_count": 2, "ilvl": 82, "indexed_at": "2026-12-26T00:00:00Z",
                    "account_name": "sellerA", "mods": {"m_a": 10.0, "m_b": 20.0},
                },
                {
                    "item_name": "   ", "price_amount": 10.0, "price_currency": "exalted",
                },
                {
                    "item_name": "Pillar of the Caged God", "price_amount": 0.0, "price_currency": "exalted",
                },
            ],
        }
        r1 = client.post("/api/listings/import", json=norm_payload)
        assert r1.status_code == 200
        assert r1.json()["imported"] == 1
        assert r1.json()["skipped"] == 3
        stored = app.state.repo.get_listings_for_renorm("synth-norm")
        assert len(stored) == 1
        assert stored[0]["listing_id"] == expected_norm_id

        # Re-importing the exact same normalized batch is idempotent (still 1 row in SQLite).
        r1_dup = client.post("/api/listings/import", json=norm_payload)
        assert r1_dup.status_code == 200
        assert len(app.state.repo.get_listings_for_renorm("synth-norm")) == 1
        assert app.state.repo.get_listings_for_renorm("synth-norm")[0]["listing_id"] == expected_norm_id

        # CSV rows with omitted listing_id: 2 identical rows + 1 negative price.
        csv_text = (
            "item_name,base_type,price_amount,price_currency,corrupted,socket_count,quality,ilvl,granted_skill_level,indexed_at,account_name,listing_id\n"
            "Alpha's Howl,Armoured Cap,100,exalted,false,1,0,80,0,2026-12-26T01:00:00Z,sellerB,\n"
            "Alpha's Howl,Armoured Cap,100.0,exalted,0,1,0,80,0,2026-12-26T01:00:00Z,sellerB,  \n"
            "Alpha's Howl,Armoured Cap,-5,exalted,false,0,0,80,0,2026-12-26T01:00:00Z,sellerC,\n"
        )
        r2 = client.post("/api/listings/import", json={
            "search_id": "synth-csv", "league": LEAGUE, "csv_text": csv_text, "retrain": False,
        })
        assert r2.status_code == 200
        assert r2.json()["imported"] == 1
        assert r2.json()["skipped"] == 2
        stored_csv = app.state.repo.get_listings_for_renorm("synth-csv")
        assert len(stored_csv) == 1
        assert stored_csv[0]["listing_id"] == expected_csv_id

        # Re-importing CSV stays at 1 row with the same deterministic ID.
        r2_dup = client.post("/api/listings/import", json={
            "search_id": "synth-csv", "league": LEAGUE, "csv_text": csv_text, "retrain": False,
        })
        assert r2_dup.status_code == 200
        assert len(app.state.repo.get_listings_for_renorm("synth-csv")) == 1
        assert app.state.repo.get_listings_for_renorm("synth-csv")[0]["listing_id"] == expected_csv_id


def test_import_cross_format_same_synthesized_id(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    csv_text = (
        "item_name,base_type,price_amount,price_currency,corrupted,socket_count,ilvl,indexed_at,account_name\n"
        "Ingenuity,Utility Belt,250,exalted,false,0,84,2026-12-26T02:00:00Z,trader1\n"
    )
    with TestClient(app) as client:
        client.post("/api/listings/import", json={
            "search_id": "same-pool", "league": LEAGUE, "csv_text": csv_text, "retrain": False,
        })
        client.post("/api/listings/import", json={
            "search_id": "same-pool", "league": LEAGUE, "retrain": False,
            "normalized_items": [{
                "item_name": "Ingenuity", "base_type": "Utility Belt",
                "price_amount": 250.0, "price_currency": "exalted",
                "corrupted": False, "socket_count": 0, "ilvl": 84,
                "indexed_at": "2026-12-26T02:00:00Z", "account_name": "trader1",
            }],
        })
        rows = app.state.repo.get_listings_for_renorm("same-pool")
        assert len(rows) == 1
        assert rows[0]["listing_id"].startswith("imp_")
        assert len(rows[0]["listing_id"]) == 24


def test_market_picker_filtering_sorting_exclusions_and_bands(tmp_path: Path) -> None:
    app = _make_app(tmp_path, divine_rate=300.0)
    with TestClient(app) as client:
        app.state.repo.upsert_market_priors([
            # High-priced divine-threshold unique (600 ex >= 300 * 1.5 = 450 ex).
            {
                "league": LEAGUE, "source": "poe.ninja", "category": "UniqueArmours",
                "item_key": "alpha's howl", "primary_exalt": 600.0, "volume_exalt": 900.0,
                "listing_count": 40, "trend_7d_pct": 12.4, "meta": {"name": "Alpha's Howl"},
            },
            # Mid-priced exalt-threshold unique (100 ex < 450 ex), highest volume.
            {
                "league": LEAGUE, "source": "poe.ninja", "category": "UniqueWeapons",
                "item_key": "pillar of the caged god", "primary_exalt": 100.0, "volume_exalt": 5000.0,
                "listing_count": 120, "trend_7d_pct": -4.2,
            },
            # Zero-price item -> no price bands.
            {
                "league": LEAGUE, "source": "poe.ninja", "category": "UniqueAccessories",
                "item_key": "mystery ring", "primary_exalt": 0.0, "volume_exalt": 10.0,
            },
            # Excluded categories: Runes, SoulCores, Idols.
            {"league": LEAGUE, "source": "poe.ninja", "category": "Runes", "item_key": "perfect iron rune", "primary_exalt": 15.0, "volume_exalt": 9999.0},
            {"league": LEAGUE, "source": "poe.ninja", "category": "SoulCores", "item_key": "soul core of azcapa", "primary_exalt": 25.0, "volume_exalt": 9999.0},
            {"league": LEAGUE, "source": "poe.ninja", "category": "Idols", "item_key": "azmeri idol", "primary_exalt": 50.0, "volume_exalt": 9999.0},
            # Excluded non-poe.ninja source.
            {"league": LEAGUE, "source": "poe2scout", "category": "UniqueWeapons", "item_key": "scout only blade", "primary_exalt": 200.0, "volume_exalt": 9999.0},
        ])

        r = client.get("/api/market/picker", params={"league": LEAGUE, "limit": 10})
        assert r.status_code == 200
        items = r.json()
        assert [i["item_key"] for i in items] == [
            "pillar of the caged god",
            "alpha's howl",
            "mystery ring",
        ]

        # Exalt-band item (100 ex).
        pillar = items[0]
        assert pillar["display_name"] == "Pillar of the Caged God"
        lg, q = _decode_trade_url(pillar["trade_url"])
        assert lg == LEAGUE
        assert q == {"status": {"option": "securable"}, "name": "Pillar of the Caged God"}
        assert len(pillar["price_bands"]) == 3
        p_low, p_mid, p_high = pillar["price_bands"]
        assert (p_low["currency"], p_low["min"], p_low["max"]) == ("exalted", None, 85.0)
        assert (p_mid["currency"], p_mid["min"], p_mid["max"]) == ("exalted", 85.0, 135.0)
        assert (p_high["currency"], p_high["min"], p_high["max"]) == ("exalted", 135.0, None)
        _, mid_q = _decode_trade_url(p_mid["trade_url"])
        assert mid_q["filters"]["trade_filters"]["filters"]["price"] == {"option": "exalted", "min": 85, "max": 135}

        # Divine-band item (600 ex / 300 = 2.0 div).
        alpha = items[1]
        assert alpha["display_name"] == "Alpha's Howl"
        assert len(alpha["price_bands"]) == 3
        a_low, a_mid, a_high = alpha["price_bands"]
        assert (a_low["currency"], a_low["min"], a_low["max"]) == ("divine", None, 1.7)
        assert (a_mid["currency"], a_mid["min"], a_mid["max"]) == ("divine", 1.7, 2.7)
        assert (a_high["currency"], a_high["min"], a_high["max"]) == ("divine", 2.7, None)
        _, high_q = _decode_trade_url(a_high["trade_url"])
        assert high_q["filters"]["trade_filters"]["filters"]["price"] == {"option": "divine", "min": 2.7}

        # Zero-price item has empty price_bands.
        assert items[2]["price_bands"] == []

        # Case-insensitive filtering & limit.
        rf = client.get("/api/market/picker", params={"league": LEAGUE, "q": "ALPHA"})
        assert rf.status_code == 200
        assert [i["item_key"] for i in rf.json()] == ["alpha's howl"]

        rl = client.get("/api/market/picker", params={"league": LEAGUE, "limit": 1})
        assert rl.status_code == 200
        assert len(rl.json()) == 1 and rl.json()[0]["item_key"] == "pillar of the caged god"

        # Invalid limit rejected by FastAPI validation.
        assert client.get("/api/market/picker", params={"limit": 0}).status_code == 422
        assert client.get("/api/market/picker", params={"limit": 101}).status_code == 422


def test_static_html_js_picker_and_import_help_wiring() -> None:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    main_js = (STATIC_DIR / "js" / "main.js").read_text(encoding="utf-8")
    picker_js = (STATIC_DIR / "js" / "item_picker.js").read_text(encoding="utf-8")
    market_css = (STATIC_DIR / "css" / "market.css").read_text(encoding="utf-8")

    for marker in ('id="btn-open-picker"', 'id="picker-modal"', 'id="picker-search"', '<details class="import-help">'):
        assert marker in html, f"Missing {marker} in index.html"
    assert "raw_fetch" in html and "normalized" in html and "csv" in html and "imp_" in html

    assert 'import { initItemPicker, openItemPicker } from "./item_picker.js"' in main_js
    assert 'getElementById("btn-open-picker")' in main_js
    assert "initItemPicker();" in main_js

    assert "/api/market/picker" in picker_js
    assert "export function initItemPicker" in picker_js
    assert "export function openItemPicker" in picker_js
    assert ".import-help" in market_css and ".picker-list" in market_css
