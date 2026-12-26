"""Unit tests for Step 4 suggestions persistence/API, ScoredHit roundtrip, and config patches."""

from __future__ import annotations

import sys
import types
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import SSEEventBus, router as api_router
from app.db.repository import Repository
from app.schemas import (
    AlertTestResponse,
    DesiredPref,
    ExtractedItem,
    ModelDiagnostics,
    ScoredHit,
    TierThresholds,
    WatchlistConfig,
    WatchlistConfigPatch,
    WatchlistSuggestion,
)

LEAGUE = "Conquerors of Wraeclast"


class _FakeFX:
    def is_stale(self, league: str | None = None) -> bool:
        return False

    async def refresh_if_stale(self, league: str | None = None, force: bool = False) -> Any:
        return None

    def normalize(
        self, league: str, amount: float | None, currency: str | None
    ) -> tuple[float | None, str]:
        if amount is None or not currency:
            return None, "missing_price"
        mult = 350.0 if currency == "divine" else 1.0
        return float(amount) * mult, "ok"


class _FakeExtractor:
    def extract(self, entry: dict[str, Any], now: datetime | None = None) -> ExtractedItem:
        price = (entry.get("listing") or {}).get("price") or {}
        item = entry.get("item") or {}
        return ExtractedItem(
            listing_id=entry["id"],
            item_name=item.get("name", "Liminal Coil"),
            base_type=item.get("baseType", "Chain Mail"),
            rarity=item.get("rarity", "unique"),
            indexed_at=(entry.get("listing") or {}).get("indexed", "2026-12-25T12:00:00Z"),
            age_hours=1.0,
            price_amount=price.get("amount"),
            price_currency=price.get("currency"),
            has_buyout_fee=bool((entry.get("listing") or {}).get("fee", 10)),
            ilvl=80,
        )


class _FakeScorer:
    def __init__(self) -> None:
        self.seen_rune_valuers: list[Any] = []

    def train(
        self,
        search_id: str,
        listings: list[dict[str, Any]],
        config: WatchlistConfig,
        instant_buyout_only: bool = True,
        model_key: str | None = None,
    ) -> ModelDiagnostics:
        return ModelDiagnostics(
            sample_count=len(listings),
            mode="dual" if len(listings) >= 2 else "pareto_only",
            cv_mdape=0.1,
            trained_at="2026-12-26T00:00:00+00:00",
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
        model_key: str | None = None,
        rune_valuer: Any = None,
    ) -> ScoredHit:
        self.seen_rune_valuers.append(rune_valuer)
        return ScoredHit(
            listing_id=extracted.listing_id,
            search_id=search_id,
            item_name=extracted.item_name,
            base_type=extracted.base_type,
            listed_raw=listed_raw,
            listed_exalt=listed_exalt,
            tier=0,
            mode="dual",
            bucket_key="unique|clean|s0",
            received_at="2026-12-26T00:01:00+00:00",
            fx_status=fx_status,
        )


class _LegacyScorer:
    def __init__(self) -> None:
        self.calls = 0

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
        self.calls += 1
        return ScoredHit(
            listing_id=extracted.listing_id,
            search_id=search_id,
            item_name=extracted.item_name,
            base_type=extracted.base_type,
            listed_raw=listed_raw,
            listed_exalt=listed_exalt,
            tier=0,
            mode="pareto_only",
            bucket_key="unique|clean|s0",
            received_at="2026-12-26T00:01:00+00:00",
            fx_status=fx_status,
        )


class _FakeAlerts:
    async def dispatch(self, hit: ScoredHit, search_url: str | None = None) -> bool:
        return False

    async def test_alert(self, tier: int) -> AlertTestResponse:
        return AlertTestResponse(dispatched=False, sound=f"tier{tier}.wav")

    def set_muted(self, muted: bool) -> None:
        pass

    def is_muted(self) -> bool:
        return False


def _make_entry(listing_id: str, amount: float = 100.0, name: str = "Liminal Coil") -> dict[str, Any]:
    return {
        "id": listing_id,
        "item": {"name": name, "baseType": "Chain Mail", "rarity": "unique"},
        "listing": {
            "indexed": "2026-12-25T12:00:00Z",
            "price": {"amount": amount, "currency": "exalted"},
            "fee": 100,
        },
    }


