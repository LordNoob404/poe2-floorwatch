"""SQLite database initialization and connection helpers for poe2-floorwatch."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from app.db.maintenance import backup_sqlite_db, needs_schema_migration
from app.features.corruption import compute_item_group, is_shared_item_group

DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "data" / "floorwatch.db"
_INIT_LOCK = threading.Lock()

_LISTING_V2_COLUMNS: tuple[tuple[str, str], ...] = (
    ("lifecycle_status", "TEXT NOT NULL DEFAULT 'active'"),
    ("last_verified_at", "TEXT"),
    ("gone_verified_at", "TEXT"),
    ("sold_confidence", "REAL"),
    ("repriced_to_id", "TEXT"),
    ("socketed_value_exalt", "REAL"),
    ("net_price_exalt", "REAL"),
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS watchlists (
    search_id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    league TEXT NOT NULL,
    search_url TEXT NOT NULL,
    instant_buyout_only INTEGER NOT NULL DEFAULT 1,
    config_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_bootstrapped_at TEXT,
    listing_count INTEGER NOT NULL DEFAULT 0,
    item_name TEXT,
    item_group TEXT,
    search_query_json TEXT
);

CREATE TABLE IF NOT EXISTS fx_rates (
    league TEXT NOT NULL,
    currency_slug TEXT NOT NULL,
    exalt_value REAL NOT NULL,
    volume_exalt REAL,
    provider TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (league, currency_slug)
);

CREATE TABLE IF NOT EXISTS listings (
    listing_id TEXT NOT NULL,
    search_id TEXT NOT NULL,
    league TEXT,
    item_name TEXT,
    item_group TEXT,
    indexed_at TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    gone_at TEXT,
    estimated_sold INTEGER NOT NULL DEFAULT 0,
    price_amount REAL,
    price_currency TEXT,
    price_exalt REAL,
    fx_status TEXT NOT NULL,
    has_buyout_fee INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'bootstrap',
    features_json TEXT,
    raw_json TEXT,
    lifecycle_status TEXT NOT NULL DEFAULT 'active',
    last_verified_at TEXT,
    gone_verified_at TEXT,
    sold_confidence REAL,
    repriced_to_id TEXT,
    socketed_value_exalt REAL,
    net_price_exalt REAL,
    PRIMARY KEY (search_id, listing_id),
    FOREIGN KEY (search_id) REFERENCES watchlists(search_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_listings_search_fx
    ON listings (search_id, fx_status, has_buyout_fee);
CREATE INDEX IF NOT EXISTS idx_listings_search_gone
    ON listings (search_id, gone_at, estimated_sold);

CREATE TABLE IF NOT EXISTS model_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    search_id TEXT NOT NULL,
    trained_at TEXT NOT NULL,
    sample_count INTEGER NOT NULL,
    mode TEXT NOT NULL,
    cv_pinball_loss REAL,
    cv_mdape REAL,
    feature_schema_json TEXT NOT NULL,
    artifact_path TEXT,
    FOREIGN KEY (search_id) REFERENCES watchlists(search_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS live_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    search_id TEXT NOT NULL,
    listing_id TEXT NOT NULL,
    item_name TEXT NOT NULL,
    received_at TEXT NOT NULL,
    price_amount REAL,
    price_currency TEXT,
    listed_exalt REAL,
    pareto_floor_exalt REAL,
    model_floor_exalt REAL,
    effective_floor_exalt REAL,
    discount_pct REAL,
    abs_savings_exalt REAL,
    roll_top_pct REAL,
    tier INTEGER NOT NULL DEFAULT 0,
    alert_dispatched INTEGER NOT NULL DEFAULT 0,
    explanation_json TEXT,
    UNIQUE (search_id, listing_id, price_amount, price_currency),
    FOREIGN KEY (search_id) REFERENCES watchlists(search_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_live_events_dedup
    ON live_events (search_id, listing_id, alert_dispatched, id DESC);
CREATE INDEX IF NOT EXISTS idx_live_events_feed
    ON live_events (search_id, tier, id DESC);

CREATE TABLE IF NOT EXISTS app_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    level TEXT NOT NULL,
    scope TEXT NOT NULL,
    search_id TEXT,
    message TEXT NOT NULL,
    meta_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_app_logs_ts ON app_logs (ts DESC);

CREATE TABLE IF NOT EXISTS market_priors (
    league TEXT NOT NULL,
    source TEXT NOT NULL,
    category TEXT NOT NULL,
    item_key TEXT NOT NULL,
    primary_exalt REAL,
    volume_exalt REAL,
    listing_count INTEGER,
    trend_7d_pct REAL,
    sparkline_json TEXT,
    meta_json TEXT,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (league, source, category, item_key)
);

CREATE TABLE IF NOT EXISTS static_trade_cache (
    cache_key TEXT PRIMARY KEY,
    etag TEXT,
    payload_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS watchlist_suggestions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    suggestion_key TEXT NOT NULL UNIQUE,
    league TEXT NOT NULL,
    item_group TEXT NOT NULL,
    source_search_id TEXT,
    sample_count INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_suggestions_status
    ON watchlist_suggestions (status, updated_at DESC);

CREATE TABLE IF NOT EXISTS listing_price_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    search_id TEXT NOT NULL,
    listing_id TEXT NOT NULL,
    price_amount REAL NOT NULL,
    price_currency TEXT NOT NULL,
    price_exalt REAL,
    observed_at TEXT NOT NULL,
    source TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_price_history_lookup
    ON listing_price_history (search_id, listing_id, observed_at);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def connect(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Open a SQLite connection configured with WAL mode, foreign keys, and Row factory."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


@contextmanager
def get_connection(db_path: Path | str = DEFAULT_DB_PATH) -> Iterator[sqlite3.Connection]:
    """Yield a transactional SQLite connection and ensure it closes cleanly."""
    conn = connect(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _migrate_db(conn: sqlite3.Connection) -> None:
    """Idempotently add pooling/V2 columns, indexes, and backfill existing rows."""
    wl_cols = {r["name"] for r in conn.execute("PRAGMA table_info(watchlists)").fetchall()}
    for col_name, col_type in (("item_name", "TEXT"), ("item_group", "TEXT"), ("search_query_json", "TEXT")):
        if col_name not in wl_cols:
            conn.execute(f"ALTER TABLE watchlists ADD COLUMN {col_name} {col_type}")

    l_cols = {r["name"] for r in conn.execute("PRAGMA table_info(listings)").fetchall()}
    for col_name, col_type in (
        ("league", "TEXT"),
        ("item_name", "TEXT"),
        ("item_group", "TEXT"),
        *_LISTING_V2_COLUMNS,
    ):
        if col_name not in l_cols:
            conn.execute(f"ALTER TABLE listings ADD COLUMN {col_name} {col_type}")

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_listings_pool ON listings (league, item_group, fx_status, has_buyout_fee)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_watchlists_pool ON watchlists (league, item_group)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_app_logs_ts ON app_logs (ts DESC)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_suggestions_status ON watchlist_suggestions (status, updated_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_price_history_lookup "
        "ON listing_price_history (search_id, listing_id, observed_at)"
    )

    missing_listings = conn.execute(
        """
        SELECT l.search_id, l.listing_id, l.features_json, w.league AS wl_league
        FROM listings l
        LEFT JOIN watchlists w ON w.search_id = l.search_id
        WHERE l.league IS NULL OR l.item_group IS NULL OR l.item_name IS NULL
        """
    ).fetchall()
    if missing_listings:
        updates: list[tuple[str | None, str, str, str, str]] = []
        for r in missing_listings:
            feats: dict = {}
            if r["features_json"]:
                try:
                    parsed = json.loads(r["features_json"])
                    if isinstance(parsed, dict):
                        feats = parsed
                except (TypeError, ValueError):
                    feats = {}
            ig, disp = compute_item_group(
                feats.get("item_name"),
                feats.get("base_type"),
                feats.get("rarity"),
                bool(feats.get("identified", True)),
                r["search_id"],
            )
            updates.append((r["wl_league"], disp, ig, r["search_id"], r["listing_id"]))
        conn.executemany(
            """
            UPDATE listings
            SET league = COALESCE(league, ?),
                item_name = COALESCE(item_name, ?),
                item_group = COALESCE(item_group, ?)
            WHERE search_id = ? AND listing_id = ?
            """,
            updates,
        )

    missing_wls = conn.execute(
        "SELECT search_id FROM watchlists WHERE item_group IS NULL OR item_name IS NULL"
    ).fetchall()
    for wr in missing_wls:
        sid = wr["search_id"]
        lrows = conn.execute(
            "SELECT item_group, item_name FROM listings WHERE search_id = ? AND item_group IS NOT NULL",
            (sid,),
        ).fetchall()
        if not lrows:
            continue
        shared_counts: Counter[tuple[str, str]] = Counter()
        all_counts: Counter[tuple[str, str]] = Counter()
        for lr in lrows:
            pair = (str(lr["item_group"]), str(lr["item_name"] or ""))
            all_counts[pair] += 1
            if is_shared_item_group(pair[0]):
                shared_counts[pair] += 1
        best_group, best_name = (
            shared_counts.most_common(1)[0][0]
            if shared_counts
            else all_counts.most_common(1)[0][0]
        )
        conn.execute(
            """
            UPDATE watchlists
            SET item_group = COALESCE(item_group, ?),
                item_name = COALESCE(item_name, ?)
            WHERE search_id = ?
            """,
            (best_group, best_name, sid),
        )


def init_db(db_path: Path | str = DEFAULT_DB_PATH) -> Path:
    """Idempotently initialize the SQLite schema and WAL mode."""
    path = Path(db_path)
    with _INIT_LOCK:
        existed_nonempty = path.exists() and path.stat().st_size > 0
        with get_connection(path) as conn:
            if existed_nonempty and needs_schema_migration(
                conn, listing_v2_columns=_LISTING_V2_COLUMNS
            ):
                backup_sqlite_db(path, keep_last=3)
            conn.executescript(SCHEMA_SQL)
            _migrate_db(conn)
    return path


def optimize_db(conn: sqlite3.Connection) -> None:
    """Run SQLite PRAGMA optimize to keep query planner statistics fresh."""
    conn.execute("PRAGMA optimize;")
