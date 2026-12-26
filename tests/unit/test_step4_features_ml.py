"""Unit tests for Step 4 V2 sockets, desired preferences, ML Layer A/B, and auto-watchlists."""

from __future__ import annotations

import base64
import gzip
import json
import math
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.features.extractor import PoE2FeatureExtractor
from app.features.preferences import compute_player_fit
from app.ml.auto_watchlist import generate_suggestions
from app.ml.pareto import find_pareto_floor
from app.ml.pareto_parse import parse_listing_for_pareto
from app.ml.quantile_model import train_quantile_model
from app.ml.scorer import FloorScorer
from app.schemas import ExtractedItem, ModelDiagnostics, ScorerProtocol, WatchlistConfig
from app.schemas_v2 import DesiredPref

NOW = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)
FIXTURES_DIR = ROOT / "tests" / "fixtures"


def _iso_hours_ago(hours: float) -> str:
    return (NOW - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def _make_row(item: ExtractedItem, price_exalt: float, **extra: Any) -> dict[str, Any]:
    row = {
        "listing_id": item.listing_id,
        "indexed_at": item.indexed_at,
        "price_amount": item.price_amount,
        "price_currency": item.price_currency,
        "price_exalt": price_exalt,
        "fx_status": "ok",
        "has_buyout_fee": item.has_buyout_fee,
        "features_json": item.model_dump_json(),
    }
    row.update(extra)
    return row


def _decode_trade_url(url: str) -> dict[str, Any]:
    encoded = url.rsplit("/", 1)[1]
    return json.loads(gzip.decompress(base64.urlsafe_b64decode(encoded)).decode("utf-8"))


def _build_dataset(
    n: int = 210,
    seed: int = 42,
    include_net_price: bool = False,
) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    rows: list[dict[str, Any]] = []
    for i in range(n):
        sock = 2 if i % 3 == 0 else (1 if i % 3 == 1 else 0)
        corr = i % 5 == 0
        cast = rng.randint(15, 25)
        chaos = rng.randint(23, 31)
        phys = rng.randint(23, 31)
        es = rng.randint(100, 300)
        roll_frac = ((cast - 15) / 10.0 + (chaos - 23) / 8.0 + (phys - 23) / 8.0) / 3.0
        base = 200.0 + 180.0 * sock + (40.0 if corr else 0.0) + 250.0 * roll_frac
        price_ex = max(50.0, round(base + rng.uniform(-25.0, 25.0), 1))
        age_h = rng.uniform(0.5, 48.0)
        item = ExtractedItem(
            listing_id=f"s4_{i}",
            item_name="Liminal Coil",
            base_type="Twisted Wand",
            rarity="unique",
            indexed_at=_iso_hours_ago(age_h),
            age_hours=age_h,
            price_amount=price_ex,
            price_currency="exalted",
            has_buyout_fee=True,
            corrupted=corr,
            socket_count=sock,
            empty_socket_count=sock,
            filled_socket_count=0,
            quality=20,
            ilvl=82,
            granted_skill_level=20,
            mod_values={
                "explicit.stat_cast_speed": float(cast),
                "explicit.stat_chaos_per_curse": float(chaos),
                "explicit.stat_phys_per_curse": float(phys),
            },
            mod_bounds={
                "explicit.stat_cast_speed": (15.0, 25.0),
                "explicit.stat_chaos_per_curse": (23.0, 31.0),
                "explicit.stat_phys_per_curse": (23.0, 31.0),
            },
            mod_labels={
                "explicit.stat_cast_speed": "#% increased Cast Speed",
                "explicit.stat_chaos_per_curse": "Gain #% extra Chaos",
                "explicit.stat_phys_per_curse": "Gain #% extra Physical",
            },
            explicit_stat_hashes=[
                "explicit.stat_cast_speed",
                "explicit.stat_chaos_per_curse",
                "explicit.stat_phys_per_curse",
            ],
            local_stats={"es": float(es)},
        )
        extra: dict[str, Any] = {}
        if include_net_price:
            extra["net_price_exalt"] = round(price_ex * 0.5, 2)
        rows.append(_make_row(item, price_ex, **extra))
    return rows


def test_extractor_populates_socket_rune_and_innate_gem_details() -> None:
    extractor = PoE2FeatureExtractor()
    entry = {
        "id": "sock_item_1",
        "listing": {"method": "instant", "fee": {"amount": 5000, "currency": "gold"}, "price": {"amount": 5, "currency": "divine"}},
        "item": {
            "name": "Liminal Coil",
            "baseType": "Twisted Wand",
            "rarity": "unique",
            "sockets": [{"group": 0, "type": "rune"}, {"group": 1, "type": "rune"}],
            "grantedSkills": [
                {"name": "Grants Skill", "values": [["Level 19 Coiling Bolts", 25]], "hash": "stat.skill.coiling_bolts"}
            ],
            "socketedItems": [
                {
                    "frameType": 5,
                    "frameTypeId": "Currency",
                    "typeLine": "Perfect Iron Rune",
                    "baseType": "Perfect Iron Rune",
                    "properties": [{"name": "[Rune|Rune]", "values": []}],
                    "socket": 0,
                },
                {
                    "frameType": 4,
                    "frameTypeId": "Gem",
                    "support": False,
                    "gemSockets": ["B", "B"],
                    "typeLine": "Coiling Bolts",
                    "baseType": "Coiling Bolts",
                    "properties": [{"name": "Level", "values": [["19", 0]]}],
                },
            ],
            "runeMods": [{"description": "20% increased [Physical] Damage", "hash": "stat.rune.stat_1509134228"}],
            "extended": {"hashes": {"skill": [["skill.coiling_bolts", None]]}},
        },
    }
    ext = extractor.extract(entry, now=NOW)
    assert ext.socket_count == 2
    assert ext.filled_socket_count == 1
    assert ext.empty_socket_count == 1
    assert ext.socketed_rune_names == ["Perfect Iron Rune"]
    assert len(ext.socketed_gem_details) == 1
    gem = ext.socketed_gem_details[0]
    assert gem["name"] == "Coiling Bolts"
    assert gem["is_innate"] is True
    assert gem["kind"] == "innate_skill"
    assert gem["level"] == 19

    # Real fixture smoke check
    real_entries = json.loads((FIXTURES_DIR / "liminal_coil_real_poe2_fetch.json").read_text(encoding="utf-8"))["result"]
    real_rune = next(e for e in real_entries if e["id"] == "real_lc_10_sock1_rune")
    r_ext = extractor.extract(real_rune, now=NOW)
    assert r_ext.empty_socket_count == 0
    assert r_ext.filled_socket_count == 1
    assert r_ext.socketed_rune_names == ["Hedgewitch Assandra's Rune of Wisdom"]
    assert r_ext.socketed_gem_details[0]["name"] == "Coiling Bolts"
    assert r_ext.socketed_gem_details[0]["is_innate"] is True


def test_preferences_scoring_mins_and_empirical_bounds() -> None:
    cand = ExtractedItem(
        listing_id="cand_p",
        item_name="Rare Shield",
        base_type="Tower Shield",
        rarity="rare",
        indexed_at=_iso_hours_ago(1.0),
        age_hours=1.0,
        socket_count=2,
        empty_socket_count=2,
        filled_socket_count=0,
        mod_values={"explicit.stat_cast_speed": 23.0},
        mod_bounds={"explicit.stat_cast_speed": (15.0, 25.0)},
        local_stats={"es": 300.0},
        explicit_stat_hashes=["explicit.stat_cast_speed"],
    )
    # Empty prefs -> all None
    assert compute_player_fit(cand, [], []) == (None, None, None)

    pool = [
        _make_row(cand.model_copy(update={"listing_id": "p1", "empty_socket_count": 0, "local_stats": {"es": 100.0}}), 100.0),
        _make_row(cand.model_copy(update={"listing_id": "p2", "empty_socket_count": 1, "local_stats": {"es": 500.0}}), 200.0),
    ]
    prefs = [
        DesiredPref(target="explicit.stat_cast_speed", weight=2.0, min_value=20.0, required=True),
        DesiredPref(target="es", weight=1.0, min_value=250.0, required=True),
        DesiredPref(target="empty_socket_count", weight=1.0, min_value=2.0, required=True),
    ]
    fit, top_pct, meets = compute_player_fit(cand, prefs, pool)
    # cast=(23-15)/10=0.8 (w=2), es=(300-100)/(500-100)=0.5 (w=1), empty=2/2=1.0 (w=1)
    # weighted=(1.6+0.5+1.0)/4.0 = 0.775 -> 77.5
    assert fit == pytest.approx(77.5, abs=0.05)
    assert top_pct == pytest.approx(22.5, abs=0.05)
    assert meets is True

    # Lower polarity override + failing required min + missing pref scores 0
    prefs_fail = [
        DesiredPref(target="explicit.stat_cast_speed", weight=2.0, min_value=20.0, required=True, polarity="lower"),
        DesiredPref(target="explicit.stat_missing", weight=2.0, min_value=10.0, required=True),
    ]
    fit_f, top_f, meets_f = compute_player_fit(cand, prefs_fail, pool)
    # cast lower=(25-23)/10=0.2 (w=2), missing=0.0 (w=2) -> weighted 10.0
    assert fit_f == pytest.approx(10.0, abs=0.05)
    assert top_f == pytest.approx(90.0, abs=0.05)
    assert meets_f is False

    # No required mins -> meets_desired_mins is None
    _, _, meets_none = compute_player_fit(cand, [DesiredPref(target="es", weight=1.0, required=False)], pool)
    assert meets_none is None

    # Best fit clips desired_roll_top_pct to >= 0.1
    fit_max, top_min, _ = compute_player_fit(cand, [DesiredPref(target="empty_socket_count", weight=1.0)], pool)
    assert fit_max == pytest.approx(100.0)
    assert top_min == pytest.approx(0.1)


def test_pareto_prefers_matching_empty_sockets_with_fallback() -> None:
    def mk(lid: str, empty: int, price: float) -> dict[str, Any]:
        item = ExtractedItem(
            listing_id=lid,
            item_name="Alpha's Howl",
            base_type="Plumed Cap",
            rarity="unique",
            indexed_at=_iso_hours_ago(2.0),
            age_hours=2.0,
            has_buyout_fee=True,
            socket_count=2,
            empty_socket_count=empty,
            filled_socket_count=2 - empty,
            mod_values={"explicit.stat_spirit": 90.0},
            mod_bounds={"explicit.stat_spirit": (80.0, 100.0)},
            explicit_stat_hashes=["explicit.stat_spirit"],
        )
        return _make_row(item, price, socketed_value_exalt=12.5 if empty == 0 else None)

    parsed = parse_listing_for_pareto(mk("chk", 0, 200.0))
    assert parsed is not None
    assert parsed.empty_socket_count == 0
    assert parsed.socketed_value_exalt == pytest.approx(12.5)

    cand = ExtractedItem(
        listing_id="cand_e",
        item_name="Alpha's Howl",
        base_type="Plumed Cap",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.5),
        age_hours=0.5,
        has_buyout_fee=True,
        socket_count=2,
        empty_socket_count=2,
        filled_socket_count=0,
        mod_values={"explicit.stat_spirit": 85.0},
        mod_bounds={"explicit.stat_spirit": (80.0, 100.0)},
        explicit_stat_hashes=["explicit.stat_spirit"],
    )
    # 3 empty-socket comps @ 500 + 2 junk-filled comps @ 150 -> picks 500
    pool_enough = [mk("j1", 0, 150.0), mk("j2", 0, 160.0), mk("e1", 2, 500.0), mk("e2", 2, 520.0), mk("e3", 2, 540.0)]
    assert find_pareto_floor(cand, pool_enough, now=NOW)["pareto_floor_exalt"] == pytest.approx(500.0)

    # Only 2 empty-socket comps (< 3) -> falls back to all matching sock=2 -> picks 150
    pool_fallback = [mk("j1", 0, 150.0), mk("j2", 0, 160.0), mk("e1", 2, 500.0), mk("e2", 2, 520.0)]
    assert find_pareto_floor(cand, pool_fallback, now=NOW)["pareto_floor_exalt"] == pytest.approx(150.0)