def _make_suggestion(
    key: str,
    *,
    league: str = LEAGUE,
    item_group: str = "unique:liminal coil",
    item_name: str = "Liminal Coil",
    source_search_id: str | None = "w1",
    sample_count: int = 200,
    min_savings: float = 18.0,
    tiers: dict[str, float] | None = None,
    updated_at: str | None = None,
) -> WatchlistSuggestion:
    return WatchlistSuggestion(
        suggestion_key=key,
        league=league,
        item_group=item_group,
        item_name=item_name,
        source_search_id=source_search_id,
        sample_count=sample_count,
        suggested_tiers=tiers
        or {"t1_discount_pct": 0.16, "t2_discount_pct": 0.28, "t3_discount_pct": 0.42},
        suggested_min_savings_exalt=min_savings,
        p20_exalt=100.0,
        p50_exalt=140.0,
        oof_sigma=0.22,
        updated_at=updated_at,
    )


def _build_app(tmp_path: Path, scorer: Any = None, rune_valuer: Any = None) -> tuple[FastAPI, Repository, Any]:
    repo = Repository(tmp_path / "suggestions.db")
    sc = scorer if scorer is not None else _FakeScorer()
    app = FastAPI()
    app.state.repo = repo
    app.state.fx = _FakeFX()
    app.state.extractor = _FakeExtractor()
    app.state.scorer = sc
    app.state.alerts = _FakeAlerts()
    app.state.sse_bus = SSEEventBus()
    if rune_valuer is not None:
        app.state.rune_valuer = rune_valuer
    app.include_router(api_router)
    return app, repo, sc


def test_suggestions_repo_upsert_list_status_preservation(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "repo.db")
    s_old = _make_suggestion("k1", sample_count=200, min_savings=15.0, updated_at="2026-12-26T01:00:00+00:00")
    s_new = _make_suggestion(
        "k2",
        item_group="unique:alphas howl",
        item_name="Alpha's Howl",
        sample_count=210,
        updated_at="2026-12-26T02:00:00+00:00",
    )
    assert repo.upsert_watchlist_suggestions([s_old, s_new]) == 2

    all_rows = repo.list_watchlist_suggestions()
    assert [r.suggestion_key for r in all_rows] == ["k2", "k1"]
    assert [r.suggestion_key for r in repo.list_watchlist_suggestions(league=LEAGUE.lower())] == ["k2", "k1"]
    assert [r.suggestion_key for r in repo.list_watchlist_suggestions(item_group="unique:alphas howl")] == ["k2"]
    assert repo.get_watchlist_suggestion("missing") is None

    # Pending rows always accept payload updates even with identical sample_count
    assert repo.upsert_watchlist_suggestions([_make_suggestion("k1", sample_count=200, min_savings=22.0)]) == 1
    assert repo.get_watchlist_suggestion("k1").suggested_min_savings_exalt == pytest.approx(22.0)

    # Dismiss k1; growth < 25% must preserve dismissed status AND baseline sample_count=200
    assert repo.update_suggestion_status("k1", "dismissed") is True
    assert repo.update_suggestion_status("missing", "dismissed") is False
    with pytest.raises(ValueError):
        repo.update_suggestion_status("k1", "bogus")

    assert repo.upsert_watchlist_suggestions([_make_suggestion("k1", sample_count=249, min_savings=99.0)]) == 0
    kept = repo.get_watchlist_suggestion("k1")
    assert kept is not None
    assert kept.status == "dismissed"
    assert kept.sample_count == 200
    assert kept.suggested_min_savings_exalt == pytest.approx(22.0)

    # Exact +25% growth (200 -> 250) re-opens to pending with updated payload
    assert repo.upsert_watchlist_suggestions([_make_suggestion("k1", sample_count=250, min_savings=30.0)]) == 1
    reopened = repo.get_watchlist_suggestion("k1")
    assert reopened is not None
    assert reopened.status == "pending"
    assert reopened.sample_count == 250
    assert reopened.suggested_min_savings_exalt == pytest.approx(30.0)

    # Applied status is likewise preserved until +25% growth
    assert repo.update_suggestion_status("k1", "applied") is True
    assert repo.upsert_watchlist_suggestions([_make_suggestion("k1", sample_count=300, min_savings=35.0)]) == 0
    assert repo.get_watchlist_suggestion("k1").status == "applied"
    assert repo.upsert_watchlist_suggestions([_make_suggestion("k1", sample_count=313, min_savings=40.0)]) == 1
    assert repo.get_watchlist_suggestion("k1").status == "pending"
    assert [r.suggestion_key for r in repo.list_watchlist_suggestions(status="pending")] == ["k1", "k2"]
    repo.close()


