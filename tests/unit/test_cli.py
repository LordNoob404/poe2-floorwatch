"""Unit tests for the read-only PoE2 FloorWatch debug & agentic CLI."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.cli.main import main as cli_main  # noqa: E402
from app.db.database import get_connection, init_db  # noqa: E402
from app.db.repository import Repository  # noqa: E402
from app.features.corruption import pool_model_key  # noqa: E402
from app.features.extractor import PoE2FeatureExtractor  # noqa: E402
from app.market.ggg_static import STATS_CACHE_KEY  # noqa: E402
from app.ml.scorer import FloorScorer  # noqa: E402
from app.schemas import WatchlistConfig  # noqa: E402


def _now_iso(hours_ago: float = 0.0) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z")


def _make_raw_item(listing_id: str, exalt_price: float, spell_val: int, *, corrupted: bool = False, hours_ago: float = 2.0) -> dict:
    return {
        "id": listing_id,
        "listing": {
            "indexed": _now_iso(hours_ago),
            "price": {"amount": exalt_price, "currency": "exalted"},
            "fee": {"amount": 1000},
            "whisper": "secret whisper text",
            "whisper_token": "WHISPER_SECRET_TOKEN_123",
            "hideout_token": "HIDEOUT_SECRET_TOKEN_456",
            "account": {"name": "SellerName#1234"},
        },
        "item": {
            "name": "Threaded Light",
            "typeLine": "Woven Focus",
            "baseType": "Woven Focus",
            "rarity": "Unique",
            "frameType": 3,
            "identified": True,
            "corrupted": corrupted,
            "ilvl": 80,
            "properties": [{"name": "Quality", "values": [["+20%", 1]]}],
            "explicitMods": [f"{spell_val}% increased Spell Damage per 10 Spirit"],
            "extended": {
                "hashes": {"explicit": [["explicit.stat_999", [0]]]},
                "mods": {
                    "explicit": [
                        {
                            "name": "",
                            "tier": "",
                            "magnitudes": [{"hash": "explicit.stat_999", "min": "8", "max": "12"}],
                        }
                    ]
                },
            },
        },
    }


@pytest.fixture()
def seeded_env(tmp_path: Path) -> tuple[Path, Path, str]:
    db_path = tmp_path / "floorwatch.db"
    models_dir = tmp_path / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    init_db(db_path)
    repo = Repository(db_path)

    # Cache GGG stat template for exact parser verification.
    stats_payload = {
        "result": [
            {
                "id": "explicit",
                "entries": [{"id": "explicit.stat_999", "text": "#% increased Spell Damage per 10 Spirit"}],
            }
        ]
    }
    repo.save_static_cache(STATS_CACHE_KEY, "etag-1", json.dumps(stats_payload), _now_iso(0.1))

    # FX rates with core slugs.
    now = _now_iso(0.2)
    with get_connection(db_path) as conn:
        for slug, val in (("exalted", 1.0), ("divine", 120.0), ("chaos", 14.0), ("regal", 0.5), ("alch", 0.3)):
            conn.execute(
                "INSERT INTO fx_rates (league, currency_slug, exalt_value, volume_exalt, provider, fetched_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("Standard", slug, val, 1000.0, "poe.ninja", now),
            )

    sid_ok = "search_tl_ok"
    sid_miss = "search_missing_pkl"
    repo.upsert_watchlist(
        sid_ok,
        "Threaded Light",
        "Standard",
        "https://www.pathofexile.com/trade2/search/poe2/Standard/search_tl_ok",
        item_name="Threaded Light",
        item_group="unique:threaded light",
    )
    repo.upsert_watchlist(
        sid_miss,
        "Missing Model Item",
        "Standard",
        "https://www.pathofexile.com/trade2/search/poe2/Standard/search_missing_pkl",
        item_name="Missing Model Item",
        item_group="unique:missing model item",
    )

    extractor = PoE2FeatureExtractor(stat_label_lookup=lambda h: "#% increased Spell Damage per 10 Spirit" if "999" in h else None)
    pool_rows: list[dict] = []
    for i in range(28):
        lid = f"tl_listing_{i:02d}_abcdef"
        px = 100.0 + i * 10.0 + (200.0 if i >= 22 else 0.0)
        val = 8 + (i % 5)
        raw = _make_raw_item(lid, px, val, corrupted=(i >= 24), hours_ago=1.0 + i * 0.5)
        ext = extractor.extract(raw)
        # Deliberately corrupt stored mod value on one listing to trigger parser_drift.
        if i == 0:
            ext = ext.model_copy(update={"mod_values": {"explicit.stat_999": 10.0}})
        pool_rows.append(
            {
                "listing_id": lid,
                "search_id": sid_ok,
                "league": "Standard",
                "item_name": "Threaded Light",
                "item_group": "unique:threaded light",
                "price_amount": px,
                "price_currency": "exalted",
                "price_exalt": px,
                "fx_status": "ok",
                "has_buyout_fee": 1,
                "source": "bootstrap",
                "indexed_at": ext.indexed_at,
                "features": ext.model_dump(),
                "raw": raw,
            }
        )
    repo.upsert_listings(sid_ok, pool_rows)

    scorer = FloorScorer(models_dir=models_dir)
    cfg = WatchlistConfig()
    mkey = pool_model_key("Standard", "unique:threaded light", sid_ok)
    diag = scorer.train(sid_ok, pool_rows, cfg, instant_buyout_only=True, model_key=mkey)
    repo.save_model_snapshot(sid_ok, diag)

    # Save a fake 'dual' snapshot for sid_miss without any .pkl artifact.
    repo.save_model_snapshot(
        sid_miss,
        diag.model_copy(update={"artifact_path": str(models_dir / "nonexistent.pkl")}),
    )

    # Seed anomalous live_events (pareto_only on dual + extreme floor divergence).
    with get_connection(db_path) as conn:
        exp_bad = {
            "mode": "pareto_only",
            "listed_raw": "10 exalted",
            "bucket_key": "skill0|sock0|corr0|enc:none",
            "deal_score": 88.0,
            "comparable_ids": ["tl_listing_01_abcdef"],
            "pareto_soft": True,
            "model_median_exalt": 100.0,
            "account_name": "Buyer#1234",
        }
        conn.execute(
            """
            INSERT INTO live_events (
                search_id, listing_id, item_name, received_at,
                price_amount, price_currency, listed_exalt,
                pareto_floor_exalt, model_floor_exalt, effective_floor_exalt,
                discount_pct, abs_savings_exalt, roll_top_pct,
                tier, alert_dispatched, explanation_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sid_ok, "tl_listing_00_abcdef", "Threaded Light", _now_iso(0.1),
                10.0, "exalted", 10.0, 900.0, 120.0, 120.0, 0.92, 110.0, 12.0, 3, 1, json.dumps(exp_bad),
            ),
        )
        conn.execute(
            "INSERT INTO app_logs (ts, level, scope, search_id, message, meta_json) VALUES (?, ?, ?, ?, ?, ?)",
            (
                _now_iso(0.1), "error", "fx", sid_ok,
                "FX error with hideout_token=SUPER_SECRET_XYZ for SellerName#1234",
                json.dumps({"whisper_token": "W_TOK_999", "code": 502}),
            ),
        )
    repo.close()
    return db_path, models_dir, "tl_listing_00_abcdef"


