"""Shared repository base connection manager and row-mapping helpers."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from app.db.database import DEFAULT_DB_PATH, connect, init_db
from app.schemas import BucketDiagnostic, DriftStatus, WatchlistConfig, WatchlistSummary


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_utc_iso(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_raw_price(price_amount: float | None, price_currency: str | None) -> str:
    if price_amount is None or not price_currency:
        return "unpriced"
    if float(price_amount).is_integer():
        return f"{int(price_amount)} {price_currency}"
    return f"{price_amount:g} {price_currency}"


def _serialize_json_field(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if hasattr(value, "model_dump"):
        return json.dumps(value.model_dump())
    return json.dumps(value)


def _parse_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


_WATCHLIST_SELECT = """
SELECT
    w.search_id,
    w.label,
    w.league,
    w.search_url,
    w.instant_buyout_only,
    w.config_json,
    w.created_at,
    w.last_bootstrapped_at,
    w.listing_count,
    w.item_name,
    w.item_group,
    ms.mode AS model_mode,
    ms.cv_pinball_loss AS cv_pinball_loss,
    ms.cv_mdape AS cv_mdape,
    ms.sample_count AS model_sample_count,
    ms.trained_at AS model_trained_at,
    ms.feature_schema_json AS model_feature_schema_json
FROM watchlists w
LEFT JOIN model_snapshots ms
    ON ms.id = (
        SELECT ms2.id
        FROM model_snapshots ms2
        WHERE ms2.search_id = w.search_id
        ORDER BY ms2.id DESC
        LIMIT 1
    )
"""


def _row_to_watchlist_summary(
    row: sqlite3.Row,
    drift: DriftStatus | None = None,
    pool_listing_count: int | None = None,
) -> WatchlistSummary:
    config = WatchlistConfig.model_validate(_parse_json_dict(row["config_json"]))
    feature_schema = _parse_json_dict(row["model_feature_schema_json"])
    extra_raw = feature_schema.get("diagnostics_extra")
    extra = extra_raw if isinstance(extra_raw, dict) else {}

    raw_buckets = extra.get("buckets")
    buckets: list[BucketDiagnostic] = []
    if isinstance(raw_buckets, list):
        for b in raw_buckets:
            if isinstance(b, dict):
                try:
                    buckets.append(BucketDiagnostic.model_validate(b))
                except Exception:
                    continue

    raw_warnings = extra.get("negative_mod_warnings")
    negative_mod_warnings = (
        [str(w) for w in raw_warnings] if isinstance(raw_warnings, list) else []
    )

    listing_count = int(row["listing_count"])
    return WatchlistSummary(
        search_id=row["search_id"],
        label=row["label"],
        league=row["league"],
        search_url=row["search_url"],
        instant_buyout_only=bool(row["instant_buyout_only"]),
        config=config,
        created_at=row["created_at"],
        last_bootstrapped_at=row["last_bootstrapped_at"],
        listing_count=listing_count,
        item_name=row["item_name"],
        item_group=row["item_group"],
        pool_listing_count=pool_listing_count if pool_listing_count is not None else listing_count,
        model_mode=row["model_mode"],
        cv_pinball_loss=row["cv_pinball_loss"],
        cv_mdape=row["cv_mdape"],
        cv_coverage=extra.get("cv_coverage"),
        cv_skill_score=extra.get("cv_skill_score"),
        oof_sigma=extra.get("oof_sigma"),
        model_sample_count=row["model_sample_count"],
        model_trained_at=row["model_trained_at"],
        buckets=buckets,
        drift=drift,
        negative_mod_warnings=negative_mod_warnings,
    )


class RepositoryBase:
    """Thread-safe SQLite connection lifecycle base for Repository mixins."""

    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        init_db(self.db_path)

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            conn = connect(self.db_path)
            conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn = conn
        return self._conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._get_conn()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