def test_events_repo_step4_scored_hit_roundtrip(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "events.db")
    repo.upsert_watchlist("s1", "Liminal Coil", LEAGUE, "https://www.pathofexile.com/trade2/search/poe2/s1")

    for idx, meets_val in enumerate((False, True, None)):
        hit = ScoredHit(
            listing_id=f"l{idx}",
            search_id="s1",
            item_name="Liminal Coil",
            base_type="Chain Mail",
            listed_raw="100 exalted",
            listed_exalt=100.0,
            tier=1,
            mode="dual",
            bucket_key="unique|clean|s2",
            received_at=f"2026-12-26T00:0{idx}:00+00:00",
            fx_status="ok",
            empty_socket_count=2,
            filled_socket_count=1,
            socketed_rune_names=["Iron Rune", "Storm Rune"],
            socketed_gem_details=[{"name": "Iron Rune", "exalt_value": 12.5, "slot": 0}],
            socketed_value_exalt=12.5,
            net_price_exalt=87.5,
            player_fit_score=84.2,
            desired_roll_top_pct=7.5,
            meets_desired_mins=meets_val,
        )
        assert repo.save_live_event(hit, 100.0, "exalted", alert_dispatched=False) is True

    events = repo.list_events(search_id="s1", limit=10)
    assert len(events) == 3
    by_id = {ev.listing_id: ev for ev in events}
    assert by_id["l0"].empty_socket_count == 2
    assert by_id["l0"].filled_socket_count == 1
    assert by_id["l0"].socketed_rune_names == ["Iron Rune", "Storm Rune"]
    assert by_id["l0"].socketed_gem_details == [{"name": "Iron Rune", "exalt_value": 12.5, "slot": 0}]
    assert by_id["l0"].socketed_value_exalt == pytest.approx(12.5)
    assert by_id["l0"].net_price_exalt == pytest.approx(87.5)
    assert by_id["l0"].player_fit_score == pytest.approx(84.2)
    assert by_id["l0"].desired_roll_top_pct == pytest.approx(7.5)
    assert by_id["l0"].meets_desired_mins is False
    assert by_id["l1"].meets_desired_mins is True
    assert by_id["l2"].meets_desired_mins is None
    repo.close()


def test_watchlists_repo_update_config_step4_fields(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "wl.db")
    repo.upsert_watchlist("w1", "Test", LEAGUE, "https://example.com")
    prefs = [
        DesiredPref(
            target="explicit.stat_1", weight=3.5, min_value=70.0, required=True, polarity="higher", label="Life"
        )
    ]
    updated = repo.update_watchlist_config(
        "w1",
        WatchlistConfigPatch(
            desired_prefs=prefs,
            alert_gate_mode="require_desired_mins",
            min_fit_score=65.5,
            focus_training_on_desired=True,
            use_net_rune_price=True,
        ),
    )
    assert updated is not None
    assert updated.config.desired_prefs == prefs
    assert updated.config.alert_gate_mode == "require_desired_mins"
    assert updated.config.min_fit_score == pytest.approx(65.5)
    assert updated.config.focus_training_on_desired is True
    assert updated.config.use_net_rune_price is True

    # Patching unrelated field preserves Step 4 fields
    muted_wl = repo.update_watchlist_config("w1", WatchlistConfigPatch(muted=True))
    assert muted_wl is not None
    assert muted_wl.config.muted is True
    assert muted_wl.config.desired_prefs == prefs
    assert muted_wl.config.alert_gate_mode == "require_desired_mins"
    assert muted_wl.config.min_fit_score == pytest.approx(65.5)
    assert muted_wl.config.focus_training_on_desired is True
    assert muted_wl.config.use_net_rune_price is True

    # Explicit falsy non-None updates apply cleanly
    reset_wl = repo.update_watchlist_config(
        "w1",
        WatchlistConfigPatch(min_fit_score=0.0, focus_training_on_desired=False, use_net_rune_price=False),
    )
    assert reset_wl is not None
    assert reset_wl.config.min_fit_score == pytest.approx(0.0)
    assert reset_wl.config.focus_training_on_desired is False
    assert reset_wl.config.use_net_rune_price is False
    repo.close()


