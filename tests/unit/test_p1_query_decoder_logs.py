"""Unit tests for P1 #8 (PoE2 gzipped search query decoder) and P1 #14 (log search, tracebacks, export)."""

from __future__ import annotations

import base64
import gzip
import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.db.database import init_db
from app.db.maintenance import needs_schema_migration
from app.db.repository import Repository
from app.features.query_decoder import (
    MAX_DECOMPRESSED_BYTES,
    decode_gzip_search_id,
    decode_search_query,
    summarize_decoded_query,
)
from app.logging_bus import LogBus, PythonLogHandler, build_debug_bundle
from app.main import create_app


def _encode_gzip_b64(obj_or_bytes: Any, *, urlsafe: bool = True, strip_pad: bool = True) -> str:
    raw = obj_or_bytes if isinstance(obj_or_bytes, (bytes, bytearray)) else json.dumps(obj_or_bytes).encode("utf-8")
    gz = gzip.compress(bytes(raw), mtime=0)
    enc = base64.urlsafe_b64encode(gz) if urlsafe else base64.b64encode(gz)
    text = enc.decode("ascii")
    return text.rstrip("=") if strip_pad else text


def test_decode_gzip_search_id_raw_and_full_urls() -> None:
    query = {
        "status": {"option": "securable"},
        "name": "Alpha's Howl",
        "type": "Armoured Cap",
        "filters": {
            "trade_filters": {"filters": {"price": {"min": 10, "max": 250, "option": "exalted"}}},
            "misc_filters": {
                "filters": {
                    "corrupted": {"option": "false"},
                    "identified": {"option": "true"},
                    "ilvl": {"min": 78, "max": 84},
                }
            },
            "equipment_filters": {"filters": {"rune_sockets": {"min": 2, "max": 3}}},
        },
        "stats": [
            {
                "type": "and",
                "filters": [
                    {"id": "explicit.stat_1001", "value": {"min": 100}},
                    {"id": "explicit.stat_2002", "value": {"min": 10, "max": 30}},
                    {"id": "explicit.stat_disabled", "disabled": True, "value": {"min": 999}},
                ],
            },
            {"type": "and", "disabled": True, "filters": [{"id": "explicit.stat_skip", "value": {"min": 1}}]},
        ],
    }
    raw_id = _encode_gzip_b64(query)
    assert raw_id.startswith("H4sI")

    decoded_raw = decode_gzip_search_id(raw_id)
    assert decoded_raw == query

    url_poe2 = f"https://www.pathofexile2.com/trade/search/Conquerors%20of%20Wraeclast/{raw_id}"
    assert decode_gzip_search_id(url_poe2) == query

    url_poe1 = f"https://www.pathofexile.com/trade2/search/poe2/Standard/{raw_id}?foo=bar#top"
    assert decode_gzip_search_id(url_poe1) == query

    # Wrapped {"query": {...}} payload unwraps automatically.
    wrapped_id = _encode_gzip_b64({"query": query, "sort": {"price": "asc"}})
    assert decode_gzip_search_id(wrapped_id) == query

    summary = summarize_decoded_query(decoded_raw or {})
    assert summary.item_name == "Alpha's Howl"
    assert summary.base_type == "Armoured Cap"
    assert summary.status_option == "securable"
    assert summary.price_min == 10.0
    assert summary.price_max == 250.0
    assert summary.price_currency == "exalted"
    assert summary.corrupted is False
    assert summary.identified is True
    assert summary.socket_min == 2
    assert summary.socket_max == 3
    assert summary.ilvl_min == 78
    assert summary.ilvl_max == 84
    assert len(summary.stat_filters) == 2
    assert summary.stat_filters[0].stat_id == "explicit.stat_1001"
    assert summary.stat_filters[0].min == 100.0
    assert summary.stat_filters[0].max is None
    assert summary.stat_filters[1].stat_id == "explicit.stat_2002"
    assert summary.stat_filters[1].max == 30.0
    assert summary.is_filtered is True
    assert summary.summary_text.startswith("Filtered: ")
    assert "corrupted=false" in summary.summary_text
    assert "sockets 2-3" in summary.summary_text
    assert "2 stat filters" in summary.summary_text


