"""Unit tests for P2 #18 Champion-vs-Challenger model promotion and rollback."""

from __future__ import annotations

import pickle
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.model_lifecycle_api import router as lifecycle_router
from app.features.corruption import pool_model_key
from app.ml.champion import (
    MAX_HISTORY_EVENTS,
    challenger_path,
    champion_path,
    commit_training_candidate,
    evaluate_challenger,
    force_promote_challenger,
    get_lifecycle_status,
    lifecycle_meta_path,
    previous_champion_path,
    rollback_model,
)


def _now_iso(days_ago: float = 0.0) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")


def _make_bundle(tag: str, pinball: float, sample_count: int = 100, coverage: float = 0.20, days_ago: float = 0.0) -> tuple[dict[str, Any], dict[str, Any]]:
    trained_at = _now_iso(days_ago=days_ago)
    diag = {
        "sample_count": sample_count,
        "mode": "dual",
        "cv_pinball_loss": pinball,
        "cv_mdape": 0.15,
        "cv_coverage": coverage,
        "cv_skill_score": 0.22,
        "oof_sigma": 0.25,
        "trained_at": trained_at,
    }
    bundle = {"tag": tag, "model": None, **diag}
    return bundle, diag


def _load_tag(path: Path) -> str:
    with path.open("rb") as fh:
        return str(pickle.load(fh)["tag"])


def test_path_helpers_share_stem(tmp_path: Path) -> None:
    key = "Standard|unique:liminal_coil"
    champ = champion_path(tmp_path, key)
    prev = previous_champion_path(tmp_path, key)
    chall = challenger_path(tmp_path, key)
    meta = lifecycle_meta_path(tmp_path, key)
    assert prev == champ.with_name(f"{champ.stem}.prev.pkl")
    assert chall == champ.with_name(f"{champ.stem}.challenger.pkl")
    assert meta == champ.with_name(f"{champ.stem}.lifecycle.json")


def test_first_time_promotion_sets_champion_only(tmp_path: Path) -> None:
    b1, d1 = _make_bundle("v1", pinball=0.140, sample_count=80)
    decision = commit_training_candidate(tmp_path, "wl_abc", b1, d1)
    assert decision.promoted is True
    assert decision.trigger == "initial"
    assert _load_tag(champion_path(tmp_path, "wl_abc")) == "v1"
    assert not previous_champion_path(tmp_path, "wl_abc").exists()
    assert not challenger_path(tmp_path, "wl_abc").exists()

    status = get_lifecycle_status(tmp_path, "wl_abc")
    assert status["has_champion"] is True
    assert status["has_previous"] is False
    assert status["has_challenger"] is False
    assert status["champion"]["cv_pinball_loss"] == pytest.approx(0.140)
    assert len(status["history"]) == 1
    assert status["history"][0]["action"] == "promoted"


def test_improved_challenger_promotes_and_rotates_prev(tmp_path: Path) -> None:
    b1, d1 = _make_bundle("v1", pinball=0.150, sample_count=100)
    b2, d2 = _make_bundle("v2", pinball=0.130, sample_count=105)
    commit_training_candidate(tmp_path, "wl_rot", b1, d1)
    decision = commit_training_candidate(tmp_path, "wl_rot", b2, d2)

    assert decision.promoted is True
    assert _load_tag(champion_path(tmp_path, "wl_rot")) == "v2"
    assert _load_tag(previous_champion_path(tmp_path, "wl_rot")) == "v1"
    assert not challenger_path(tmp_path, "wl_rot").exists()

    status = get_lifecycle_status(tmp_path, "wl_rot")
    assert status["has_previous"] is True
    assert status["previous"]["cv_pinball_loss"] == pytest.approx(0.150)
    assert status["champion"]["cv_pinball_loss"] == pytest.approx(0.130)


def test_regressed_challenger_rejected_and_staged(tmp_path: Path) -> None:
    b1, d1 = _make_bundle("v1", pinball=0.142, sample_count=100, coverage=0.20)
    b2, d2 = _make_bundle("v2_bad", pinball=0.168, sample_count=105, coverage=0.20)
    commit_training_candidate(tmp_path, "wl_rej", b1, d1)
    decision = commit_training_candidate(tmp_path, "wl_rej", b2, d2)

    assert decision.promoted is False
    assert "regressed" in decision.reason.lower()
    assert "+18.3%" in decision.reason
    assert _load_tag(champion_path(tmp_path, "wl_rej")) == "v1"
    assert _load_tag(challenger_path(tmp_path, "wl_rej")) == "v2_bad"

    status = get_lifecycle_status(tmp_path, "wl_rej")
    assert status["has_champion"] is True
    assert status["has_challenger"] is True
    assert status["challenger"]["cv_pinball_loss"] == pytest.approx(0.168)
    assert status["history"][-1]["action"] == "rejected"


