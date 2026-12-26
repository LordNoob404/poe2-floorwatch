"""Unit tests for stat price curve computation and GET /api/suggestions/stat-curve."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.ml.stat_curve import compute_stat_price_curve

LEAGUE = "Conquerors of Wraeclast"
STAT_MAIN = "explicit.stat_2412053423"
STAT_MINOR = "explicit.stat_1111111111"
STAT_LOW_POL = "explicit.stat_2222222222"


def _row(
    lid: str,
    val: float,
    price: float,
    *,
    corrupted: bool = False,
    sockets: int = 0,
    fx_status: str = "ok",
    identified: bool = True,
    bounds: tuple[float, float] = (8.0, 12.0),
    stat_hash: str = STAT_MAIN,
    extra_mods: dict[str, float] | None = None,
    extra_bounds: dict[str, tuple[float, float]] | None = None,
    extra_labels: dict[str, str] | None = None,
    net_price_exalt: float | None = None,
    has_buyout_fee: bool = True,
    item_name: str = "Threaded Light",
    item_group: str = "unique:threaded light",
    gone_at: str | None = None,
    estimated_sold: int = 0,
) -> dict[str, Any]:
    mod_values = {stat_hash: val, **(extra_mods or {})}
    mod_bounds: dict[str, list[float]] = {stat_hash: [bounds[0], bounds[1]]}
    if extra_bounds:
        for k, (lo, hi) in extra_bounds.items():
            mod_bounds[k] = [lo, hi]
    mod_labels = {stat_hash: "#% increased Spell Damage per 10 Spirit", **(extra_labels or {})}
    feats: dict[str, Any] = {
        "item_name": item_name,
        "base_type": "Woven Focus",
        "rarity": "unique",
        "identified": identified,
        "corrupted": corrupted,
        "socket_count": sockets,
        "quality": 0,
        "ilvl": 80,
        "granted_skill_level": 0,
        "enchant_hashes": [],
        "mod_values": mod_values,
        "mod_bounds": mod_bounds,
        "mod_labels": mod_labels,
        "explicit_stat_hashes": list(mod_values.keys()),
        "has_buyout_fee": has_buyout_fee,
    }
    return {
        "listing_id": lid,
        "league": LEAGUE,
        "item_name": item_name,
        "item_group": item_group,
        "price_amount": price,
        "price_currency": "exalted",
        "price_exalt": price,
        "net_price_exalt": net_price_exalt,
        "fx_status": fx_status,
        "has_buyout_fee": has_buyout_fee,
        "indexed_at": "2026-12-25T12:00:00Z",
        "gone_at": gone_at,
        "estimated_sold": estimated_sold,
        "features": feats,
    }


def _sample_pool() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    # Clean base rolls 8..12: linear step of +4 exalt per point (2, 6, 10, 14, 18)
    for v, p in [(8.0, 2.0), (9.0, 6.0), (10.0, 10.0), (11.0, 14.0), (12.0, 18.0)]:
        for j in range(5):
            rows.append(
                _row(
                    f"c_{int(v)}_{j}",
                    v,
                    p,
                    corrupted=False,
                    sockets=1 if j == 0 else 0,
                    extra_mods={STAT_MINOR: float(10 + j)},
                    extra_bounds={STAT_MINOR: (10.0, 14.0)},
                    extra_labels={STAT_MINOR: "+# to Spirit"},
                )
            )
    # Corrupted over-rolls 13..15: steep jumps (180, 580, 1800)
    for v, p in [(13.0, 180.0), (14.0, 580.0), (15.0, 1800.0)]:
        for j in range(3):
            rows.append(
                _row(
                    f"o_{int(v)}_{j}",
                    v,
                    p,
                    corrupted=True,
                    sockets=1 if j == 0 else 0,
                    extra_mods={STAT_MINOR: 12.0},
                    extra_bounds={STAT_MINOR: (10.0, 14.0)},
                    extra_labels={STAT_MINOR: "+# to Spirit"},
                )
            )
    return rows


def test_clean_and_over_roll_curve_math() -> None:
    rows = _sample_pool()
    rows.append(_row("bad_fx", 12.0, 9999.0, fx_status="quarantined"))
    rows.append(_row("unid", 12.0, 9999.0, identified=False))
    rows.append(_row("under", 7.0, 1.0, corrupted=True))

    curve = compute_stat_price_curve(
        rows,
        mod_weights={STAT_MAIN: 0.44, STAT_MINOR: 0.12},
    )
    assert curve["total_listings"] == len(rows)
    assert curve["filtered_listings"] == len(rows) - 2  # excludes bad_fx and unid

    # Sorting puts higher-weight stat first
    assert [s["stat_hash"] for s in curve["available_stats"]] == [STAT_MAIN, STAT_MINOR]
    assert curve["available_stats"][0]["has_over_rolls"] is True
    assert curve["available_stats"][0]["base_bounds"] == [8.0, 12.0]
    assert curve["available_stats"][1]["has_over_rolls"] is False

    assert curve["selected_stat"]["stat_hash"] == STAT_MAIN
    assert curve["selected_stat"]["polarity"] == "higher"

    pts = {p["value"]: p for p in curve["points"]}
    assert list(pts.keys()) == [7.0, 8.0, 9.0, 10.0, 11.0, 12.0, 13.0, 14.0, 15.0]
    assert pts[7.0]["is_under_roll"] is True and pts[7.0]["is_over_roll"] is False
    assert pts[12.0]["is_over_roll"] is False and pts[12.0]["p20_exalt"] == pytest.approx(18.0)
    assert pts[12.0]["mult_vs_base_max"] == pytest.approx(1.0)
    assert pts[13.0]["is_over_roll"] is True and pts[13.0]["corrupted_n"] == 3 and pts[13.0]["clean_n"] == 0
    assert pts[13.0]["delta_p20_exalt"] == pytest.approx(162.0)
    assert pts[13.0]["mult_vs_prev"] == pytest.approx(10.0)
    assert pts[15.0]["mult_vs_base_max"] == pytest.approx(100.0)

    steps = curve["steps"]
    assert len(steps) == 8
    corr_steps = [s for s in steps if s["is_corruption_step"]]
    clean_steps = [s for s in steps if not s["is_corruption_step"]]
    assert [(s["from_val"], s["to_val"]) for s in corr_steps] == [(12.0, 13.0), (13.0, 14.0), (14.0, 15.0)]
    assert corr_steps[0]["delta_exalt"] == pytest.approx(162.0)
    assert corr_steps[0]["cost_per_point_exalt"] == pytest.approx(162.0)
    assert corr_steps[0]["multiplier"] == pytest.approx(10.0)
    assert corr_steps[0]["to_n"] == 3
    assert len(clean_steps) == 5

    summary = curve["summary"]
    assert summary["base_max_p20_exalt"] == pytest.approx(18.0)
    assert summary["over_roll_max_p20_exalt"] == pytest.approx(1800.0)
    assert summary["over_roll_multiplier"] == pytest.approx(100.0)
    # Clean steps: (2-1)=1, (6-2)=4, (10-6)=4, (14-10)=4, (18-14)=4 -> avg 3.4
    assert summary["clean_cost_per_point_exalt"] == pytest.approx(3.4)
    # Over-roll steps: 162, 400, 1220 -> avg 594.0
    assert summary["over_roll_cost_per_point_exalt"] == pytest.approx(594.0)


def test_filters_sockets_corrupted_net_price_and_polarity() -> None:
    rows = _sample_pool()
    clean_curve = compute_stat_price_curve(rows, corrupted="clean")
    assert clean_curve["filtered_listings"] == 25
    assert all(not p["is_over_roll"] for p in clean_curve["points"])
    assert clean_curve["summary"]["over_roll_max_p20_exalt"] is None
    assert clean_curve["summary"]["over_roll_multiplier"] is None
    assert clean_curve["summary"]["clean_cost_per_point_exalt"] == pytest.approx(4.0)

    sock_curve = compute_stat_price_curve(rows, sockets=1)
    assert sock_curve["filtered_listings"] == 8
    assert all(p["n"] == 1 for p in sock_curve["points"])

    corr_curve = compute_stat_price_curve(rows, corrupted="corrupted")
    assert corr_curve["filtered_listings"] == 9
    assert all(p["is_over_roll"] for p in corr_curve["points"])
    assert corr_curve["summary"]["base_max_p20_exalt"] is None
    assert corr_curve["summary"]["over_roll_multiplier"] is None

    # Net rune price preference + lower polarity over-roll below lo
    pol_rows = [
        _row("p1", 3.0, 200.0, net_price_exalt=150.0, corrupted=True, bounds=(5.0, 10.0), stat_hash=STAT_LOW_POL),
        _row("p2", 5.0, 100.0, net_price_exalt=80.0, corrupted=False, bounds=(5.0, 10.0), stat_hash=STAT_LOW_POL),
        _row("p3", 10.0, 40.0, net_price_exalt=20.0, corrupted=False, bounds=(5.0, 10.0), stat_hash=STAT_LOW_POL),
    ]
    pol_curve = compute_stat_price_curve(
        pol_rows,
        polarity_overrides={STAT_LOW_POL: "lower"},
        use_net_rune_price=True,
    )
    assert pol_curve["selected_stat"]["polarity"] == "lower"
    assert pol_curve["available_stats"][0]["has_over_rolls"] is True
    p_by_v = {p["value"]: p for p in pol_curve["points"]}
    assert p_by_v[3.0]["is_over_roll"] is True and p_by_v[3.0]["p20_exalt"] == pytest.approx(150.0)
    assert p_by_v[5.0]["p20_exalt"] == pytest.approx(80.0)
    assert pol_curve["summary"]["base_max_p20_exalt"] == pytest.approx(80.0)
    assert pol_curve["summary"]["over_roll_multiplier"] == pytest.approx(round(150.0 / 80.0, 2))


def test_binning_empty_and_model_bundle_failsafe() -> None:
    # Empty and unidentified pools
    empty = compute_stat_price_curve([])
    assert empty["selected_stat"] is None and empty["points"] == [] and empty["steps"] == []

    unid_only = compute_stat_price_curve([_row("u1", 10.0, 5.0, identified=False)])
    assert unid_only["filtered_listings"] == 0 and unid_only["selected_stat"] is None

    # Only 1 distinct value -> no selectable stats
    single_val = compute_stat_price_curve([_row("s1", 10.0, 5.0), _row("s2", 10.0, 8.0)])
    assert single_val["filtered_listings"] == 2 and single_val["selected_stat"] is None

    # > 30 distinct values -> binned into <= 16 equal-width bins
    many = [_row(f"m{i}", float(i), float(10 + i * 2), bounds=(0.0, 50.0)) for i in range(45)]
    binned = compute_stat_price_curve(many)
    assert 1 < len(binned["points"]) <= 16

    # Fail-safe broken bundle returns None for model_p20_exalt without crashing
    broken = compute_stat_price_curve(_sample_pool(), bundle={"model_q20": object()})
    assert all(p["model_p20_exalt"] is None for p in broken["points"])

    # Valid bundle populates model_p20_exalt via predict_model_details
    class _FakeModel:
        def predict(self, x: Any) -> list[float]:
            return [2.5]

    fake_bundle = {
        "model": _FakeModel(),
        "oof_sigma": 0.2,
        "n_stats": 0,
        "n_enchants": 0,
        "n_features": 6,
        "stat_hash_index": {},
        "enchant_index": {},
        "frequent_enchant_set": set(),
    }
    modeled = compute_stat_price_curve(_sample_pool(), bundle=fake_bundle)
    assert all(p["model_p20_exalt"] is not None and p["model_p20_exalt"] > 0 for p in modeled["points"])


def test_api_stat_curve_endpoint(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "test.db",
        models_dir=tmp_path / "models",
        enable_startup_fx_refresh=False,
    )
    with TestClient(app) as client:
        # No watchlists yet -> 404
        assert client.get("/api/suggestions/stat-curve").status_code == 404

        repo = app.state.repo
        repo.upsert_watchlist(
            "small_wl",
            "Small Item",
            LEAGUE,
            "https://example.com/small",
            item_name="Small Item",
            item_group="unique:small item",
            listing_count=2,
        )
        repo.upsert_listings(
            "small_wl",
            [_row("sm1", 1.0, 5.0, item_name="Small Item", item_group="unique:small item"),
             _row("sm2", 2.0, 10.0, item_name="Small Item", item_group="unique:small item")],
        )

        pool_rows = _sample_pool()
        repo.upsert_watchlist(
            "tl_wl",
            "Threaded Light",
            LEAGUE,
            "https://example.com/tl",
            item_name="Threaded Light",
            item_group="unique:threaded light",
            listing_count=len(pool_rows),
        )
        repo.upsert_listings("tl_wl", pool_rows)
        # Add a gone estimated_sold row to verify active_only toggle
        repo.upsert_listings(
            "tl_wl",
            [_row("sold_16", 16.0, 5000.0, corrupted=True, gone_at="2026-12-26T00:00:00Z", estimated_sold=1)],
        )

        # No params -> resolves largest pooled watchlist (tl_wl)
        r_default = client.get("/api/suggestions/stat-curve")
        assert r_default.status_code == 200
        body = r_default.json()
        assert body["search_id"] == "tl_wl"
        assert body["item_name"] == "Threaded Light"
        assert body["item_group"] == "unique:threaded light"
        assert body["league"] == LEAGUE
        assert body["total_listings"] == len(pool_rows)
        assert body["summary"]["over_roll_multiplier"] == pytest.approx(100.0)
        assert max(p["value"] for p in body["points"]) == 15.0

        # active_only=false includes estimated_sold row
        r_all = client.get("/api/suggestions/stat-curve?active_only=false")
        assert r_all.status_code == 200
        assert r_all.json()["total_listings"] == len(pool_rows) + 1
        assert max(p["value"] for p in r_all.json()["points"]) == 16.0

        # Resolve by (league, item_group) + stat_hash + corrupted filter
        r_ig = client.get(
            f"/api/suggestions/stat-curve?league={LEAGUE}&item_group=unique:threaded light"
            f"&stat_hash={STAT_MINOR}&corrupted=clean&sockets=0"
        )
        assert r_ig.status_code == 200
        ig_body = r_ig.json()
        assert ig_body["selected_stat"]["stat_hash"] == STAT_MINOR
        assert ig_body["filtered_listings"] == 20

        # Resolve by search_id
        r_sid = client.get("/api/suggestions/stat-curve?search_id=small_wl")
        assert r_sid.status_code == 200
        assert r_sid.json()["item_name"] == "Small Item"

        # Missing search_id or item_group -> 404
        assert client.get("/api/suggestions/stat-curve?search_id=does_not_exist").status_code == 404
        assert client.get("/api/suggestions/stat-curve?item_group=unique:nope").status_code == 404