def test_decode_gzip_search_id_unfiltered_and_invalid_guards() -> None:
    bare = {"status": {"option": "online"}, "name": "Liminal Coil", "stats": [{"type": "and", "filters": []}]}
    raw, summary = decode_search_query(_encode_gzip_b64(bare))
    assert raw == bare
    assert summary is not None
    assert summary.is_filtered is False
    assert summary.summary_text == "Unfiltered item search"
    assert summary.item_name == "Liminal Coil"

    # Short saved IDs, invalid base64, truncated gzip, non-dict JSON all return None.
    assert decode_gzip_search_id(None) is None
    assert decode_gzip_search_id("") is None
    assert decode_gzip_search_id("AbCd1234Ef") is None
    assert decode_gzip_search_id("https://www.pathofexile2.com/trade/search/Standard/AbCd1234") is None
    assert decode_gzip_search_id("H4sI!!!invalid!!!") is None
    assert decode_gzip_search_id(_encode_gzip_b64(b"[1, 2, 3]")) is None
    assert decode_gzip_search_id(_encode_gzip_b64(b"{bad json")) is None

    valid_gz = _encode_gzip_b64(bare)
    assert decode_gzip_search_id(valid_gz[:16]) is None

    # Oversized payload (>128 KB decompressed) is rejected cleanly.
    big_json = json.dumps({"status": {"option": "online"}, "name": "X" * (MAX_DECOMPRESSED_BYTES + 4096)}).encode("utf-8")
    bomb_id = _encode_gzip_b64(big_json)
    assert decode_gzip_search_id(bomb_id) is None

    # Fallback from short search_id to gzipped search_url.
    fallback_url = f"https://www.pathofexile2.com/trade/search/Standard/{valid_gz}"
    fb_raw, fb_sum = decode_search_query("shortID1", fallback_url)
    assert fb_raw == bare
    assert fb_sum is not None and fb_sum.item_name == "Liminal Coil"


