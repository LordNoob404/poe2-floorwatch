"""Tests for P1 #14b (Focus Mode), P1 #13 (Confidence Score), and P2 #16 (Floor Attribution)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from app.db.repository import Repository
from app.features.percentiles import compute_roll_percentiles
from app.ml.attribution import compute_floor_attribution
from app.ml.confidence import compute_bucket_confidence, compute_hit_confidence
from app.ml.pareto import find_pareto_floor
from app.ml.scorer import FloorScorer
from app.schemas import DesiredPref, ExtractedItem, WatchlistConfig, WatchlistConfigPatch

SPELL_STAT = "explicit.stat_2412053423"
ES_STAT = "explicit.stat_4015621042"
LIGHT_STAT = "explicit.stat_1263695895"


def _make_item(
    listing_id: str,
    spell_dmg: float,
    es: float,
    light: float = 20.0,
    corrupted: bool = False,
    price_exalt: float = 100.0,
    account: str | None = None,
) -> tuple[ExtractedItem, dict[str, Any]]:
    ext = ExtractedItem(
        listing_id=listing_id,
        item_name="Threaded Light",
        base_type="Woven Focus",
        rarity="unique",
        indexed_at="2026-12-26T12:00:00Z",
        age_hours=1.0,
        price_amount=price_exalt,
        price_currency="exalted",
        has_buyout_fee=True,
        identified=True,
        corrupted=corrupted,
        socket_count=1,
        quality=20,
        ilvl=80,
        granted_skill_level=0,
        mod_values={SPELL_STAT: spell_dmg, ES_STAT: es, LIGHT_STAT: light},
        mod_bounds={SPELL_STAT: (8.0, 12.0), ES_STAT: (50.0, 70.0), LIGHT_STAT: (20.0, 20.0)},
        mod_labels={
            SPELL_STAT: "#% increased Spell Damage per 10 Spirit",
            ES_STAT: "#% increased Energy Shield",
            LIGHT_STAT: "#% increased Light Radius",
        },
        explicit_stat_hashes=[SPELL_STAT, ES_STAT, LIGHT_STAT],
        account_name=account or f"seller_{listing_id}",
        fee_gold=2000,
    )
    row = {
        "listing_id": listing_id,
        "indexed_at": ext.indexed_at,
        "price_amount": price_exalt,
        "price_currency": "exalted",
        "price_exalt": price_exalt,
        "fx_status": "ok",
        "has_buyout_fee": True,
        "features": ext.model_dump(),
    }
    return ext, row


def test_focus_mode_restricts_pareto_and_roll_percentile_to_pinned_stat() -> None:
    # Candidate has max spell dmg (12) but terrible ES (50).
    cand, _ = _make_item("cand", spell_dmg=12.0, es=50.0, price_exalt=30.0)
    # Market comparables have spell dmg 12 at 200-220 ex, but with LOWER ES (45) so normal Pareto wouldn't match them!
    comps = [
        _make_item("c1", spell_dmg=12.0, es=40.0, price_exalt=200.0)[1],
        _make_item("c2", spell_dmg=12.0, es=42.0, price_exalt=210.0)[1],
        _make_item("c3", spell_dmg=12.0, es=44.0, price_exalt=220.0)[1],
    ]

    normal_res = find_pareto_floor(cand, comps)
    # In normal mode, comps have lower ES (40-44 < 50), so none strictly dominate cand!
    assert normal_res["pareto_floor_exalt"] is None

    focus_res = find_pareto_floor(cand, comps, focus_targets={SPELL_STAT})
    # In Focus Mode, ES is ignored and all 3 comps match spell_dmg >= 12 -> floor = 200 ex!
    assert focus_res["pareto_floor_exalt"] == pytest.approx(200.0)
    assert len(focus_res["comparable_ids"]) == 3

    # Roll percentiles: normal mode averages max spell (top 20%) with min ES (top 100%);
    # Focus Mode computes top_pct exclusively on SPELL_STAT (12 of [8..12] -> 1/5 = 20.0%)
    # while still keeping all 3 mods visible in mod_summary!
    pct_norm, mods_norm = compute_roll_percentiles(cand, comps)
    pct_focus, mods_focus = compute_roll_percentiles(cand, comps, focus_targets={SPELL_STAT})
    assert len(mods_focus) == len(mods_norm) == 3
    assert pct_focus == pytest.approx(20.0, abs=0.5)
    assert pct_norm is not None and pct_norm > pct_focus


def test_bucket_and_hit_confidence_scoring_and_gate(tmp_path: Path) -> None:
    hi_s, hi_b = compute_bucket_confidence(sample_count=40, oof_sigma=0.18)
    lo_s, lo_b = compute_bucket_confidence(sample_count=3, oof_sigma=1.45)
    assert hi_b == "high" and hi_s >= 75.0
    assert lo_b == "low" and lo_s < 45.0

    # Sparse noisy hit gets low confidence; strong anchored hit gets high confidence.
    s_high, b_high, r_high = compute_hit_confidence(
        mode="dual",
        bundle={"buckets": [{"bucket_key": "b1", "sample_count": 35}], "oof_sigma": 0.2},
        bucket_key="b1",
        bucket_fallback=False,
        bucket_sigma=0.22,
        pareto_floor=100.0,
        model_floor=105.0,
        comp_count=6,
        pareto_soft=False,
        new_market_high_roll=False,
        active_count=40,
        fx_status="ok",
        listing_age_hours=0.5,
        identified=True,
    )
    assert b_high == "high" and s_high >= 80.0 and r_high

    s_low, b_low, r_low = compute_hit_confidence(
        mode="pareto_only",
        bundle=None,
        bucket_key="b1",
        bucket_fallback=True,
        bucket_sigma=1.4,
        pareto_floor=500.0,
        model_floor=None,
        comp_count=1,
        pareto_soft=True,
        new_market_high_roll=True,
        active_count=3,
        fx_status="ok",
        listing_age_hours=200.0,
        identified=True,
    )
    assert b_low == "low" and s_low < 45.0 and len(r_low) >= 2

    # Gate blocks alerts when min_confidence_score exceeds hit confidence.
    scorer = FloorScorer(models_dir=tmp_path / "models")
    cand, _ = _make_item("snipe", spell_dmg=12.0, es=70.0, price_exalt=10.0)
    active = [
        _make_item("a1", spell_dmg=12.0, es=70.0, price_exalt=200.0)[1],
        _make_item("a2", spell_dmg=12.0, es=70.0, price_exalt=220.0)[1],
        _make_item("a3", spell_dmg=12.0, es=70.0, price_exalt=240.0)[1],
    ]
    cfg_open = WatchlistConfig(min_confidence_score=0.0)
    hit_open = scorer.score("s1", cand, 10.0, "10 ex", "ok", cfg_open, active)
    assert hit_open.tier >= 2
    assert hit_open.confidence_score is not None

    cfg_strict = WatchlistConfig(min_confidence_score=99.0)
    hit_gated = scorer.score("s1", cand, 10.0, "10 ex", "ok", cfg_strict, active)
    assert hit_gated.tier == 0
    assert hit_gated.effective_floor_exalt == hit_open.effective_floor_exalt


def test_floor_attribution_and_repo_persistence_roundtrip(tmp_path: Path) -> None:
    scorer = FloorScorer(models_dir=tmp_path / "models")
    # Build 45 synthetic listings where higher spell_dmg sharply increases price.
    rows: list[dict[str, Any]] = []
    for i in range(45):
        sp = float(8 + (i % 5))
        es = float(50 + (i % 21))
        px = 10.0 + (sp - 8.0) * 60.0 + (es - 50.0) * 1.5
        rows.append(_make_item(f"tr_{i}", spell_dmg=sp, es=es, price_exalt=px)[1])

    cfg = WatchlistConfig(
        desired_prefs=[DesiredPref(target=SPELL_STAT, weight=3.0, label="Spell Damage per 10 Spirit")],
        focus_mode="only_desired",
    )
    diag = scorer.train("s_attr", rows, cfg)
    assert diag.mode == "dual"

    cand, _ = _make_item("cand_attr", spell_dmg=12.0, es=70.0, price_exalt=40.0)
    t0 = time.perf_counter()
    hit = scorer.score("s_attr", cand, 40.0, "40 ex", "ok", cfg, rows)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 250.0
    assert hit.focus_mode_active is True
    assert hit.confidence_score is not None and hit.confidence_band in ("high", "medium", "low")
    assert hit.floor_attribution is not None
    assert hit.floor_attribution.bucket_base_exalt > 0.0
    assert hit.floor_attribution.predicted_floor_exalt == pytest.approx(hit.model_floor_exalt, abs=0.05)

    # Persist & reload through SQLite Repository (events_repo + watchlists_repo config patch).
    repo = Repository(tmp_path / "app.db")
    repo.upsert_watchlist("s_attr", "Threaded Light", "Standard", "https://pathofexile2.com/trade/search/poe2/Standard/s_attr")
    updated = repo.update_watchlist_config(
        "s_attr", WatchlistConfigPatch(focus_mode="only_desired", min_confidence_score=55.0)
    )
    assert updated is not None
    assert updated.config.focus_mode == "only_desired"
    assert updated.config.min_confidence_score == pytest.approx(55.0)

    repo.save_live_event(hit, 40.0, "exalted", alert_dispatched=False)
    reloaded = repo.list_events(search_id="s_attr", limit=5)
    assert len(reloaded) == 1
    ev = reloaded[0]
    assert ev.focus_mode_active is True
    assert ev.confidence_score == pytest.approx(hit.confidence_score)
    assert ev.confidence_band == hit.confidence_band
    assert ev.floor_attribution is not None
    assert ev.floor_attribution.bucket_base_exalt == pytest.approx(hit.floor_attribution.bucket_base_exalt)
    repo.close()


def test_focus_only_targets_drops_default_explicit_mods_keeps_vaal_and_runes_and_syncs_siblings(tmp_path: Path) -> None:
    ENCHANT_STAT = "enchant.stat_2974417149"
    rows: list[dict[str, Any]] = []
    for i in range(45):
        sp = float(8 + (i % 5))
        es = float(50 + (i % 21))
        has_enc = (i % 4 == 0)
        px = 10.0 + (sp - 8.0) * 60.0 + (45.0 if has_enc else 0.0)
        ext, row = _make_item(f"fo_{i}", spell_dmg=sp, es=es, corrupted=has_enc, price_exalt=px)
        feats = dict(row["features"])
        feats["socketed_rune_count"] = 1 if (i % 3 == 0) else 0
        feats["socketed_value_exalt"] = 25.0 if (i % 3 == 0) else 0.0
        if has_enc:
            feats["enchant_hashes"] = [ENCHANT_STAT]
            feats["mod_values"] = {**feats["mod_values"], ENCHANT_STAT: 22.0}
        row["features"] = feats
        rows.append(row)

    scorer = FloorScorer(models_dir=tmp_path / "models")
    # Single selected stat: drop ES & Light Radius, keep SPELL_STAT + Vaal enchant + runes!
    cfg1 = WatchlistConfig(focus_only_targets=[SPELL_STAT])
    diag1 = scorer.train("s_fo1", rows, cfg1)
    assert diag1.mode == "dual"
    b1 = scorer._get_bundle("s_fo1")
    assert b1 is not None
    assert SPELL_STAT in b1["stat_hashes"]
    assert ENCHANT_STAT in b1["stat_hashes"]  # Vaal enchant preserved!
    assert ES_STAT not in b1["stat_hashes"]    # Unselected default explicit dropped!
    assert LIGHT_STAT not in b1["stat_hashes"] # Unselected default explicit dropped!
    assert "socketed_rune_count" in b1["extra_feature_keys"]
    assert "socketed_value_exalt" in b1["extra_feature_keys"]

    # Multi-select: keep both SPELL_STAT and ES_STAT, drop only LIGHT_STAT.
    cfg2 = WatchlistConfig(focus_only_targets=[SPELL_STAT, ES_STAT])
    scorer.train("s_fo2", rows, cfg2)
    b2 = scorer._get_bundle("s_fo2")
    assert b2 is not None
    assert SPELL_STAT in b2["stat_hashes"] and ES_STAT in b2["stat_hashes"]
    assert LIGHT_STAT not in b2["stat_hashes"]

    # Sibling pool sync: patching focus_only_targets on one search updates sibling unique searches.
    repo = Repository(tmp_path / "sync.db")
    repo.upsert_watchlist("w1", "TL Main", "Conquerors", "https://pathofexile2.com/trade/search/poe2/Conquerors/w1", item_name="Threaded Light", item_group="unique:threaded light")
    repo.upsert_watchlist("w2", "TL Live", "Conquerors", "https://pathofexile2.com/trade/search/poe2/Conquerors/w2/live", item_name="Threaded Light", item_group="unique:threaded light")
    repo.update_watchlist_config("w1", WatchlistConfigPatch(focus_only_targets=[SPELL_STAT]))
    w2 = repo.get_watchlist("w2")
    assert w2 is not None and w2.config.focus_only_targets == [SPELL_STAT]
    repo.close()
