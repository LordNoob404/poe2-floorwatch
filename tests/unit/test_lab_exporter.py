"""Unit tests verifying read-only safety and zero-PII anonymization in studies/export_lab_data.py."""

from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.db.repository import Repository
from studies.export_lab_data import export_lab_snapshot


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def test_export_lab_snapshot_readonly_anonymized_and_complete(tmp_path: Path) -> None:
    db_path = tmp_path / "test_lab.db"
    out_dir = tmp_path / "snap"
    now = datetime(2026, 12, 26, 18, 0, 0, tzinfo=timezone.utc)

    repo = Repository(db_path)
    repo.upsert_watchlist("s1", "Threaded Light", "Conquerors", "https://pathofexile2.com/trade/search/poe2/Conquerors/s1", item_name="Threaded Light", item_group="unique:threaded light")

    secret_handle = "SuperSecretPlayer#9876"
    feats_1 = {
        "listing_id": "lid_1",
        "item_name": "Threaded Light",
        "base_type": "Woven Focus",
        "rarity": "unique",
        "identified": True,
        "corrupted": True,
        "socket_count": 1,
        "quality": 20,
        "ilvl": 80,
        "granted_skill_level": 0,
        "account_name": secret_handle,
        "fee_gold": 4500,
        "mod_values": {"explicit.stat_2412053423": 14.0, "explicit.stat_4015621042": 62.0},
        "mod_bounds": {"explicit.stat_2412053423": [8.0, 12.0], "explicit.stat_4015621042": [50.0, 70.0]},
        "mod_labels": {"explicit.stat_2412053423": "#% increased Spell Damage per 10 Spirit", "explicit.stat_4015621042": "#% increased Energy Shield"},
        "explicit_stat_hashes": ["explicit.stat_2412053423", "explicit.stat_4015621042"],
    }
    feats_2 = dict(feats_1, listing_id="lid_2", corrupted=False, mod_values={"explicit.stat_2412053423": 11.0, "explicit.stat_4015621042": 60.0})

    repo.upsert_listings("s1", [
        {
            "listing_id": "lid_1", "league": "Conquerors", "item_name": "Threaded Light", "item_group": "unique:threaded light",
            "indexed_at": _iso(now - timedelta(hours=10)), "last_seen_at": _iso(now - timedelta(hours=2)),
            "price_amount": 5.0, "price_currency": "divine", "price_exalt": 600.0, "fx_status": "ok",
            "has_buyout_fee": True, "source": "bootstrap", "features": feats_1, "raw": {"id": "lid_1"},
        },
        {
            "listing_id": "lid_2", "league": "Conquerors", "item_name": "Threaded Light", "item_group": "unique:threaded light",
            "indexed_at": _iso(now - timedelta(hours=4)), "last_seen_at": _iso(now - timedelta(hours=1)),
            "price_amount": 2.0, "price_currency": "exalted", "price_exalt": 2.0, "fx_status": "ok",
            "has_buyout_fee": True, "source": "live", "features": feats_2, "raw": {"id": "lid_2"},
        },
    ])
    # Trigger a price drop on lid_1 and stamp verified/gone timestamps.
    repo.upsert_listings("s1", [
        {
            "listing_id": "lid_1", "league": "Conquerors", "item_name": "Threaded Light", "item_group": "unique:threaded light",
            "indexed_at": _iso(now - timedelta(hours=10)), "last_seen_at": _iso(now - timedelta(hours=1)),
            "price_amount": 4.0, "price_currency": "divine", "price_exalt": 480.0, "fx_status": "ok",
            "has_buyout_fee": True, "source": "live", "features": feats_1, "raw": {"id": "lid_1"},
        },
    ])
    repo.apply_verify_sold_results("s1", [{"listing_id": "lid_1", "status": "present"}], _iso(now - timedelta(hours=4)))
    repo.apply_verify_sold_results("s1", [{"listing_id": "lid_1", "status": "gone"}], _iso(now - timedelta(hours=1)))
    repo.close()

    mtime_before = db_path.stat().st_mtime_ns
    counts = export_lab_snapshot(db_path=db_path, out_dir=out_dir, now=now)
    assert db_path.stat().st_mtime_ns == mtime_before
    assert counts["listings"] == 2
    assert counts["mods_long"] == 4
    assert counts["price_history"] >= 2

    # Zero PII anywhere in any exported CSV.
    for csv_name in ("listings.csv", "mods_long.csv", "live_events.csv", "price_history.csv"):
        text = (out_dir / csv_name).read_text(encoding="utf-8")
        assert secret_handle not in text
        assert "SuperSecretPlayer" not in text

    with (out_dir / "listings.csv").open(encoding="utf-8", newline="") as fh:
        rows = {r["listing_id"]: r for r in csv.DictReader(fh)}
    assert rows["lid_1"]["seller_anon_id"] == rows["lid_2"]["seller_anon_id"] != ""
    assert rows["lid_1"]["vaal_regime"] == "over"
    assert float(rows["lid_1"]["tts_lower_hours"]) == pytest.approx(6.0, abs=0.05)
    assert float(rows["lid_1"]["tts_upper_hours"]) == pytest.approx(9.0, abs=0.05)
    assert int(rows["lid_1"]["event_status"]) == 1

    with (out_dir / "price_history.csv").open(encoding="utf-8", newline="") as fh:
        hist = [r for r in csv.DictReader(fh) if r["listing_id"] == "lid_1"]
    assert len(hist) == 2
    assert float(hist[1]["drop_from_prev_pct"]) == pytest.approx(-0.20, abs=1e-4)
