"""Tests for tie-safe post-retrain drift detection and rejected-challenger snapshot preservation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.db.repository import Repository
from app.schemas import ModelDiagnostics, ScoredHit


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _hit(sid: str, idx: int, received_at: str, listed: float, floor: float) -> ScoredHit:
    return ScoredHit(
        listing_id=f"lid_{idx}",
        search_id=sid,
        item_name="Threaded Light",
        base_type="Woven Focus",
        listed_raw=f"{listed} ex",
        listed_exalt=listed,
        model_floor_exalt=floor,
        effective_floor_exalt=floor,
        bucket_key="skill0|sock0|corr0|enc:none",
        received_at=received_at,
        mode="dual",
        tier=0,
    )


def test_drift_ignores_exact_1ex_floor_ties_and_resets_after_retrain(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "drift.db")
    base_t = datetime(2026, 12, 26, 20, 0, 0, tzinfo=timezone.utc)
    repo.upsert_watchlist("s1", "Threaded Light", "Conquerors", "https://pathofexile2.com/trade/search/poe2/Conquerors/s1")

    # 25 hits strictly undercutting floor (pre-retrain) -> genuine drift!
    for i in range(25):
        repo.save_live_event(_hit("s1", i, _iso(base_t + timedelta(minutes=i)), listed=50.0, floor=100.0), 50.0, "exalted", False)
    d_before = repo.compute_drift_status("s1")
    assert d_before.drifted is True

    # Saving a newer model snapshot immediately resets drift because post-train hits < 15!
    retrain_t = base_t + timedelta(hours=1)
    repo.save_model_snapshot(
        "s1",
        ModelDiagnostics(sample_count=100, mode="dual", cv_pinball_loss=0.2, cv_mdape=0.2, trained_at=_iso(retrain_t)),
    )
    d_reset = repo.compute_drift_status("s1")
    assert d_reset.drifted is False
    assert d_reset.sample_count == 0

    # 25 post-retrain hits tied at exact 1.0 ex == 1.0 ex floor -> MUST NOT falsely trigger drift!
    for i in range(25):
        repo.save_live_event(
            _hit("s1", 100 + i, _iso(retrain_t + timedelta(minutes=i + 1)), listed=1.0, floor=1.0),
            1.0, "exalted", False,
        )
    d_tied = repo.compute_drift_status("s1")
    assert d_tied.sample_count == 25
    assert d_tied.drifted is False

    # Genuine market rise (25 hits all far above floor) -> DOES trigger drift!
    retrain_t2 = retrain_t + timedelta(hours=2)
    repo.save_model_snapshot(
        "s1",
        ModelDiagnostics(sample_count=100, mode="dual", cv_pinball_loss=0.2, cv_mdape=0.2, trained_at=_iso(retrain_t2)),
    )
    for i in range(25):
        repo.save_live_event(
            _hit("s1", 200 + i, _iso(retrain_t2 + timedelta(minutes=i + 1)), listed=250.0, floor=100.0),
            250.0, "exalted", False,
        )
    d_rise = repo.compute_drift_status("s1")
    assert d_rise.drifted is True
    assert d_rise.reason is not None and "risen" in d_rise.reason
    repo.close()
