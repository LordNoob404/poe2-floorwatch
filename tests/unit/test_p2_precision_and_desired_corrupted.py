"""Unit tests for P2 #15 (Closed-Loop Alert Precision) and P2 #19 (Desired Corrupted over-rolls)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.alerts.dispatcher import AlertDispatcher
from app.db.precision_queries import query_alert_precision_scorecard
from app.db.repository import Repository
from app.features.preferences import compute_player_fit
from app.main import create_app
from app.schemas import ExtractedItem
from app.schemas_v2 import DesiredPref


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _seed_watchlist(repo: Repository, search_id: str, league: str) -> None:
    repo.upsert_watchlist(
        search_id=search_id,
        label=search_id,
        league=league,
        search_url=f"https://www.pathofexile.com/trade2/search/poe2/{league}/{search_id}",
        instant_buyout_only=True,
    )


def _seed_listing(
    repo: Repository,
    search_id: str,
    listing_id: str,
    *,
    indexed_at: datetime,
    first_seen_at: datetime,
    gone_at: datetime | None = None,
    gone_verified_at: datetime | None = None,
    estimated_sold: int = 0,
) -> None:
    with repo._lock, repo._tx() as conn:
        conn.execute(
            """
            INSERT INTO listings (
                listing_id, search_id, indexed_at, first_seen_at, last_seen_at,
                gone_at, gone_verified_at, estimated_sold, price_amount, price_currency,
                price_exalt, fx_status, has_buyout_fee, source, features_json, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                listing_id,
                search_id,
                _iso(indexed_at),
                _iso(first_seen_at),
                _iso(first_seen_at),
                _iso(gone_at) if gone_at else None,
                _iso(gone_verified_at) if gone_verified_at else None,
                int(estimated_sold),
                100.0,
                "exalted",
                100.0,
                "ok",
                1,
                "live",
                "{}",
                "{}",
            ),
        )


