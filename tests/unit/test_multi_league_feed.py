"""Unit and API tests for multi-league isolation in list_events and GET /api/events."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.alerts.dispatcher import AlertDispatcher
from app.db.repository import Repository
from app.main import create_app
from app.schemas import ScoredHit


def _make_hit(
    *,
    search_id: str,
    listing_id: str,
    item_name: str = "Alpha's Howl",
    listed_exalt: float = 100.0,
    tier: int = 1,
    received_at: str = "2026-12-26T10:00:00+00:00",
) -> ScoredHit:
    return ScoredHit(
        listing_id=listing_id,
        search_id=search_id,
        item_name=item_name,
        base_type="Sinner Tricorne",
        listed_raw="100 exalted",
        listed_exalt=listed_exalt,
        pareto_floor_exalt=150.0,
        effective_floor_exalt=150.0,
        discount_pct=0.33,
        abs_savings_exalt=50.0,
        tier=tier,
        mode="pareto_only",
        bucket_key="sock:2",
        received_at=received_at,
        fx_status="ok",
        source="live",
    )


def _seed_two_leagues(repo: Repository) -> None:
    repo.upsert_watchlist(
        search_id="wl_std",
        label="Standard Alpha",
        league="Standard",
        search_url="https://www.pathofexile.com/trade2/search/poe2/Standard/wl_std",
    )
    repo.upsert_watchlist(
        search_id="wl_cow",
        label="CoW Alpha",
        league="Conquerors of Wraeclast",
        search_url="https://www.pathofexile.com/trade2/search/poe2/Conquerors%20of%20Wraeclast/wl_cow",
    )
    repo.save_live_event(
        _make_hit(search_id="wl_std", listing_id="lst_std_1", item_name="Alpha's Howl", tier=2),
        100.0,
        "exalted",
        False,
    )
    repo.save_live_event(
        _make_hit(search_id="wl_cow", listing_id="lst_cow_1", item_name="Alpha's Howl", tier=1),
        100.0,
        "exalted",
        False,
    )
    repo.save_live_event(
        _make_hit(search_id="wl_cow", listing_id="lst_cow_2", item_name="Ingenuity", tier=3),
        100.0,
        "exalted",
        False,
    )


def test_repo_list_events_isolates_leagues_case_insensitively(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "events.db")
    _seed_two_leagues(repo)

    all_hits = repo.list_events(league=None)
    assert {h.listing_id for h in all_hits} == {"lst_std_1", "lst_cow_1", "lst_cow_2"}

    blank_hits = repo.list_events(league="   ")
    assert {h.listing_id for h in blank_hits} == {"lst_std_1", "lst_cow_1", "lst_cow_2"}

    std_hits = repo.list_events(league="standard")
    assert [h.listing_id for h in std_hits] == ["lst_std_1"]
    assert std_hits[0].search_id == "wl_std"

    cow_hits = repo.list_events(league="  CONQUERORS OF WRAECLAST  ")
    assert {h.listing_id for h in cow_hits} == {"lst_cow_1", "lst_cow_2"}

    cow_t3 = repo.list_events(league="conquerors of wraeclast", min_tier=3)
    assert [h.listing_id for h in cow_t3] == ["lst_cow_2"]

    cow_alpha = repo.list_events(league="conquerors of wraeclast", item_name="alpha's howl")
    assert [h.listing_id for h in cow_alpha] == ["lst_cow_1"]

    unknown_hits = repo.list_events(league="Nonexistent League")
    assert unknown_hits == []


def test_api_events_league_filter(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "api_events.db",
        models_dir=tmp_path / "models",
        alert_dispatcher=AlertDispatcher(
            audio_player=lambda _p, _t: None,
            webhook_url="",
            muted=True,
        ),
        enable_startup_fx_refresh=False,
    )
    with TestClient(app) as client:
        _seed_two_leagues(app.state.repo)

        resp_all = client.get("/api/events")
        assert resp_all.status_code == 200
        assert {h["listing_id"] for h in resp_all.json()} == {"lst_std_1", "lst_cow_1", "lst_cow_2"}

        resp_std = client.get("/api/events", params={"league": "standard"})
        assert resp_std.status_code == 200
        assert [h["listing_id"] for h in resp_std.json()] == ["lst_std_1"]

        resp_cow = client.get("/api/events", params={"league": "Conquerors of Wraeclast"})
        assert resp_cow.status_code == 200
        assert {h["listing_id"] for h in resp_cow.json()} == {"lst_cow_1", "lst_cow_2"}

        resp_cow_t2 = client.get("/api/events", params={"league": "conquerors of wraeclast", "min_tier": 2})
        assert resp_cow_t2.status_code == 200
        assert [h["listing_id"] for h in resp_cow_t2.json()] == ["lst_cow_2"]

        resp_empty = client.get("/api/events", params={"league": "Hardcore"})
        assert resp_empty.status_code == 200
        assert resp_empty.json() == []