def test_regime_shift_sample_growth_and_stale_champion_override() -> None:
    _, champ = _make_bundle("c", pinball=0.100, sample_count=100, coverage=0.20)
    _, chall_growth = _make_bundle("g", pinball=0.125, sample_count=130, coverage=0.25)
    d_growth = evaluate_challenger(champ, chall_growth)
    assert d_growth.promoted is True
    assert d_growth.trigger == "regime_shift"

    _, chall_catastrophic = _make_bundle("cat", pinball=0.140, sample_count=150, coverage=0.20)
    assert evaluate_challenger(champ, chall_catastrophic).promoted is False

    _, chall_bad_cov = _make_bundle("cov", pinball=0.120, sample_count=150, coverage=0.42)
    assert evaluate_challenger(champ, chall_bad_cov).promoted is False

    _, stale_champ = _make_bundle("old", pinball=0.100, sample_count=100, days_ago=9.0)
    _, worse_chall = _make_bundle("new", pinball=0.145, sample_count=100)
    d_stale = evaluate_challenger(stale_champ, worse_chall)
    assert d_stale.promoted is True
    assert d_stale.trigger == "stale_champion"


def test_rollback_restores_exact_previous_bundle(tmp_path: Path) -> None:
    b1, d1 = _make_bundle("v1", pinball=0.150, sample_count=100)
    b2, d2 = _make_bundle("v2", pinball=0.130, sample_count=102)
    commit_training_candidate(tmp_path, "wl_rb", b1, d1)
    commit_training_candidate(tmp_path, "wl_rb", b2, d2)

    res = rollback_model(tmp_path, "wl_rb")
    assert res["rolled_back"] is True
    assert _load_tag(champion_path(tmp_path, "wl_rb")) == "v1"
    assert _load_tag(challenger_path(tmp_path, "wl_rb")) == "v2"
    assert not previous_champion_path(tmp_path, "wl_rb").exists()
    assert res["active_diag"]["cv_pinball_loss"] == pytest.approx(0.150)
    assert res["previous_diag"]["cv_pinball_loss"] == pytest.approx(0.130)

    with pytest.raises(FileNotFoundError):
        rollback_model(tmp_path, "wl_rb")


def test_force_promote_challenger_and_history_cap(tmp_path: Path) -> None:
    b1, d1 = _make_bundle("v1", pinball=0.100, sample_count=100)
    commit_training_candidate(tmp_path, "wl_fp", b1, d1)
    for i in range(12):
        bi, di = _make_bundle(f"bad_{i}", pinball=0.150 + i * 0.001, sample_count=100)
        commit_training_candidate(tmp_path, "wl_fp", bi, di)

    status_before = get_lifecycle_status(tmp_path, "wl_fp")
    assert len(status_before["history"]) == MAX_HISTORY_EVENTS

    res = force_promote_challenger(tmp_path, "wl_fp")
    assert res["promoted"] is True
    assert _load_tag(champion_path(tmp_path, "wl_fp")) == "bad_11"
    assert _load_tag(previous_champion_path(tmp_path, "wl_fp")) == "v1"
    assert not challenger_path(tmp_path, "wl_fp").exists()

    with pytest.raises(FileNotFoundError):
        force_promote_challenger(tmp_path, "wl_fp")


def test_model_lifecycle_api_endpoints(tmp_path: Path) -> None:
    wl_id = "search_xyz"
    wl_obj = SimpleNamespace(search_id=wl_id, league="Standard", item_group="unique:liminal_coil")
    m_key = pool_model_key(wl_obj.league, wl_obj.item_group, wl_id)

    invalidated: list[str] = []

    class _FakeRepo:
        def get_watchlist(self, sid: str) -> Any:
            return wl_obj if sid == wl_id else None

    class _FakeScorer:
        models_dir = tmp_path

        def invalidate_bundle(self, key: str) -> None:
            invalidated.append(key)

    app = FastAPI()
    app.state.repo = _FakeRepo()
    app.state.scorer = _FakeScorer()
    app.include_router(lifecycle_router)
    client = TestClient(app)

    assert client.get("/api/watchlists/missing/model-lifecycle").status_code == 404
    assert client.post(f"/api/watchlists/{wl_id}/model/rollback").status_code == 404
    assert client.post(f"/api/watchlists/{wl_id}/model/promote").status_code == 404

    b1, d1 = _make_bundle("v1", pinball=0.140, sample_count=100)
    b2_bad, d2_bad = _make_bundle("v2_bad", pinball=0.175, sample_count=100)
    commit_training_candidate(tmp_path, m_key, b1, d1)
    commit_training_candidate(tmp_path, m_key, b2_bad, d2_bad)

    r_get = client.get(f"/api/watchlists/{wl_id}/model-lifecycle")
    assert r_get.status_code == 200
    body = r_get.json()
    assert body["model_key"] == m_key
    assert body["has_champion"] is True
    assert body["has_previous"] is False
    assert body["has_challenger"] is True

    r_prom = client.post(f"/api/watchlists/{wl_id}/model/promote")
    assert r_prom.status_code == 200
    assert r_prom.json()["promoted"] is True
    assert r_prom.json()["has_previous"] is True
    assert r_prom.json()["has_challenger"] is False
    assert _load_tag(champion_path(tmp_path, m_key)) == "v2_bad"
    assert invalidated == [m_key]

    r_rb = client.post(f"/api/watchlists/{wl_id}/model/rollback")
    assert r_rb.status_code == 200
    assert r_rb.json()["rolled_back"] is True
    assert r_rb.json()["has_champion"] is True
    assert r_rb.json()["has_challenger"] is True
    assert _load_tag(champion_path(tmp_path, m_key)) == "v1"
    assert invalidated == [m_key, m_key]