def test_scorer_layer_a_invariance_gating_rune_valuer_and_top_drivers(tmp_path: Path) -> None:
    dataset = _build_dataset(120, seed=11)
    assert isinstance(FloorScorer(models_dir=tmp_path), ScorerProtocol)

    cfg_base = WatchlistConfig()
    prefs = [DesiredPref(target="explicit.stat_cast_speed", weight=3.0, min_value=24.0, required=True)]
    cfg_prefs = WatchlistConfig(desired_prefs=prefs, focus_training_on_desired=False, alert_gate_mode="market_only")

    scorer_a = FloorScorer(models_dir=tmp_path / "a")
    scorer_b = FloorScorer(models_dir=tmp_path / "b")
    diag_a, bundle_a = train_quantile_model("inv", dataset, models_dir=tmp_path / "a", now=NOW)
    diag_b, bundle_b = train_quantile_model(
        "inv", dataset, models_dir=tmp_path / "b", desired_prefs=prefs, focus_training_on_desired=False, now=NOW
    )
    scorer_a._bundles["inv"] = bundle_a
    scorer_b._bundles["inv"] = bundle_b
    assert diag_a.mode == "dual" and diag_b.mode == "dual"
    assert diag_a.cv_pinball_loss == pytest.approx(diag_b.cv_pinball_loss, rel=1e-12)
    assert len(diag_a.feature_schema["diagnostics_extra"]["top_drivers"]) >= 1
    assert all({"target", "label", "weight"} <= set(d.keys()) for d in diag_a.feature_schema["diagnostics_extra"]["top_drivers"])

    # Candidate is cheap (100 ex vs ~600+ floor) with cast speed 18 (fails min_value=24)
    cand = ExtractedItem(
        listing_id="cand_gate",
        item_name="Liminal Coil",
        base_type="Twisted Wand",
        rarity="unique",
        indexed_at=_iso_hours_ago(0.2),
        age_hours=0.2,
        price_amount=100.0,
        price_currency="exalted",
        has_buyout_fee=True,
        corrupted=False,
        socket_count=2,
        empty_socket_count=1,
        filled_socket_count=1,
        socketed_rune_names=["Perfect Iron Rune"],
        socketed_gem_details=[{"name": "Coiling Bolts", "level": 20, "is_innate": True, "kind": "innate_skill"}],
        quality=20,
        ilvl=82,
        granted_skill_level=20,
        mod_values={
            "explicit.stat_cast_speed": 18.0,
            "explicit.stat_chaos_per_curse": 29.0,
            "explicit.stat_phys_per_curse": 29.0,
        },
        mod_bounds={
            "explicit.stat_cast_speed": (15.0, 25.0),
            "explicit.stat_chaos_per_curse": (23.0, 31.0),
            "explicit.stat_phys_per_curse": (23.0, 31.0),
        },
        explicit_stat_hashes=[
            "explicit.stat_cast_speed",
            "explicit.stat_chaos_per_curse",
            "explicit.stat_phys_per_curse",
        ],
    )

    hit_a = scorer_a.score("inv", cand, 100.0, "100 exalted", "ok", cfg_base, dataset)
    hit_b = scorer_b.score("inv", cand, 100.0, "100 exalted", "ok", cfg_prefs, dataset)
    assert hit_a.model_floor_exalt is not None
    assert hit_b.model_floor_exalt == pytest.approx(hit_a.model_floor_exalt, rel=1e-9)
    assert hit_a.tier >= 1 and hit_b.tier == hit_a.tier
    assert hit_b.meets_desired_mins is False
    assert hit_b.player_fit_score is not None and hit_b.player_fit_score < 50.0

    # require_desired_mins suppresses tier to 0
    cfg_req = cfg_prefs.model_copy(update={"alert_gate_mode": "require_desired_mins"})
    hit_req = scorer_b.score("inv", cand, 100.0, "100 exalted", "ok", cfg_req, dataset)
    assert hit_req.tier == 0
    assert hit_req.model_floor_exalt == pytest.approx(hit_a.model_floor_exalt, rel=1e-9)

    # fit_and_deal suppresses tier to 0 when fit < min_fit_score even without required mins
    cfg_fit = WatchlistConfig(
        desired_prefs=[DesiredPref(target="explicit.stat_cast_speed", weight=2.0, required=False)],
        alert_gate_mode="fit_and_deal",
        min_fit_score=60.0,
    )
    hit_fit = scorer_b.score("inv", cand, 100.0, "100 exalted", "ok", cfg_fit, dataset)
    assert hit_fit.player_fit_score == pytest.approx(30.0)
    assert hit_fit.tier == 0

    # rune_valuer callable & object with .value_runes compute 0.8x net_price_exalt on both return paths
    rv_fn = lambda league, names: 50.0 if names == ["Perfect Iron Rune"] else None  # noqa: E731
    hit_rv = scorer_b.score("inv", cand, 100.0, "100 exalted", "ok", cfg_base, dataset, rune_valuer=rv_fn, league="Standard")
    assert hit_rv.socketed_value_exalt == pytest.approx(50.0)
    assert hit_rv.net_price_exalt == pytest.approx(60.0)  # 100 - 0.8 * 50
    assert hit_rv.empty_socket_count == 1
    assert hit_rv.filled_socket_count == 1
    assert hit_rv.socketed_rune_names == ["Perfect Iron Rune"]
    assert hit_rv.socketed_gem_details[0]["name"] == "Coiling Bolts"

    class _ObjValuer:
        def value_runes(self, league: str, names: list[str]) -> float:
            assert league == "Standard"
            return 200.0

    # Quarantined path still populates v2 fields; net_price floors at 0.0 when 0.8*val > listed
    hit_obj = FloorScorer(models_dir=tmp_path / "b", rune_valuer=_ObjValuer()).score(
        "inv", cand, 100.0, "100 exalted", "ok", cfg_base, dataset, league="Standard"
    )
    assert hit_obj.socketed_value_exalt == pytest.approx(200.0)
    assert hit_obj.net_price_exalt == pytest.approx(0.0)
    hit_q = scorer_b.score("inv", cand, None, "unpriced", "missing_price", cfg_prefs, dataset, rune_valuer=rv_fn)
    assert hit_q.tier == 0
    assert hit_q.socketed_value_exalt == pytest.approx(50.0)
    assert hit_q.meets_desired_mins is False

    # use_net_rune_price trains on net_price_exalt (half price in dataset)
    ds_net = _build_dataset(80, seed=11, include_net_price=True)
    d_gross, b_gross = train_quantile_model("gross", ds_net, models_dir=tmp_path / "g", use_net_rune_price=False, now=NOW)
    d_net, b_net = train_quantile_model("net", ds_net, models_dir=tmp_path / "n", use_net_rune_price=True, now=NOW)
    assert d_gross.mode == "dual" and d_net.mode == "dual"
    assert b_gross is not None and b_net is not None
    assert math.exp(b_net["global_q50"]) == pytest.approx(0.5 * math.exp(b_gross["global_q50"]), rel=0.05)

    # focus_training_on_desired executes cleanly and stores top_drivers in bundle
    d_foc, b_foc = train_quantile_model(
        "foc", dataset, models_dir=tmp_path / "f", desired_prefs=prefs, focus_training_on_desired=True, now=NOW
    )
    assert d_foc.mode == "dual" and b_foc is not None
    assert "top_drivers" in b_foc and len(b_foc["top_drivers"]) <= 5

    # FloorScorer.train forwards desired_prefs, focus_training_on_desired, use_net_rune_price
    cfg_fwd = cfg_prefs.model_copy(update={"focus_training_on_desired": True, "use_net_rune_price": True})
    diag_fwd = FloorScorer(models_dir=tmp_path / "fwd").train("fwd", ds_net, cfg_fwd)
    assert diag_fwd.mode == "dual" and "top_drivers" in diag_fwd.feature_schema["diagnostics_extra"]


