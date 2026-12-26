"""SQLite backup, schema migration detection, snapshot pruning, and artifact GC."""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from app.features.corruption import pool_model_key
from app.ml.hierarchy import model_artifact_path

logger = logging.getLogger(__name__)

_WATCHLIST_REQUIRED_COLS: tuple[str, ...] = ("item_name", "item_group", "search_query_json")
_LISTING_POOL_REQUIRED_COLS: tuple[str, ...] = ("league", "item_name", "item_group")


def _norm_path_key(path: Path) -> str:
    return str(path.resolve()).lower()


def needs_schema_migration(
    conn: sqlite3.Connection,
    *,
    listing_v2_columns: tuple[tuple[str, str], ...] = (),
) -> bool:
    """Return True if an existing watchlists/listings table is missing required columns."""
    wl_rows = conn.execute("PRAGMA table_info(watchlists)").fetchall()
    if wl_rows:
        wl_cols = {str(r[1]) for r in wl_rows}
        if any(col not in wl_cols for col in _WATCHLIST_REQUIRED_COLS):
            return True

    l_rows = conn.execute("PRAGMA table_info(listings)").fetchall()
    if l_rows:
        l_cols = {str(r[1]) for r in l_rows}
        required_l = (*_LISTING_POOL_REQUIRED_COLS, *(c for c, _ in listing_v2_columns))
        if any(col not in l_cols for col in required_l):
            return True

    return False


def backup_sqlite_db(db_path: Path | str, keep_last: int = 3) -> Path | None:
    """Create a consistent SQLite `.backup()` snapshot and prune older backups."""
    path = Path(db_path)
    if not path.is_file() or path.stat().st_size <= 0:
        return None

    backups_dir = path.parent / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    dest = backups_dir / f"{path.stem}_{ts}.db"
    seq = 1
    while dest.exists():
        dest = backups_dir / f"{path.stem}_{ts}_{seq}.db"
        seq += 1

    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(str(path), timeout=30.0)
        dst_conn = sqlite3.connect(str(dest), timeout=30.0)
        src_conn.backup(dst_conn)
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()

    if keep_last >= 0:
        pattern = f"{path.stem}_*.db"
        existing = sorted(
            (p for p in backups_dir.glob(pattern) if p.is_file()),
            key=lambda p: p.name,
            reverse=True,
        )
        for old in existing[keep_last:]:
            try:
                old.unlink()
            except OSError as exc:
                logger.warning("Failed to prune old backup %s: %s", old, exc)

    return dest


def prune_model_snapshots(conn: sqlite3.Connection, keep_per_watchlist: int = 5) -> int:
    """Delete older model_snapshots rows per search_id beyond keep_per_watchlist."""
    keep = max(0, int(keep_per_watchlist))
    if keep == 0:
        cur = conn.execute("DELETE FROM model_snapshots")
        return int(cur.rowcount) if cur.rowcount is not None and cur.rowcount >= 0 else 0

    cur = conn.execute(
        """
        DELETE FROM model_snapshots
        WHERE id IN (
            SELECT id FROM (
                SELECT id, ROW_NUMBER() OVER (PARTITION BY search_id ORDER BY id DESC) AS rn
                FROM model_snapshots
            )
            WHERE rn > ?
        )
        """,
        (keep,),
    )
    return int(cur.rowcount) if cur.rowcount is not None and cur.rowcount >= 0 else 0


def gc_orphan_model_artifacts(conn: sqlite3.Connection, models_dir: Path | str) -> int:
    """Remove `*.pkl` files in models_dir not referenced by model_snapshots or watchlists."""
    mdir = Path(models_dir)
    if not mdir.is_dir():
        return 0

    keep_keys: set[str] = set()
    for row in conn.execute(
        "SELECT artifact_path FROM model_snapshots WHERE artifact_path IS NOT NULL"
    ).fetchall():
        ap = str(row[0]).strip()
        if not ap:
            continue
        try:
            keep_keys.add(_norm_path_key(Path(ap)))
        except OSError:
            continue

    for row in conn.execute("SELECT search_id, league, item_group FROM watchlists").fetchall():
        sid = str(row[0] or "").strip()
        league = str(row[1] or "")
        item_group = row[2]
        if not sid:
            continue
        keep_keys.add(_norm_path_key(model_artifact_path(mdir, sid)))
        if item_group:
            keep_keys.add(_norm_path_key(model_artifact_path(mdir, pool_model_key(league, str(item_group), sid))))

    keep_stems: set[str] = set()
    for p_str in list(keep_keys):
        p_obj = Path(p_str)
        keep_stems.add(p_obj.stem.lower())

    removed = 0
    for pkl in mdir.glob("*.pkl"):
        if not pkl.is_file():
            continue
        try:
            stem_lower = pkl.stem.lower()
            base_stem = stem_lower.removesuffix(".prev").removesuffix(".challenger")
            if _norm_path_key(pkl) not in keep_keys and base_stem not in keep_stems:
                pkl.unlink()
                removed += 1
        except OSError as exc:
            logger.warning("Failed to remove orphan artifact %s: %s", pkl, exc)
    return removed