def test_suggestions_api_get_generate_apply_dismiss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, repo, _ = _build_app(tmp_path)
    pref_w1 = [DesiredPref(target="explicit.stat_1", weight=4.0, min_value=50.0, required=True, label="Life")]
    pref_w2 = [DesiredPref(target="explicit.stat_2", weight=2.5)]
    repo.upsert_watchlist(
        "w1", "Coil A", LEAGUE, "https://example.com/w1",
        item_name="Liminal Coil", item_group="unique:liminal coil",
        config=WatchlistConfig(
            tiers=TierThresholds(t3_abs_savings_exalt=99.0),
            muted=True,
            desired_prefs=pref_w1,
            alert_gate_mode="fit_and_deal",
            min_fit_score=72.0,
            focus_training_on_desired=True,
            use_net_rune_price=True,
        ),
    )
    repo.upsert_watchlist(
        "w2", "Coil B", LEAGUE, "https://example.com/w2",
        item_name="Liminal Coil", item_group="unique:liminal coil",
        config=WatchlistConfig(tiers=TierThresholds(t1_abs_savings_exalt=22.0), muted=False, desired_prefs=pref_w2),
    )
    repo.upsert_watchlist(
        "w3", "Howl", LEAGUE, "https://example.com/w3",
        item_name="Alpha's Howl", item_group="unique:alphas howl",
        config=WatchlistConfig(min_savings_exalt=11.0),
    )
    repo.upsert_listings(
        "w1",
        [
            {
                "listing_id": f"l{i}", "league": LEAGUE, "item_name": "Liminal Coil",
                "item_group": "unique:liminal coil", "price_amount": 100.0 + i,
                "price_currency": "exalted", "price_exalt": 100.0 + i,
                "fx_status": "ok", "has_buyout_fee": True, "features": {"item_name": "Liminal Coil"},
            }
            for i in range(3)
        ],
    )

    gen_calls: list[dict[str, Any]] = []
    fake_mod = types.ModuleType("app.ml.auto_watchlist")

    def fake_generate(
        search_id: str, league: str, item_group: str, item_name: str,
        listings: list[dict[str, Any]], config: WatchlistConfig, min_samples: int = 200,
    ) -> list[WatchlistSuggestion]:
        gen_calls.append({"search_id": search_id, "count": len(listings), "min_samples": min_samples})
        return [
            _make_suggestion(
                f"s:{item_group}", league=league, item_group=item_group, item_name=item_name,
                source_search_id=search_id, sample_count=len(listings), min_savings=27.5,
                tiers={"t1_discount_pct": 0.17, "t2_discount_pct": 0.29, "t3_discount_pct": 0.44},
            )
        ]

    fake_mod.generate_suggestions = fake_generate  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "app.ml.auto_watchlist", fake_mod)

    with TestClient(app) as client:
        # Missing search_id -> 404
        assert client.post("/api/suggestions/generate?search_id=missing").status_code == 404

        # Env default high -> no generation
        monkeypatch.setenv("AUTO_WATCHLIST_MIN_SAMPLES", "50")
        assert client.post("/api/suggestions/generate?search_id=w1").json() == []
        assert gen_calls == []

        # Env default lowered -> runs, persists, deduplicates sibling pool when search_id omitted
        monkeypatch.setenv("AUTO_WATCHLIST_MIN_SAMPLES", "2")
        gen_resp = client.post("/api/suggestions/generate")
        assert gen_resp.status_code == 200
        body = gen_resp.json()
        assert len(body) == 1
        assert body[0]["suggestion_key"] == "s:unique:liminal coil"
        assert body[0]["id"] is not None
        assert body[0]["status"] == "pending"
        assert len(gen_calls) == 1 and gen_calls[0]["min_samples"] == 2

        # Explicit query param overrides env var
        assert client.post("/api/suggestions/generate?search_id=w1&min_samples=10").json() == []

        # GET filtering
        listed = client.get(f"/api/suggestions?status=pending&league={LEAGUE}&item_group=unique:liminal coil")
        assert listed.status_code == 200
        assert [x["suggestion_key"] for x in listed.json()] == ["s:unique:liminal coil"]

        # Apply updates both siblings without clobbering unrelated config fields
        apply_resp = client.post("/api/suggestions/s:unique:liminal coil/apply")
        assert apply_resp.status_code == 200
        assert apply_resp.json() == {
            "ok": True,
            "suggestion_key": "s:unique:liminal coil",
            "status": "applied",
            "updated_search_ids": ["w1", "w2"],
        }
        w1 = repo.get_watchlist("w1")
        w2 = repo.get_watchlist("w2")
        w3 = repo.get_watchlist("w3")
        assert w1 is not None and w2 is not None and w3 is not None
        for wl in (w1, w2):
            assert wl.config.tiers.t1_discount_pct == pytest.approx(0.17)
            assert wl.config.tiers.t2_discount_pct == pytest.approx(0.29)
            assert wl.config.tiers.t3_discount_pct == pytest.approx(0.44)
            assert wl.config.min_savings_exalt == pytest.approx(27.5)
        assert w1.config.muted is True
        assert w1.config.desired_prefs == pref_w1
        assert w1.config.tiers.t3_abs_savings_exalt == pytest.approx(99.0)
        assert w1.config.alert_gate_mode == "fit_and_deal"
        assert w1.config.min_fit_score == pytest.approx(72.0)
        assert w1.config.focus_training_on_desired is True
        assert w1.config.use_net_rune_price is True
        assert w2.config.muted is False
        assert w2.config.desired_prefs == pref_w2
        assert w2.config.tiers.t1_abs_savings_exalt == pytest.approx(22.0)
        assert w3.config.min_savings_exalt == pytest.approx(11.0)
        assert repo.get_watchlist_suggestion("s:unique:liminal coil").status == "applied"

        # Dismiss & 404 checks
        dismiss_resp = client.post("/api/suggestions/s:unique:liminal coil/dismiss")
        assert dismiss_resp.status_code == 200
        assert dismiss_resp.json()["status"] == "dismissed"
        assert repo.get_watchlist_suggestion("s:unique:liminal coil").status == "dismissed"
        assert client.post("/api/suggestions/nope/apply").status_code == 404
        assert client.post("/api/suggestions/nope/dismiss").status_code == 404

        # Safe ImportError fallback when module is unavailable
        monkeypatch.setitem(sys.modules, "app.ml.auto_watchlist", None)
        assert client.post("/api/suggestions/generate?search_id=w1&min_samples=1").json() == []
    repo.close()


