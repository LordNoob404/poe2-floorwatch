"""SQLite database initialization and connection helpers for poe2-floorwatch."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "data" / "floorwatch.db"

_INIT_LOCK = threading.Lock()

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
    listing_count INTEGER NOT NULL DEFAULT 0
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


def init_db(db_path: Path | str = DEFAULT_DB_PATH) -> Path:
    """Idempotently initialize the SQLite schema and WAL mode."""
    path = Path(db_path)
    with _INIT_LOCK:
        with get_connection(path) as conn:
            conn.executescript(SCHEMA_SQL)
    return path


def optimize_db(conn: sqlite3.Connection) -> None:
    """Run SQLite PRAGMA optimize to keep query planner statistics fresh."""
    conn.execute("PRAGMA optimize;")
