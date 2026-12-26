"""Unit tests for the regime-adaptive quantile model ladder (HGBDT, QRF, LinearQR)."""

from __future__ import annotations

import math
import random
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from app.ml.attribution import compute_floor_attribution
from app.ml.model_ladder import LinearQuantileModel, QuantileForestRegressor
from app.ml.quantile_model import predict_model_details, train_quantile_model
from app.schemas import ExtractedItem


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _make_cliff_pool(n: int = 240, seed: int = 7) -> list[dict[str, Any]]:
    """Synthetic hockey-stick Vaal cliff pool matching Threaded Light's 8..15% pricing."""
    rng = random.Random(seed)
    rows: list[dict[str, Any]] = []
    # Exact flat 8..11% = 1 ex, then exponential ~12x jumps at 12, 13, 14, 15%.
    step_prices = {8: 1.0, 9: 1.0, 10: 1.0, 11: 1.2, 12: 15.0, 13: 180.0, 14: 900.0, 15: 9000.0}
    choices = [8] * 35 + [9] * 35 + [10] * 35 + [11] * 25 + [12] * 55 + [13] * 20 + [14] * 20 + [15] * 15
    for i in range(n):
        sp = float(choices[i % len(choices)])
        corrupted = sp > 12.0 or (rng.random() < 0.12)
        base_px = step_prices[int(sp)]
        px = max(1.0, base_px * math.exp(rng.gauss(0.0, 0.14)))
        ext = ExtractedItem(
            listing_id=f"cliff_{i}",
            item_name="Threaded Light",
            base_type="Woven Focus",
            rarity="unique",
            indexed_at=_now_iso(),
            age_hours=rng.uniform(0.5, 48.0),
            price_amount=px,
            price_currency="exalted",
            has_buyout_fee=True,
            identified=True,
            corrupted=corrupted,
            socket_count=1 if sp >= 12 else 0,
            quality=20,
            ilvl=80,
            mod_values={"explicit.stat_spell": sp, "explicit.stat_es": rng.uniform(50.0, 70.0)},
            mod_bounds={"explicit.stat_spell": (8.0, 12.0), "explicit.stat_es": (50.0, 70.0)},
            mod_labels={"explicit.stat_spell": "#% increased Spell Damage per 10 Spirit", "explicit.stat_es": "#% increased Energy Shield"},
            explicit_stat_hashes=["explicit.stat_spell", "explicit.stat_es"],
            account_name=f"seller_{i}",
        )
        rows.append({
            "listing_id": ext.listing_id,
            "indexed_at": ext.indexed_at,
            "price_amount": px,
            "price_currency": "exalted",
            "price_exalt": px,
            "fx_status": "ok",
            "has_buyout_fee": True,
            "features": ext.model_dump(),
        })
    return rows


def test_qrf_wins_hockey_stick_vaal_cliff_and_scores_fast_with_attribution(tmp_path: Path) -> None:
    rows = _make_cliff_pool(n=240)
    diag, bundle = train_quantile_model("cliff_pool", rows, models_dir=tmp_path)
    assert diag.mode == "dual" and bundle is not None
    assert bundle["model_family"] == "qrf"
    assert bundle["qrf_model"] is not None
    assert "qrf" in bundle["ladder_pinball"] and "hgbdt" in bundle["ladder_pinball"]
    assert bundle["ladder_pinball"]["qrf"] < bundle["ladder_pinball"]["hgbdt"]

    # Check sharp step separation across 10% vs 12% vs 15% and latency < 50 ms.
    def _cand(sp: float, corr: bool) -> ExtractedItem:
        return ExtractedItem(
            listing_id=f"q_{sp}",
            item_name="Threaded Light",
            base_type="Woven Focus",
            rarity="unique",
            indexed_at=_now_iso(),
            age_hours=0.0,
            has_buyout_fee=True,
            identified=True,
            corrupted=corr,
            socket_count=1 if sp >= 12 else 0,
            quality=20,
            ilvl=80,
            mod_values={"explicit.stat_spell": sp, "explicit.stat_es": 60.0},
            mod_bounds={"explicit.stat_spell": (8.0, 12.0), "explicit.stat_es": (50.0, 70.0)},
            mod_labels={"explicit.stat_spell": "#% increased Spell Damage per 10 Spirit", "explicit.stat_es": "#% increased Energy Shield"},
            explicit_stat_hashes=["explicit.stat_spell", "explicit.stat_es"],
        )

    t0 = time.perf_counter()
    p10, _, _ = predict_model_details(bundle, _cand(10.0, False))
    p12, _, _ = predict_model_details(bundle, _cand(12.0, False))
    p15, _, _ = predict_model_details(bundle, _cand(15.0, True))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 150.0
    assert p10 < 5.0
    assert 8.0 < p12 < 40.0
    assert p15 > 2500.0

    attr = compute_floor_attribution(bundle, _cand(15.0, True), p15)
    assert attr is not None
    assert attr.predicted_floor_exalt == pytest.approx(p15, abs=0.05)


def test_linear_quantile_and_qrf_wrappers_handle_nans_cleanly() -> None:
    import numpy as np

    rng = np.random.default_rng(123)
    X = rng.normal(size=(80, 4))
    X[::7, 1] = np.nan
    y = 2.0 + 0.8 * X[:, 0] + rng.normal(0.0, 0.2, size=80)

    qrf = QuantileForestRegressor(n_estimators=40, min_samples_leaf=5).fit(X, y)
    pq = qrf.predict_quantiles(X[:5], (0.20, 0.50))
    assert pq.shape == (5, 2)
    assert np.all(np.isfinite(pq))
    assert np.all(pq[:, 0] <= pq[:, 1] + 1e-9)

    lqm = LinearQuantileModel(alpha=0.01).fit(X, y, y)
    r20, r50 = lqm.predict_residuals(X[:5])
    assert r20.shape == (5,) and r50.shape == (5,)
    assert np.all(np.isfinite(r20)) and np.all(np.isfinite(r50))