def test_bootstrap_and_retrain_best_effort_suggestions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, repo, _ = _build_app(tmp_path)
    fake_mod = types.ModuleType("app.ml.auto_watchlist")
    should_fail = {"flag": False}
    calls: list[int] = []

    def fake_generate(
        search_id: str, league: str, item_group: str, item_name: str, listings: list[dict[str, Any]]
    ) -> list[WatchlistSuggestion]:
        calls.append(len(listings))
        if should_fail["flag"]:
            raise RuntimeError("suggestion engine boom")
        return [_make_suggestion(f"boot:{item_group}", league=league, item_group=item_group, item_name=item_name, source_search_id=search_id, sample_count=len(listings))]

    fake_mod.generate_suggestions = fake_generate  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "app.ml.auto_watchlist", fake_mod)
    monkeypatch.setenv("AUTO_WATCHLIST_MIN_SAMPLES", "2")

    with TestClient(app) as client:
        r_boot = client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": "b1", "label": "Liminal Coil", "league": LEAGUE,
                "search_url": "https://example.com/b1",
                "items": [_make_entry("i1", 100.0), _make_entry("i2", 120.0)],
            },
        )
        assert r_boot.status_code == 200
        assert calls == [2]
        assert repo.get_watchlist_suggestion("boot:unique:liminal coil") is not None

        # Best-effort guard: raising in generate_suggestions must never fail /retrain or /bootstrap
        should_fail["flag"] = True
        assert client.post("/api/watchlists/b1/retrain").status_code == 200
        assert client.post(
            "/api/watchlists/bootstrap",
            json={
                "search_id": "b1", "label": "Liminal Coil", "league": LEAGUE,
                "search_url": "https://example.com/b1",
                "items": [_make_entry("i1", 100.0), _make_entry("i2", 120.0)],
            },
        ).status_code == 200
        assert len(calls) == 3

        # Below threshold: does not invoke generate_suggestions
        monkeypatch.setenv("AUTO_WATCHLIST_MIN_SAMPLES", "200")
        assert client.post("/api/watchlists/b1/retrain").status_code == 200
        assert len(calls) == 3
    repo.close()


def test_live_hit_passes_optional_rune_valuer(tmp_path: Path) -> None:
    sentinel = object()
    app, repo, scorer = _build_app(tmp_path, scorer=_FakeScorer(), rune_valuer=sentinel)
    repo.upsert_watchlist("s1", "Coil", LEAGUE, "https://example.com/s1")
    with TestClient(app) as client:
        r = client.post(
            "/api/watchlists/s1/live-hit",
            json={"league": LEAGUE, "search_url": "https://example.com/s1", "items": [_make_entry("h1", 100.0)]},
        )
        assert r.status_code == 200
    assert scorer.seen_rune_valuers == [sentinel]
    repo.close()

    # Legacy scorer without rune_valuer param continues working cleanly
    app2, repo2, legacy = _build_app(tmp_path / "legacy", scorer=_LegacyScorer(), rune_valuer=sentinel)
    repo2.upsert_watchlist("s1", "Coil", LEAGUE, "https://example.com/s1")
    with TestClient(app2) as client2:
        r2 = client2.post(
            "/api/watchlists/s1/live-hit",
            json={"league": LEAGUE, "search_url": "https://example.com/s1", "items": [_make_entry("h1", 100.0)]},
        )
        assert r2.status_code == 200
    assert legacy.calls == 1
    repo2.close()
