"""Unit tests for P0 DB maintenance, rune price persistence, and FX drift sync."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.common import _get_active_cache, _renormalize_stored_listings, _schedule_fx_refresh
from app.api.fx_sync import compute_listing_rune_prices, compute_max_fx_drift, handle_fx_update
from app.db.database import _LISTING_V2_COLUMNS, init_db
from app.db.maintenance import (
    backup_sqlite_db,
    gc_orphan_model_artifacts,
    needs_schema_migration,
    prune_model_snapshots,
)
from app.db.repository import Repository
from app.features.corruption import pool_model_key
from app.main import create_app
from app.ml.hierarchy import model_artifact_path
from app.schemas import (
    AlertTestResponse,
    ExtractedItem,
    FXSnapshot,
    ModelDiagnostics,
    ScoredHit,
    WatchlistConfig,
)

LEAGUE = "Conquerors of Wraeclast"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class FakeFX:
    def __init__(self, rates: dict[str, float], stale: bool = False) -> None:
        self.league = LEAGUE
        self.rates = dict(rates)
        self.stale = stale
        self.ttl_hours = 4.0
        self.next_rates: dict[str, float] | None = None
        self.next_stale: bool = False

    def is_stale(self, league: str | None = None) -> bool:
        return self.stale

    def get_snapshot(self, league: str | None = None) -> FXSnapshot:
        return FXSnapshot(
            league=league or self.league,
            fetched_at=_now_iso(),
            stale=self.stale,
            provider="fake",
            rates=dict(self.rates),
        )

    async def refresh_if_stale(self, league: str | None = None, force: bool = False) -> FXSnapshot:
        if self.next_rates is not None:
            self.rates = dict(self.next_rates)
            self.next_rates = None
        self.stale = self.next_stale
        return self.get_snapshot(league)

    def normalize(
        self, league: str, amount: float | None, currency: str | None
    ) -> tuple[float | None, str]:
        if amount is None or not currency:
            return (None, "missing_price")
        cur = currency.strip().lower()
        rate = self.rates.get(cur)
        if rate is None:
            return (None, "quarantined")
        return (round(float(amount) * float(rate), 4), "ok")


class FakeRuneValuerObj:
    def __init__(self, prices: dict[str, float]) -> None:
        self.prices = {k.lower(): v for k, v in prices.items()}

    def value_runes(self, league: str, rune_names: list[str]) -> float | None:
        vals = [self.prices[n.lower()] for n in rune_names if n.lower() in self.prices]
        return round(sum(vals), 4) if vals else None


class FakeExtractor:
    def extract(self, entry: dict[str, Any], now: datetime | None = None) -> ExtractedItem:
        listing = entry.get("listing") or {}
        price = listing.get("price") or {}
        item = entry.get("item") or {}
        runes = item.get("socketed_rune_names") or []
        return ExtractedItem(
            listing_id=str(entry.get("id") or ""),
            item_name=str(item.get("name") or "Alpha's Howl"),
            base_type=str(item.get("baseType") or "Sinner Tricorne"),
            rarity=str(item.get("rarity") or "unique").lower(),
            indexed_at=str(listing.get("indexed") or _now_iso()),
            age_hours=1.0,
            price_amount=price.get("amount"),
            price_currency=price.get("currency"),
            has_buyout_fee=bool(listing.get("fee", 1)),
            socketed_rune_names=list(runes),
        )


class FakeScorer:
    def __init__(self, models_dir: Path) -> None:
        self.models_dir = models_dir
        self.train_calls: list[tuple[str, str, int]] = []
        self.evicted: list[str] = []

    def evict(self, search_id: str) -> None:
        self.evicted.append(search_id)

    def train(
        self,
        search_id: str,
        listings: list[dict[str, Any]],
        config: WatchlistConfig,
        instant_buyout_only: bool = True,
        model_key: str | None = None,
    ) -> ModelDiagnostics:
        key = model_key or search_id
        self.train_calls.append((search_id, key, len(listings)))
        artifact = model_artifact_path(self.models_dir, key)
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_bytes(b"pkl")
        return ModelDiagnostics(
            sample_count=len(listings),
            mode="dual" if len(listings) >= 20 else "pareto_only",
            cv_pinball_loss=0.1,
            cv_mdape=0.12,
            artifact_path=str(artifact),
            trained_at=_now_iso(),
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
        league: str = "",
    ) -> ScoredHit:
        return ScoredHit(
            listing_id=extracted.listing_id,
            search_id=search_id,
            item_name=extracted.item_name,
            base_type=extracted.base_type,
            listed_raw=listed_raw,
            listed_exalt=listed_exalt,
            effective_floor_exalt=200.0,
            tier=0,
            mode="dual",
            bucket_key="skill0|sock0|corr0|enc:none",
            received_at=_now_iso(),
            fx_status=fx_status,
            socketed_rune_names=list(extracted.socketed_rune_names),
            socketed_value_exalt=extracted.socketed_value_exalt,
            net_price_exalt=extracted.net_price_exalt,
        )


class FakeAlerts:
    def __init__(self) -> None:
        self._muted = False

    async def dispatch(self, hit: ScoredHit, search_url: str | None = None) -> bool:
        return True

    async def test_alert(self, tier: int) -> AlertTestResponse:
        return AlertTestResponse(dispatched=True, sound="t1")

    def set_muted(self, muted: bool) -> None:
        self._muted = muted

    def is_muted(self) -> bool:
        return self._muted


def _raw_item(
    lid: str,
    amount: float | None = 1.0,
    currency: str | None = "divine",
    name: str = "Alpha's Howl",
    runes: list[str] | None = None,
) -> dict[str, Any]:
    price = {"amount": amount, "currency": currency} if amount is not None else None
    return {
        "id": lid,
        "listing": {"indexed": _now_iso(), "price": price, "fee": 1},
        "item": {
            "name": name,
            "baseType": "Sinner Tricorne",
            "rarity": "unique",
            "socketed_rune_names": runes or [],
        },
    }


def _fetch_listing_prices(db_path: Path, search_id: str, listing_id: str) -> tuple[Any, Any, Any]:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT price_exalt, socketed_value_exalt, net_price_exalt "
            "FROM listings WHERE search_id = ? AND listing_id = ?",
            (search_id, listing_id),
        ).fetchone()
        assert row is not None
        return row
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. compute_listing_rune_prices & DB persistence across all ingest endpoints
# ---------------------------------------------------------------------------


def test_compute_listing_rune_prices_variants() -> None:
    obj_val = FakeRuneValuerObj({"Iron Rune": 25.0, "Soul Core": 50.0})
    call_val = lambda lg, names: sum({"iron rune": 10.0}.get(n.lower(), 0.0) for n in names) or None

    ext = ExtractedItem(
        listing_id="x1", item_name="A", base_type="B", rarity="unique",
        indexed_at=_now_iso(), age_hours=0.0, socketed_rune_names=["Iron Rune", "Soul Core"],
    )
    assert compute_listing_rune_prices(obj_val, LEAGUE, ext, 100.0) == (75.0, 40.0)
    assert compute_listing_rune_prices(obj_val, LEAGUE, ext, 50.0) == (75.0, 0.0)
    assert compute_listing_rune_prices(obj_val, LEAGUE, ext, None) == (None, None)
    assert compute_listing_rune_prices(call_val, LEAGUE, {"socketed_rune_names": ["Iron Rune"]}, 30.0) == (10.0, 22.0)
    assert compute_listing_rune_prices(obj_val, LEAGUE, {"socketed_rune_names": []}, 30.0) == (0.0, 30.0)
    assert compute_listing_rune_prices(obj_val, LEAGUE, {"socketed_rune_names": ["Unknown Rune"]}, 30.0) == (None, 30.0)


def test_rune_prices_persist_across_bootstrap_live_passive_import_retrain(tmp_path: Path) -> None:
    db_path = tmp_path / "fw.db"
    models_dir = tmp_path / "models"
    fx = FakeFX({"exalted": 1.0, "divine": 100.0, "chaos": 10.0})
    scorer = FakeScorer(models_dir)
    app = create_app(
        db_path=db_path, models_dir=models_dir, fx_service=fx,
        alert_dispatcher=FakeAlerts(), extractor=FakeExtractor(),
        scorer=scorer, enable_startup_fx_refresh=False,
    )
    with TestClient(app) as client:
        valuer = FakeRuneValuerObj({"Iron Rune": 25.0})
        app.state.rune_valuer = valuer

        # Bootstrap (with rune, without rune, unpriced)
        r = client.post("/api/watchlists/bootstrap", json={
            "search_id": "s1", "label": "Alpha", "league": LEAGUE,
            "search_url": "https://www.pathofexile.com/trade2/search/poe2/s1",
            "items": [
                _raw_item("b_rune", 1.0, "divine", runes=["Iron Rune"]),
                _raw_item("b_plain", 50.0, "exalted"),
                _raw_item("b_none", None, None, runes=["Iron Rune"]),
            ],
        })
        assert r.status_code == 200
        assert _fetch_listing_prices(db_path, "s1", "b_rune") == (100.0, 25.0, 80.0)
        assert _fetch_listing_prices(db_path, "s1", "b_plain") == (50.0, 0.0, 50.0)
        assert _fetch_listing_prices(db_path, "s1", "b_none") == (None, None, None)

        # Live hit (DB + active_cache)
        r_live = client.post("/api/watchlists/s1/live-hit", json={
            "league": LEAGUE, "search_url": "https://www.pathofexile.com/trade2/search/poe2/s1",
            "source": "live", "items": [_raw_item("l_rune", 2.0, "divine", runes=["Iron Rune"])],
        })
        assert r_live.status_code == 200
        assert _fetch_listing_prices(db_path, "s1", "l_rune") == (200.0, 25.0, 180.0)
        cached_live = _get_active_cache(app)["s1"]["l_rune"]
        assert cached_live["socketed_value_exalt"] == 25.0
        assert cached_live["net_price_exalt"] == 180.0

        # Passive ingest (DB + active_cache)
        r_pas = client.post("/api/listings/passive-ingest", json={
            "search_id": "s1", "league": LEAGUE,
            "search_url": "https://www.pathofexile.com/trade2/search/poe2/s1",
            "items": [_raw_item("p_rune", 1.5, "divine", runes=["Iron Rune"])],
        })
        assert r_pas.status_code == 200
        assert _fetch_listing_prices(db_path, "s1", "p_rune") == (150.0, 25.0, 130.0)
        cached_pas = _get_active_cache(app)["s1"]["p_rune"]
        assert cached_pas["socketed_value_exalt"] == 25.0
        assert cached_pas["net_price_exalt"] == 130.0

        # Import listings (DB)
        r_imp = client.post("/api/listings/import", json={
            "search_id": "s1", "league": LEAGUE, "format": "raw_fetch",
            "raw_items": [_raw_item("i_rune", 10.0, "chaos", runes=["Iron Rune"])],
        })
        assert r_imp.status_code == 200
        assert _fetch_listing_prices(db_path, "s1", "i_rune") == (100.0, 25.0, 80.0)

        # Retrain updates stored prices when FX + rune value shift
        fx.rates["divine"] = 120.0
        valuer.prices["iron rune"] = 50.0
        r_ret = client.post("/api/watchlists/s1/retrain")
        assert r_ret.status_code == 200
        assert _fetch_listing_prices(db_path, "s1", "b_rune") == (120.0, 50.0, 80.0)
        assert _fetch_listing_prices(db_path, "s1", "l_rune") == (240.0, 50.0, 200.0)


def test_update_listing_fx_prices_backward_compat_and_renorm_preserves_sock(tmp_path: Path) -> None:
    db_path = tmp_path / "compat.db"
    repo = Repository(db_path)
    repo.upsert_watchlist("s1", "Test", LEAGUE, "https://example.com")
    repo.upsert_listings("s1", [
        {
            "listing_id": "a", "league": LEAGUE, "price_amount": 1.0, "price_currency": "divine",
            "price_exalt": 100.0, "fx_status": "ok", "socketed_value_exalt": 20.0, "net_price_exalt": 84.0,
            "features": {"socketed_rune_names": ["Iron Rune"]},
        },
        {
            "listing_id": "b", "league": LEAGUE, "price_amount": 1.0, "price_currency": "divine",
            "price_exalt": 100.0, "fx_status": "ok", "socketed_value_exalt": 0.0, "net_price_exalt": 100.0,
            "features": {"socketed_rune_names": []},
        },
    ])
    # 3-tuple backward compat
    assert repo.update_listing_fx_prices("s1", [(110.0, "ok", "b")]) == 1
    assert _fetch_listing_prices(db_path, "s1", "b") == (110.0, 0.0, 100.0)
    # 5-tuple update
    assert repo.update_listing_fx_prices("s1", [(150.0, "ok", 25.0, 130.0, "a")]) == 1
    assert _fetch_listing_prices(db_path, "s1", "a") == (150.0, 25.0, 130.0)
    # _renormalize_stored_listings with rune_valuer=None preserves existing DB socketed_value_exalt
    fx = FakeFX({"exalted": 1.0, "divine": 200.0})
    _renormalize_stored_listings(repo, fx, "s1", LEAGUE, rune_valuer=None)
    assert _fetch_listing_prices(db_path, "s1", "a") == (200.0, 25.0, 180.0)
    assert _fetch_listing_prices(db_path, "s1", "b") == (200.0, 0.0, 200.0)
    repo.close()


# ---------------------------------------------------------------------------
# 2. FX drift calculation & handle_fx_update (renorm, debounced retrain, stale)
# ---------------------------------------------------------------------------


def test_compute_max_fx_drift() -> None:
    old = {"exalted": 1.0, "divine": 100.0, "chaos": 10.0, "custom_junk": 5.0}
    new = {"exalted": 1.0, "divine": 108.0, "chaos": 10.2, "custom_junk": 999.0}
    assert abs(compute_max_fx_drift(old, new) - 0.08) < 1e-9
    assert compute_max_fx_drift({}, new) == 0.0
    assert compute_max_fx_drift({"divine": 0.0}, {"divine": 10.0}) == 0.0


def test_fx_drift_renorm_retrain_debounce_and_stale_guard(tmp_path: Path) -> None:
    db_path = tmp_path / "fx.db"
    models_dir = tmp_path / "models"
    fx = FakeFX({"exalted": 1.0, "divine": 100.0, "chaos": 10.0})
    scorer = FakeScorer(models_dir)
    app = create_app(
        db_path=db_path, models_dir=models_dir, fx_service=fx,
        alert_dispatcher=FakeAlerts(), extractor=FakeExtractor(),
        scorer=scorer, enable_startup_fx_refresh=False,
    )
    with TestClient(app) as client:
        app.state.rune_valuer = FakeRuneValuerObj({"Iron Rune": 20.0})
        items_a = [_raw_item(f"id_{i}", 1.0, "divine", runes=["Iron Rune"]) for i in range(12)]
        items_b = [_raw_item(f"id_{i}", 1.0, "divine", runes=["Iron Rune"]) for i in range(12, 24)]
        client.post("/api/watchlists/bootstrap", json={
            "search_id": "s_a", "label": "Alpha A", "league": LEAGUE,
            "search_url": "https://www.pathofexile.com/trade2/search/poe2/s_a", "items": items_a,
        })
        client.post("/api/watchlists/bootstrap", json={
            "search_id": "s_b", "label": "Alpha B", "league": LEAGUE,
            "search_url": "https://www.pathofexile.com/trade2/search/poe2/s_b", "items": items_b,
        })
        scorer.train_calls.clear()

        async def _scenario() -> None:
            sse_q = app.state.sse_bus.subscribe()
            try:
                # 1. Small drift (<5%) -> no-op
                fx.rates["divine"] = 103.0
                res1 = await handle_fx_update(app, LEAGUE, {"divine": 100.0}, {"divine": 103.0})
                assert res1["renormalized"] == 0 and res1["retrain_scheduled"] == 0

                # 2. Stale (offline) guard -> no-op even with huge drift
                fx.rates["divine"] = 150.0
                res_stale = await handle_fx_update(app, LEAGUE, {"divine": 100.0}, {"divine": 150.0}, stale=True)
                assert res_stale["renormalized"] == 0 and res_stale["retrain_scheduled"] == 0

                # 3. 6% drift -> re-norm + cache invalidate, NO retrain
                fx.rates["divine"] = 106.0
                assert "s_a" in _get_active_cache(app)
                res2 = await handle_fx_update(app, LEAGUE, {"divine": 100.0}, {"divine": 106.0})
                assert res2["renormalized"] == 24 and res2["retrain_scheduled"] == 0
                assert "s_a" not in _get_active_cache(app) and "s_b" not in _get_active_cache(app)
                assert _fetch_listing_prices(db_path, "s_a", "id_0") == (106.0, 20.0, 90.0)

                # 4. 15% drift -> re-norm + deduplicated pool retrain (1 call for both siblings)
                fx.rates["divine"] = 115.0
                res3 = await handle_fx_update(app, LEAGUE, {"divine": 100.0}, {"divine": 115.0})
                assert res3["retrain_scheduled"] == 1
                pending = list(app.state.bg_tasks)
                if pending:
                    await asyncio.gather(*pending)
                assert len(scorer.train_calls) == 1
                assert scorer.train_calls[0][2] == 24
                assert _fetch_listing_prices(db_path, "s_b", "id_23") == (115.0, 20.0, 99.0)
                assert "s_a" in _get_active_cache(app) and "s_b" in _get_active_cache(app)
                events = []
                while not sse_q.empty():
                    events.append(sse_q.get_nowait()["event"])
                assert "bootstrap_done" in events

                # 5. Immediate second 15% drift -> debounced (retrain_scheduled == 0)
                fx.rates["divine"] = 135.0
                res4 = await handle_fx_update(app, LEAGUE, {"divine": 115.0}, {"divine": 135.0})
                assert res4["renormalized"] == 24 and res4["retrain_scheduled"] == 0
            finally:
                app.state.sse_bus.unsubscribe(sse_q)

        asyncio.run(_scenario())

        # Verify POST /api/fx/refresh also triggers handle_fx_update
        fx.next_rates = {"exalted": 1.0, "divine": 150.0, "chaos": 10.0}
        fx.next_stale = False
        r_fx = client.post("/api/fx/refresh", json={"league": LEAGUE})
        assert r_fx.status_code == 200
        assert _fetch_listing_prices(db_path, "s_a", "id_0") == (150.0, 20.0, 134.0)


def test_schedule_fx_refresh_captures_old_rates(tmp_path: Path) -> None:
    db_path = tmp_path / "sched.db"
    models_dir = tmp_path / "models"
    fx = FakeFX({"exalted": 1.0, "divine": 100.0}, stale=True)
    scorer = FakeScorer(models_dir)
    app = create_app(
        db_path=db_path, models_dir=models_dir, fx_service=fx,
        alert_dispatcher=FakeAlerts(), extractor=FakeExtractor(),
        scorer=scorer, enable_startup_fx_refresh=False,
    )
    with TestClient(app) as client:
        client.post("/api/watchlists/bootstrap", json={
            "search_id": "s1", "label": "Alpha", "league": LEAGUE,
            "search_url": "https://www.pathofexile.com/trade2/search/poe2/s1",
            "items": [_raw_item("x1", 1.0, "divine")],
        })
        fx.next_rates = {"exalted": 1.0, "divine": 108.0}
        fx.next_stale = False

        async def _run() -> None:
            _schedule_fx_refresh(app, fx, LEAGUE)
            pending = list(app.state.bg_tasks)
            if pending:
                await asyncio.gather(*pending)

        asyncio.run(_run())
        assert _fetch_listing_prices(db_path, "s1", "x1")[0] == 108.0


# ---------------------------------------------------------------------------
# 3. Pre-migration backup rotation, snapshot pruning & orphan .pkl GC
# ---------------------------------------------------------------------------


def test_pre_migration_backup_and_rotation(tmp_path: Path) -> None:
    # Brand new DB -> no backup created
    new_db = tmp_path / "brand_new.db"
    init_db(new_db)
    assert not (tmp_path / "backups").exists()

    # Already migrated DB -> no backup created on re-init
    init_db(new_db)
    assert not (tmp_path / "backups").exists()

    # Legacy DB missing V2 columns -> backup created before migration
    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute(
        "CREATE TABLE watchlists (search_id TEXT PRIMARY KEY, label TEXT, league TEXT, "
        "search_url TEXT, instant_buyout_only INTEGER, config_json TEXT, created_at TEXT, "
        "last_bootstrapped_at TEXT, listing_count INTEGER)"
    )
    conn.execute(
        "CREATE TABLE listings (listing_id TEXT, search_id TEXT, indexed_at TEXT, first_seen_at TEXT, "
        "last_seen_at TEXT, gone_at TEXT, estimated_sold INTEGER, price_amount REAL, price_currency TEXT, "
        "price_exalt REAL, fx_status TEXT, has_buyout_fee INTEGER, source TEXT, features_json TEXT, "
        "raw_json TEXT, PRIMARY KEY (search_id, listing_id))"
    )
    assert needs_schema_migration(conn, listing_v2_columns=_LISTING_V2_COLUMNS) is True
    conn.commit()
    conn.close()

    init_db(legacy_db)
    backups = sorted((tmp_path / "backups").glob("legacy_*.db"))
    assert len(backups) == 1
    # Backup retains pre-migration columns (no socketed_value_exalt)
    bconn = sqlite3.connect(str(backups[0]))
    bcols = {r[1] for r in bconn.execute("PRAGMA table_info(listings)").fetchall()}
    bconn.close()
    assert "socketed_value_exalt" not in bcols
    # Live DB is migrated
    mconn = sqlite3.connect(str(legacy_db))
    mcols = {r[1] for r in mconn.execute("PRAGMA table_info(listings)").fetchall()}
    assert needs_schema_migration(mconn, listing_v2_columns=_LISTING_V2_COLUMNS) is False
    mconn.close()
    assert "socketed_value_exalt" in mcols and "net_price_exalt" in mcols

    # Rotation keeps only newest 3 backups
    for _ in range(4):
        backup_sqlite_db(legacy_db, keep_last=3)
    assert len(list((tmp_path / "backups").glob("legacy_*.db"))) == 3


def test_snapshot_pruning_orphan_gc_delete_and_maintenance_endpoint(tmp_path: Path) -> None:
    db_path = tmp_path / "gc.db"
    models_dir = tmp_path / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    scorer = FakeScorer(models_dir)
    app = create_app(
        db_path=db_path, models_dir=models_dir, fx_service=FakeFX({"exalted": 1.0, "divine": 100.0}),
        alert_dispatcher=FakeAlerts(), extractor=FakeExtractor(),
        scorer=scorer, enable_startup_fx_refresh=False,
    )
    # Create an orphan .pkl before startup -> startup GC removes it
    startup_orphan = models_dir / "startup_orphan.pkl"
    startup_orphan.write_bytes(b"old")

    with TestClient(app) as client:
        assert not startup_orphan.exists()

        repo: Repository = app.state.repo
        repo.upsert_watchlist("w1", "W1", LEAGUE, "https://example.com/1", item_group="unique:alpha's howl")
        repo.upsert_watchlist("w2", "W2", LEAGUE, "https://example.com/2")

        snap_art = models_dir / "referenced_extra.pkl"
        snap_art.write_bytes(b"keep")
        pool_art = model_artifact_path(models_dir, pool_model_key(LEAGUE, "unique:alpha's howl", "w1"))
        pool_art.write_bytes(b"keep")
        direct_w2 = model_artifact_path(models_dir, "w2")
        direct_w2.write_bytes(b"keep")

        for i in range(8):
            repo.save_model_snapshot("w1", ModelDiagnostics(
                sample_count=i + 1, mode="pareto_only",
                artifact_path=str(snap_art) if i == 7 else None, trained_at=_now_iso(),
            ))
        repo.save_model_snapshot("w2", ModelDiagnostics(
            sample_count=5, mode="pareto_only", artifact_path=str(direct_w2), trained_at=_now_iso(),
        ))

        conn = sqlite3.connect(str(db_path))
        w1_cnt = conn.execute("SELECT COUNT(*) FROM model_snapshots WHERE search_id='w1'").fetchone()[0]
        assert w1_cnt == 5
        conn.close()

        # Orphan removed by POST /api/maintenance/prune
        orphan2 = models_dir / "stale_junk.pkl"
        orphan2.write_bytes(b"junk")
        # Inject an extra snapshot directly via SQL so prune_maintenance has work to report
        conn = sqlite3.connect(str(db_path))
        for _ in range(2):
            conn.execute(
                "INSERT INTO model_snapshots (search_id, trained_at, sample_count, mode, feature_schema_json) "
                "VALUES ('w1', ?, 10, 'pareto_only', '{}')",
                (_now_iso(),),
            )
        conn.commit()
        conn.close()

        r_prune = client.post("/api/maintenance/prune")
        assert r_prune.status_code == 200
        body = r_prune.json()
        assert body["snapshots_pruned"] == 2
        assert body["artifacts_removed"] == 1
        assert not orphan2.exists()
        assert snap_art.exists() and pool_art.exists() and direct_w2.exists()

        # DELETE /api/watchlists/w2 triggers orphan artifact GC for w2's .pkl
        r_del = client.delete("/api/watchlists/w2")
        assert r_del.status_code == 200
        assert not direct_w2.exists()
        assert "w2" in scorer.evicted
        assert pool_art.exists()


def test_direct_prune_and_gc_helpers(tmp_path: Path) -> None:
    db_path = tmp_path / "direct.db"
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    init_db(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO watchlists (search_id, label, league, search_url, config_json, created_at) "
        "VALUES ('a', 'A', ?, 'https://e', '{}', ?)",
        (LEAGUE, _now_iso()),
    )
    for i in range(7):
        conn.execute(
            "INSERT INTO model_snapshots (search_id, trained_at, sample_count, mode, feature_schema_json) "
            "VALUES ('a', ?, ?, 'pareto_only', '{}')",
            (_now_iso(), i),
        )
    conn.commit()
    assert prune_model_snapshots(conn, keep_per_watchlist=5) == 2
    keep_pkl = model_artifact_path(models_dir, "a")
    keep_pkl.write_bytes(b"ok")
    drop_pkl = models_dir / "ghost.pkl"
    drop_pkl.write_bytes(b"gone")
    assert gc_orphan_model_artifacts(conn, models_dir) == 1
    assert keep_pkl.exists() and not drop_pkl.exists()
    conn.close()