def _assert_no_secrets(text: str) -> None:
    for secret in ("HIDEOUT_SECRET_TOKEN_456", "WHISPER_SECRET_TOKEN_123", "SUPER_SECRET_XYZ", "W_TOK_999", "#1234"):
        assert secret not in text, f"Secret leaked in CLI output: {secret}"


def test_cli_all_commands_json_and_text_and_readonly(seeded_env: tuple[Path, Path, str], capsys: pytest.CaptureFixture[str]) -> None:
    db_path, models_dir, target_lid = seeded_env
    before_bytes = db_path.read_bytes()
    base = ["--db", str(db_path), "--models", str(models_dir), "--api-url", "http://127.0.0.1:1"]

    # status (JSON + text)
    assert cli_main(["status", *base, "--json"]) == 0
    out = capsys.readouterr().out
    _assert_no_secrets(out)
    status_data = json.loads(out)
    assert status_data["api"]["reachable"] is False
    assert status_data["db"]["counts"]["watchlists"] == 2
    assert status_data["fx"]["league"] == "Standard"

    assert cli_main([*base, "status"]) == 0
    assert "Watchlists:" in capsys.readouterr().out

    # feed
    assert cli_main(["feed", *base, "--limit", "5", "--json"]) == 0
    feed_data = json.loads(capsys.readouterr().out)
    assert len(feed_data) == 1
    assert feed_data[0]["mode"] == "pareto_only"
    assert cli_main(["feed", *base, "--limit", "5"]) == 0
    assert "Threaded Light" in capsys.readouterr().out

    # listings
    assert cli_main(["listings", *base, "--item", "Threaded", "--limit", "5", "--json"]) == 0
    lst_data = json.loads(capsys.readouterr().out)
    assert len(lst_data) == 5
    assert cli_main(["listings", *base, "--item", "Threaded", "--limit", "5"]) == 0
    assert "tl_listing_" in capsys.readouterr().out

    # inspect (prefix + --rescore + --raw)
    assert cli_main(["inspect", "tl_listing_00", "--rescore", "--raw", *base, "--json"]) == 0
    out = capsys.readouterr().out
    _assert_no_secrets(out)
    insp = json.loads(out)
    assert insp["meta"]["listing_id"] == target_lid
    assert insp["mod_mismatches"] == 1
    assert insp["rescore"]["mode"] == "dual"
    assert insp["raw_scrubbed"]["listing"]["hideout_token"] == "[REDACTED]"

    assert cli_main(["inspect", "tl_listing_00", "--rescore", *base]) == 0
    txt = capsys.readouterr().out
    _assert_no_secrets(txt)
    assert "DIFF" in txt and "Dry-Run Rescore" in txt

    # model (--probe)
    assert cli_main(["model", "Threaded Light", "--probe", *base, "--json"]) == 0
    mdl = json.loads(capsys.readouterr().out)
    assert mdl["diagnostics"]["sample_count"] == 28
    assert len(mdl["probes"]) >= 1
    assert cli_main(["model", "Threaded Light", "--probe", *base]) == 0
    assert "Model Probes:" in capsys.readouterr().out

    # anomalies (--fail-on-high)
    assert cli_main(["anomalies", *base, "--fail-on-high", "--json"]) == 2
    out = capsys.readouterr().out
    _assert_no_secrets(out)
    anom = json.loads(out)
    cats = {f["category"] for f in anom["findings"]}
    assert "model_artifact" in cats
    assert "feed_mode_mismatch" in cats
    assert "floor_divergence" in cats
    assert "parser_drift" in cats
    assert "app_log_error" in cats

    assert cli_main(["anomalies", *base]) == 0
    assert "MODEL_ARTIFACT" in capsys.readouterr().out.upper()

    # diff (--json --compact & --only-changed)
    assert cli_main(["diff", "Threaded Light", *base, "--json", "--compact"]) == 0
    raw_compact = capsys.readouterr().out.strip()
    assert "\n" not in raw_compact
    diff_data = json.loads(raw_compact)
    assert diff_data["summary"]["total_events"] == 1
    assert diff_data["summary"]["compared"] == 1
    assert diff_data["summary"]["changed"] == 1
    assert diff_data["summary"]["mode_fixed"] == 1
    assert cli_main(["diff", "Threaded Light", "--only-changed", *base]) == 0
    assert "mode_fixed=1" in capsys.readouterr().out

    # doctor (--json + text)
    assert cli_main(["doctor", *base, "--json"]) == 2
    out = capsys.readouterr().out
    _assert_no_secrets(out)
    doc = json.loads(out)
    assert doc["verdict"] == "critical"
    assert doc["api_reachable"] is False
    assert doc["counts_by_severity"]["high"] >= 1
    assert len(doc["next_steps"]) >= 1
    assert cli_main(["doctor", *base]) == 2
    assert "Doctor Verdict: CRITICAL" in capsys.readouterr().out

    # logs
    assert cli_main(["logs", *base, "--level", "error", "--json"]) == 0
    out = capsys.readouterr().out
    _assert_no_secrets(out)
    logs_data = json.loads(out)
    assert len(logs_data) == 1
    assert logs_data[0]["meta"]["whisper_token"] == "[REDACTED]"

    # Strictly read-only guarantee: DB file bytes unchanged.
    assert db_path.read_bytes() == before_bytes