def test_auto_watchlist_thresholds_urls_and_min_samples() -> None:
    small = _build_dataset(199, seed=3)
    cfg = WatchlistConfig(
        desired_prefs=[
            DesiredPref(target="explicit.stat_cast_speed", min_value=20.0, weight=2.0),
            DesiredPref(target="es", min_value=200.0, weight=1.0),
            DesiredPref(target="empty_socket_count", min_value=1.0, weight=1.0),
        ]
    )
    assert generate_suggestions(
        "Conquerors of Wraeclast", "unique:liminal coil", "Liminal Coil", "src_1", cfg,
        "https://www.pathofexile.com/trade2/search/poe2/Conquerors%20of%20Wraeclast/abc", small, None
    ) == []

    big = _build_dataset(220, seed=3)
    buckets = [
        {"bucket_key": f"skill20|sock{i % 3}|corr{i % 2}|enc:none", "sample_count": 50 + i * 5, "p20_exalt": 300.0 + i * 50, "p50_exalt": 450.0 + i * 50, "oof_sigma": 0.25}
        for i in range(6)
    ]
    buckets.append({"bucket_key": "skill19|sock0|corr0|enc:none", "sample_count": 20, "p20_exalt": 100.0, "p50_exalt": 150.0, "oof_sigma": 0.3})
    diag = ModelDiagnostics(
        sample_count=220,
        mode="dual",
        oof_sigma=0.20,
        feature_schema={
            "diagnostics_extra": {
                "oof_sigma": 0.20,
                "buckets": buckets,
                "top_drivers": [{"target": "explicit.stat_cast_speed", "label": "#% increased Cast Speed", "weight": 0.85}],
            }
        },
        trained_at=_iso_hours_ago(0.0),
    )
    orig_t1 = cfg.tiers.t1_discount_pct
    sugs = generate_suggestions(
        "Conquerors of Wraeclast", "unique:liminal coil", "Liminal Coil", "src_1", cfg,
        "https://www.pathofexile.com/trade2/search/poe2/Conquerors%20of%20Wraeclast/abc", big, diag,
    )
    # 1 pool + max 5 qualifying buckets (drops sample_count=20)
    assert len(sugs) == 6
    assert cfg.tiers.t1_discount_pct == orig_t1  # non-destructive

    pool_s = sugs[0]
    assert pool_s.bucket_key == "__pool__"
    assert pool_s.suggestion_key == "conquerors of wraeclast|unique:liminal coil|__pool__"
    assert pool_s.suggested_tiers["t1_discount_pct"] == pytest.approx(0.24, abs=1e-3)  # 0.12 + 0.6*0.20
    assert pool_s.suggested_tiers["t2_discount_pct"] == pytest.approx(0.40, abs=1e-3)  # 0.20 + 1.0*0.20
    assert pool_s.suggested_tiers["t3_discount_pct"] == pytest.approx(0.60, abs=1e-3)  # 0.32 + 1.4*0.20
    assert pool_s.suggested_min_savings_exalt == pytest.approx(max(10.0, round(0.15 * pool_s.p20_exalt, 1)))
    assert pool_s.top_drivers == [{"target": "explicit.stat_cast_speed", "label": "#% increased Cast Speed", "weight": 0.85}]
    assert pool_s.diff_summary["t1_discount_pct"] == {"old": orig_t1, "new": pool_s.suggested_tiers["t1_discount_pct"]}
    assert "min_savings_exalt" in pool_s.diff_summary

    assert pool_s.trade_url is not None
    q_pool = _decode_trade_url(pool_s.trade_url)
    assert q_pool["status"] == {"option": "securable"}
    assert q_pool["name"] == "Liminal Coil"
    assert q_pool["type"] == "Twisted Wand"
    assert q_pool["filters"]["trade_filters"]["filters"]["price"] == {"option": "exalted", "max": round(pool_s.p20_exalt * 1.05)}
    assert q_pool["stats"][0]["filters"] == [{"id": "explicit.stat_cast_speed", "value": {"min": 20}, "disabled": False}]
    assert q_pool["filters"]["equipment_filters"]["filters"]["es"] == {"min": 200}
    assert q_pool["filters"]["equipment_filters"]["filters"]["empty_augment_sockets"] == {"min": 1}

    # Verify bucket suggestion encodes corrupted & total_augment_sockets
    b_s = sugs[1]
    assert b_s.bucket_key == "skill20|sock2|corr1|enc:none"
    q_b = _decode_trade_url(b_s.trade_url or "")
    assert q_b["filters"]["misc_filters"]["filters"]["corrupted"] == {"option": "true"}
    assert q_b["filters"]["equipment_filters"]["filters"]["total_augment_sockets"] == {"min": 2, "max": 2}