def _seed_event(
    repo: Repository,
    search_id: str,
    listing_id: str,
    *,
    tier: int,
    received_at: datetime,
    price_amount: float = 100.0,
    alert_dispatched: int = 0,
) -> None:
    with repo._lock, repo._tx() as conn:
        conn.execute(
            """
            INSERT INTO live_events (
                search_id, listing_id, item_name, received_at,
                price_amount, price_currency, listed_exalt,
                tier, alert_dispatched, explanation_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                search_id,
                listing_id,
                "Alpha's Howl",
                _iso(received_at),
                price_amount,
                "exalted",
                price_amount,
                tier,
                alert_dispatched,
                json.dumps({"fx_status": "ok"}),
            ),
        )


def _make_item(
    listing_id: str,
    *,
    corrupted: bool,
    val: float,
    bounds: tuple[float, float] = (8.0, 12.0),
    stat_hash: str = "explicit.stat_1",
) -> ExtractedItem:
    return ExtractedItem(
        listing_id=listing_id,
        item_name="Test Ring",
        base_type="Ruby Ring",
        rarity="unique",
        indexed_at="2026-01-01T00:00:00+00:00",
        age_hours=1.0,
        price_amount=50.0,
        price_currency="exalted",
        corrupted=corrupted,
        mod_values={stat_hash: val},
        mod_bounds={stat_hash: bounds},
        explicit_stat_hashes=[stat_hash],
    )


def test_precision_scorecard_metrics_dedup_and_league_filter(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "prec.db")
    try:
        now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
        _seed_watchlist(repo, "s_main", "Dawn of the Hunt")
        _seed_watchlist(repo, "s_other", "Standard")

        # L1 (T3): duplicate events (older T1, latest T3) -> should count only as T3.
        # Gone fast (2h after received), verified gone, estimated_sold=1, TTS=3h.
        _seed_listing(
            repo, "s_main", "l1",
            indexed_at=now - timedelta(hours=10),
            first_seen_at=now - timedelta(hours=9),
            gone_at=now - timedelta(hours=7),
            gone_verified_at=now - timedelta(hours=6),
            estimated_sold=1,
        )
        _seed_event(repo, "s_main", "l1", tier=1, received_at=now - timedelta(hours=9, minutes=30), price_amount=120.0)
        _seed_event(repo, "s_main", "l1", tier=3, received_at=now - timedelta(hours=9), price_amount=90.0, alert_dispatched=1)

        # L2 (T2): gone slow (10h after received), NOT verified, estimated_sold=0, TTS=12h.
        _seed_listing(
            repo, "s_main", "l2",
            indexed_at=now - timedelta(hours=30),
            first_seen_at=now - timedelta(hours=28),
            gone_at=now - timedelta(hours=18),
            estimated_sold=0,
        )
        _seed_event(repo, "s_main", "l2", tier=2, received_at=now - timedelta(hours=28), alert_dispatched=1)

        # L3 (T1): unsold > 24h (received 30h ago, gone_at NULL).
        _seed_listing(
            repo, "s_main", "l3",
            indexed_at=now - timedelta(hours=31),
            first_seen_at=now - timedelta(hours=30),
        )
        _seed_event(repo, "s_main", "l3", tier=1, received_at=now - timedelta(hours=30), alert_dispatched=1)

        # L4 (T0): active & fresh (received 4h ago -> NOT unsold >24h).
        _seed_listing(
            repo, "s_main", "l4",
            indexed_at=now - timedelta(hours=5),
            first_seen_at=now - timedelta(hours=4),
        )
        _seed_event(repo, "s_main", "l4", tier=0, received_at=now - timedelta(hours=4))

        # L5 (old, 10d ago) -> excluded from 7d window.
        _seed_listing(
            repo, "s_main", "l5_old",
            indexed_at=now - timedelta(days=10, hours=1),
            first_seen_at=now - timedelta(days=10),
        )
        _seed_event(repo, "s_main", "l5_old", tier=3, received_at=now - timedelta(days=10), alert_dispatched=1)

        # L6 (Standard league) -> excluded when filtering Dawn of the Hunt.
        _seed_listing(
            repo, "s_other", "l6_std",
            indexed_at=now - timedelta(hours=8),
            first_seen_at=now - timedelta(hours=7),
            gone_at=now - timedelta(hours=6),
            gone_verified_at=now - timedelta(hours=5),
            estimated_sold=1,
        )
        _seed_event(repo, "s_other", "l6_std", tier=3, received_at=now - timedelta(hours=7), alert_dispatched=1)

        with repo._lock, repo._tx() as conn:
            sc = query_alert_precision_scorecard(conn, window_days=7, league="dawn of the hunt", now=now)

        assert sc["window_days"] == 7
        assert sc["league"] == "dawn of the hunt"
        assert sc["total_evaluated"] == 4
        assert [t["tier"] for t in sc["tiers"]] == [3, 2, 1, 0]

        by_t = {t["tier"]: t for t in sc["tiers"]}
        assert by_t[3]["total"] == 1
        assert by_t[3]["gone_count"] == 1
        assert by_t[3]["verified_gone_count"] == 1
        assert by_t[3]["estimated_sold_count"] == 1
        assert by_t[3]["fast_clear_6h_count"] == 1
        assert by_t[3]["median_tts_hours"] == 3.0

        assert by_t[2]["total"] == 1
        assert by_t[2]["gone_count"] == 1
        assert by_t[2]["fast_clear_6h_count"] == 0
        assert by_t[2]["median_tts_hours"] == 12.0

        assert by_t[1]["total"] == 1
        assert by_t[1]["gone_count"] == 0
        assert by_t[1]["unsold_24h_count"] == 1
        assert by_t[1]["unsold_24h_pct"] == 100.0

        assert by_t[0]["total"] == 1
        assert by_t[0]["unsold_24h_count"] == 0

        alerted = sc["alerted_summary"]
        assert alerted["total"] == 3
        assert alerted["gone_count"] == 2
        assert alerted["gone_pct"] == 66.7
        assert alerted["verified_gone_count"] == 1
        assert alerted["estimated_sold_count"] == 1
        assert alerted["estimated_sold_pct"] == 33.3
        assert alerted["fast_clear_6h_count"] == 1
        assert alerted["fast_clear_6h_pct"] == 33.3
        assert alerted["unsold_24h_count"] == 1
        assert alerted["unsold_24h_pct"] == 33.3
        assert alerted["median_tts_hours"] == 7.5
        assert "Small sample" in sc["note"]

        with repo._lock, repo._tx() as conn:
            sc_all = query_alert_precision_scorecard(conn, window_days=7, league=None, now=now)
        assert sc_all["total_evaluated"] == 5
        assert sc_all["alerted_summary"]["total"] == 4
    finally:
        repo.close()


def test_precision_scorecard_api_endpoint(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "api_prec.db",
        models_dir=tmp_path / "models",
        alert_dispatcher=AlertDispatcher(audio_player=lambda _p, _t: None, webhook_url="", muted=True),
        enable_startup_fx_refresh=False,
    )
    with TestClient(app) as client:
        empty_resp = client.get("/api/diagnostics/precision?days=7")
        assert empty_resp.status_code == 200
        empty = empty_resp.json()
        assert empty["total_evaluated"] == 0
        assert [t["tier"] for t in empty["tiers"]] == [3, 2, 1, 0]
        assert empty["alerted_summary"]["total"] == 0
        assert "No Tier 1-3 alerted" in empty["note"]

        bad_resp = client.get("/api/diagnostics/precision?days=0")
        assert bad_resp.status_code == 422

        now = datetime.now(timezone.utc)
        repo: Repository = app.state.repo
        _seed_watchlist(repo, "s1", "Alpha")
        _seed_listing(
            repo, "s1", "x1",
            indexed_at=now - timedelta(hours=3),
            first_seen_at=now - timedelta(hours=2),
            gone_at=now - timedelta(hours=1),
            gone_verified_at=now - timedelta(minutes=30),
            estimated_sold=1,
        )
        _seed_event(repo, "s1", "x1", tier=2, received_at=now - timedelta(hours=2), alert_dispatched=1)

        resp = client.get("/api/diagnostics/precision?days=7&league=Alpha")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_evaluated"] == 1
        assert data["alerted_summary"]["gone_count"] == 1
        assert data["alerted_summary"]["fast_clear_6h_count"] == 1
        assert data["alerted_summary"]["verified_gone_count"] == 1

        other_resp = client.get("/api/diagnostics/precision?days=7&league=Beta")
        assert other_resp.status_code == 200
        assert other_resp.json()["total_evaluated"] == 0


def test_desired_corrupted_prefer_and_require_over_roll() -> None:
    pref_default = DesiredPref(target="explicit.stat_1")
    assert pref_default.prefer_over_roll is False
    assert pref_default.require_over_roll is False

    clean_mid = _make_item("c_mid", corrupted=False, val=10.0, bounds=(8.0, 12.0))
    clean_max = _make_item("c_max", corrupted=False, val=12.0, bounds=(8.0, 12.0))
    corr_max = _make_item("v_max", corrupted=True, val=12.0, bounds=(8.0, 12.0))
    corr_over_14 = _make_item("v_14", corrupted=True, val=14.0, bounds=(8.0, 12.0))
    corr_over_15 = _make_item("v_15", corrupted=True, val=15.0, bounds=(8.0, 12.0))

    pref_prefer = [DesiredPref(target="explicit.stat_1", weight=3.0, prefer_over_roll=True)]
    s_mid, _, m_mid = compute_player_fit(clean_mid, pref_prefer, [])
    s_clean_max, _, m_clean_max = compute_player_fit(clean_max, pref_prefer, [])
    s_corr_max, _, _ = compute_player_fit(corr_max, pref_prefer, [])
    s_over_14, _, _ = compute_player_fit(corr_over_14, pref_prefer, [])
    s_over_15, _, _ = compute_player_fit(corr_over_15, pref_prefer, [])

    assert m_mid is None and m_clean_max is None
    assert s_mid == 37.5
    assert s_clean_max == 75.0
    assert s_corr_max == 75.0
    assert s_over_14 is not None and s_over_15 is not None
    assert s_clean_max < s_over_14 < s_over_15 == 100.0

    # require_over_roll=True sets meets_desired_mins=False for clean/in-range and True for corrupted over-roll
    pref_req = [DesiredPref(target="explicit.stat_1", weight=3.0, require_over_roll=True)]
    r_clean_score, _, r_clean_ok = compute_player_fit(clean_max, pref_req, [])
    r_corr_max_score, _, r_corr_max_ok = compute_player_fit(corr_max, pref_req, [])
    r_over_14_score, _, r_over_14_ok = compute_player_fit(corr_over_14, pref_req, [])

    assert r_clean_ok is False
    assert r_corr_max_ok is False
    assert r_over_14_ok is True
    assert r_clean_score == 75.0
    assert r_corr_max_score == 75.0
    assert r_over_14_score is not None and r_over_14_score > r_clean_score

    # Lower polarity: value below lo when corrupted is an over-roll
    low_clean_best = _make_item("lc_best", corrupted=False, val=8.0, bounds=(8.0, 12.0))
    low_corr_over = _make_item("lv_over", corrupted=True, val=6.0, bounds=(8.0, 12.0))
    pref_low = [DesiredPref(target="explicit.stat_1", weight=2.0, polarity="lower", require_over_roll=True)]
    ls_clean, _, lm_clean = compute_player_fit(low_clean_best, pref_low, [])
    ls_over, _, lm_over = compute_player_fit(low_corr_over, pref_low, [])
    assert lm_clean is False
    assert lm_over is True
    assert ls_clean == 75.0
    assert ls_over is not None and ls_over > 75.0