def test_watchlist_db_persistence_migration_and_lazy_fallback(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    # Create legacy watchlists table without search_query_json.
    conn = sqlite3.connect(str(db_path))
    conn.execute(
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
            listing_count INTEGER NOT NULL DEFAULT 0,
            item_name TEXT,
            item_group TEXT
        )
        """
    )
    query = {
        "status": {"option": "securable"},
        "name": "Headhunter",
        "filters": {"socket_filters": {"filters": {"sockets": {"min": 1}}}},
        "stats": [{"type": "and", "filters": [{"id": "explicit.stat_99", "value": {"min": 5}}]}],
    }
    encoded_id = _encode_gzip_b64(query)
    conn.execute(
        """
        INSERT INTO watchlists (search_id, label, league, search_url, config_json, created_at)
        VALUES (?, 'HH', 'Standard', ?, '{}', '2026-12-01T00:00:00Z')
        """,
        (encoded_id, f"https://www.pathofexile2.com/trade/search/Standard/{encoded_id}"),
    )
    assert needs_schema_migration(conn) is True
    conn.commit()
    conn.close()

    init_db(db_path)
    repo = Repository(db_path)
    try:
        # Existing NULL search_query_json row decodes lazily on read.
        wl = repo.get_watchlist(encoded_id)
        assert wl is not None
        assert wl.search_query is not None
        assert wl.search_query.item_name == "Headhunter"
        assert wl.search_query.socket_min == 1
        assert wl.search_query.is_filtered is True
        assert "1 stat filter" in wl.search_query.summary_text

        # New upsert persists search_query_json directly into SQLite.
        encoded_id_2 = _encode_gzip_b64({"status": {"option": "online"}, "type": "Heavy Belt"})
        repo.upsert_watchlist(
            encoded_id_2,
            "Belts",
            "Standard",
            f"https://www.pathofexile2.com/trade/search/Standard/{encoded_id_2}",
        )
        with sqlite3.connect(str(db_path)) as check_conn:
            stored = check_conn.execute(
                "SELECT search_query_json FROM watchlists WHERE search_id = ?",
                (encoded_id_2,),
            ).fetchone()
        assert stored is not None and stored[0] is not None
        parsed_stored = json.loads(stored[0])
        assert parsed_stored["base_type"] == "Heavy Belt"
        assert parsed_stored["is_filtered"] is False

        listed = {w.search_id: w for w in repo.list_watchlists()}
        assert listed[encoded_id].search_query is not None
        assert listed[encoded_id_2].search_query is not None
        assert listed[encoded_id_2].search_query.base_type == "Heavy Belt"
    finally:
        repo.close()


def test_logs_q_since_filters_exc_capture_and_export_bundle(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "diag.db", models_dir=tmp_path / "models", enable_startup_fx_refresh=False)
    with TestClient(app) as client:
        # Bootstrap a watchlist with a gzipped query ID to verify API surface too.
        qid = _encode_gzip_b64(
            {
                "status": {"option": "securable"},
                "name": "Astramentis",
                "filters": {"misc_filters": {"filters": {"corrupted": {"option": "false"}}}},
                "stats": [{"type": "and", "filters": [{"id": "explicit.stat_1", "value": {"min": 80}}]}],
            }
        )
        bs = client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": qid,
                "label": "Astra",
                "league": "Standard",
                "search_url": f"https://www.pathofexile2.com/trade/search/Standard/{qid}",
                "items": [],
            },
        )
        assert bs.status_code == 200
        wls = client.get("/api/watchlists").json()
        assert len(wls) == 1
        assert wls[0]["search_query"]["item_name"] == "Astramentis"
        assert wls[0]["search_query"]["corrupted"] is False
        assert wls[0]["search_query"]["is_filtered"] is True

        # Seed logs across timestamps, scopes, search_ids, and meta payloads.
        client.post(
            "/api/logs",
            json={
                "entries": [
                    {
                        "ts": "2026-12-26T01:00:00Z",
                        "level": "info",
                        "scope": "fx",
                        "search_id": "s1",
                        "message": "fx ok POESESSID=secret111",
                        "meta": {"provider": "poe.ninja"},
                    },
                    {
                        "ts": "2026-12-26T02:00:00Z",
                        "level": "warning",
                        "scope": "scorer",
                        "search_id": "needle_sid",
                        "message": "bucket fallback Seller#9999",
                        "meta": {"detail": "low_samples", "hideout_token": "ht_secret"},
                    },
                    {
                        "ts": "2026-12-26T03:00:00Z",
                        "level": "error",
                        "scope": "ml",
                        "search_id": "s2",
                        "message": "training failed Bearer jwt_secret_xyz",
                        "meta": {"nested": {"cookie": "abc"}},
                    },
                ]
            },
        )

        # Query by substring across message, scope, search_id, and JSON meta.
        assert client.get("/api/logs", params={"q": "LOW_SAMPLES"}).json()["total"] == 1
        assert client.get("/api/logs", params={"q": "needle_sid"}).json()["total"] == 1
        assert client.get("/api/logs", params={"q": "scorer"}).json()["total"] == 1
        assert client.get("/api/logs", params={"q": "training"}).json()["total"] == 1

        # Filter by ISO-8601 UTC lower bound.
        since_res = client.get("/api/logs", params={"since": "2026-12-26T02:00:00Z"}).json()
        assert since_res["total"] == 2
        assert {e["scope"] for e in since_res["entries"]} == {"scorer", "ml"}

        # Invalid since timestamp returns empty list cleanly.
        assert client.get("/api/logs", params={"since": "not-a-timestamp"}).json()["total"] == 0

        # Combined q + since.
        combo = client.get("/api/logs", params={"q": "low_samples", "since": "2026-12-26T02:30:00Z"}).json()
        assert combo["total"] == 0

        # Export diagnostic bundle.
        exp = client.get("/api/logs/export")
        assert exp.status_code == 200
        assert 'attachment; filename="floorwatch-diagnostics.json"' in exp.headers.get("content-disposition", "")
        bundle = exp.json()
        assert "generated_at" in bundle
        assert bundle["health"]["status"] == "ok"
        assert bundle["watchlists_count"] == 1
        assert isinstance(bundle["fx_summary"], dict)
        assert len(bundle["logs"]) == 3
        assert bundle["level_counts"] == {"debug": 0, "info": 1, "warn": 1, "error": 1}
        raw_bundle = json.dumps(bundle)
        for leak in ("secret111", "9999", "ht_secret", "jwt_secret_xyz"):
            assert leak not in raw_bundle


def test_python_log_handler_captures_scrubbed_capped_traceback_and_ring_filters() -> None:
    bus = LogBus(repo=None, sse_bus=None)
    handler = PythonLogHandler(bus)
    target = logging.getLogger("floorwatch.test_exc_capture")
    target.addHandler(handler)
    target.setLevel(logging.INFO)
    try:
        try:
            filler = "z" * 2000
            raise ValueError(f"boom POESESSID=tb_secret Player#4321 {filler}")
        except ValueError:
            target.exception("operation crashed")

        entries = bus.list_entries(q="operation crashed", since="2020-01-01T00:00:00Z")
        assert len(entries) == 1
        exc_summary = entries[0].meta.get("exc")
        assert isinstance(exc_summary, str)
        assert len(exc_summary) <= 1200
        assert "ValueError" in exc_summary
        assert "tb_secret" not in exc_summary
        assert "4321" not in exc_summary
        assert "[REDACTED]" in exc_summary

        bundle = build_debug_bundle(repo=None, fx=None, log_bus=bus, limit=10)
        assert bundle["watchlists_count"] == 0
        assert bundle["level_counts"]["error"] == 1
    finally:
        target.removeHandler(handler)
        target.setLevel(logging.NOTSET)
