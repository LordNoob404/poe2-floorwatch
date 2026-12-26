"""SQLite repository layer for poe2-floorwatch."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from app.db.database import DEFAULT_DB_PATH, connect, init_db, optimize_db
from app.schemas import (
    BucketDiagnostic,
    DriftStatus,
    FXSnapshot,
    ModelDiagnostics,
    ModRollSummary,
    ScoredHit,
    WatchlistConfig,
    WatchlistConfigPatch,
    WatchlistSummary,
)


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
) -> WatchlistSummary:
    config_data = _parse_json_dict(row["config_json"])
    config = WatchlistConfig.model_validate(config_data)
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

    return WatchlistSummary(
        search_id=row["search_id"],
        label=row["label"],
        league=row["league"],
        search_url=row["search_url"],
        instant_buyout_only=bool(row["instant_buyout_only"]),
        config=config,
        created_at=row["created_at"],
        last_bootstrapped_at=row["last_bootstrapped_at"],
        listing_count=int(row["listing_count"]),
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


class Repository:
    """Thread-safe SQLite repository encapsulating all persistence operations."""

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

    # ------------------------------------------------------------------
    # Watchlists
    # ------------------------------------------------------------------

    def upsert_watchlist(
        self,
        search_id: str,
        label: str,
        league: str,
        search_url: str,
        instant_buyout_only: bool = True,
        config: WatchlistConfig | None = None,
        last_bootstrapped_at: str | None = None,
        listing_count: int | None = None,
    ) -> WatchlistSummary:
        now = _utc_now_iso()
        config_json = (config or WatchlistConfig()).model_dump_json()
        with self._lock, self._tx() as conn:
            conn.execute(
                """
                INSERT INTO watchlists (
                    search_id, label, league, search_url, instant_buyout_only,
                    config_json, created_at, last_bootstrapped_at, listing_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(search_id) DO UPDATE SET
                    label = excluded.label,
                    league = excluded.league,
                    search_url = excluded.search_url,
                    instant_buyout_only = excluded.instant_buyout_only,
                    config_json = CASE
                        WHEN ? THEN excluded.config_json
                        ELSE watchlists.config_json
                    END,
                    last_bootstrapped_at = COALESCE(
                        excluded.last_bootstrapped_at, watchlists.last_bootstrapped_at
                    ),
                    listing_count = COALESCE(?, watchlists.listing_count)
                """,
                (
                    search_id,
                    label,
                    league,
                    search_url,
                    1 if instant_buyout_only else 0,
                    config_json,
                    now,
                    last_bootstrapped_at,
                    listing_count if listing_count is not None else 0,
                    1 if config is not None else 0,
                    listing_count,
                ),
            )
            row = conn.execute(
                f"{_WATCHLIST_SELECT} WHERE w.search_id = ?",
                (search_id,),
            ).fetchone()
            assert row is not None
            return _row_to_watchlist_summary(row)

    def get_watchlist(self, search_id: str) -> WatchlistSummary | None:
        with self._lock, self._tx() as conn:
            row = conn.execute(
                f"{_WATCHLIST_SELECT} WHERE w.search_id = ?",
                (search_id,),
            ).fetchone()
            if row is None:
                return None
            drift = self._compute_drift_status_conn(conn, search_id)
            return _row_to_watchlist_summary(row, drift=drift)

    def list_watchlists(self) -> list[WatchlistSummary]:
        with self._lock, self._tx() as conn:
            rows = conn.execute(
                f"{_WATCHLIST_SELECT} ORDER BY w.created_at DESC, w.search_id ASC"
            ).fetchall()
            return [
                _row_to_watchlist_summary(
                    r,
                    drift=self._compute_drift_status_conn(conn, r["search_id"]),
                )
                for r in rows
            ]

    def delete_watchlist(self, search_id: str) -> bool:
        with self._lock, self._tx() as conn:
            cur = conn.execute("DELETE FROM watchlists WHERE search_id = ?", (search_id,))
            return cur.rowcount > 0

    def update_watchlist_config(
        self,
        search_id: str,
        patch: WatchlistConfigPatch,
    ) -> WatchlistSummary | None:
        with self._lock, self._tx() as conn:
            existing = conn.execute(
                "SELECT label, instant_buyout_only, config_json FROM watchlists WHERE search_id = ?",
                (search_id,),
            ).fetchone()
            if existing is None:
                return None

            config = WatchlistConfig.model_validate(_parse_json_dict(existing["config_json"]))
            if patch.tiers is not None:
                config.tiers = patch.tiers
            if patch.polarity_overrides is not None:
                config.polarity_overrides = dict(patch.polarity_overrides)
            if patch.min_savings_exalt is not None:
                config.min_savings_exalt = patch.min_savings_exalt
            if patch.alert_on_passive is not None:
                config.alert_on_passive = patch.alert_on_passive
            if patch.min_snr_sigma is not None:
                config.min_snr_sigma = patch.min_snr_sigma
            if patch.muted is not None:
                config.muted = bool(patch.muted)
            if patch.alert_cooldown_sec is not None:
                config.alert_cooldown_sec = max(0, int(patch.alert_cooldown_sec))

            new_label = patch.label if patch.label is not None else existing["label"]
            new_buyout = (
                1
                if (
                    patch.instant_buyout_only
                    if patch.instant_buyout_only is not None
                    else bool(existing["instant_buyout_only"])
                )
                else 0
            )

            conn.execute(
                """
                UPDATE watchlists
                SET label = ?, instant_buyout_only = ?, config_json = ?
                WHERE search_id = ?
                """,
                (new_label, new_buyout, config.model_dump_json(), search_id),
            )
            row = conn.execute(
                f"{_WATCHLIST_SELECT} WHERE w.search_id = ?",
                (search_id,),
            ).fetchone()
            if row is None:
                return None
            drift = self._compute_drift_status_conn(conn, search_id)
            return _row_to_watchlist_summary(row, drift=drift)

    def update_watchlist_bootstrap_stats(
        self,
        search_id: str,
        last_bootstrapped_at: str,
        listing_count: int,
    ) -> None:
        with self._lock, self._tx() as conn:
            conn.execute(
                """
                UPDATE watchlists
                SET last_bootstrapped_at = ?, listing_count = ?
                WHERE search_id = ?
                """,
                (last_bootstrapped_at, listing_count, search_id),
            )

    def update_watchlist_listing_count(self, search_id: str, listing_count: int) -> None:
        with self._lock, self._tx() as conn:
            conn.execute(
                "UPDATE watchlists SET listing_count = ? WHERE search_id = ?",
                (listing_count, search_id),
            )

    # ------------------------------------------------------------------
    # Listings
    # ------------------------------------------------------------------

    def _prepare_listing_params(
        self,
        search_id: str,
        row: dict[str, Any],
        now: str,
    ) -> tuple[Any, ...]:
        listing_id = row["listing_id"]
        indexed_at = row.get("indexed_at")
        first_seen_at = row.get("first_seen_at") or now
        last_seen_at = row.get("last_seen_at") or now
        gone_at = row.get("gone_at")
        estimated_sold = 1 if row.get("estimated_sold") else 0
        price_amount = row.get("price_amount")
        price_currency = row.get("price_currency")
        price_exalt = row.get("price_exalt")
        fx_status = row.get("fx_status") or "ok"
        has_buyout_fee = 1 if row.get("has_buyout_fee") else 0
        source = row.get("source") or "bootstrap"

        features_raw = row.get("features_json") if "features_json" in row else row.get("features")
        features_json = _serialize_json_field(features_raw)

        raw_val = row.get("raw_json") if "raw_json" in row else row.get("raw")
        raw_json = _serialize_json_field(raw_val)

        return (
            listing_id,
            search_id,
            indexed_at,
            first_seen_at,
            last_seen_at,
            gone_at,
            estimated_sold,
            price_amount,
            price_currency,
            price_exalt,
            fx_status,
            has_buyout_fee,
            source,
            features_json,
            raw_json,
        )

    def upsert_listing(self, search_id: str, row: dict[str, Any]) -> None:
        self.upsert_listings(search_id, [row])

    def upsert_listings(self, search_id: str, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        now = _utc_now_iso()
        params = [self._prepare_listing_params(search_id, r, now) for r in rows]
        with self._lock, self._tx() as conn:
            conn.executemany(
                """
                INSERT INTO listings (
                    listing_id, search_id, indexed_at, first_seen_at, last_seen_at,
                    gone_at, estimated_sold, price_amount, price_currency, price_exalt,
                    fx_status, has_buyout_fee, source, features_json, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(search_id, listing_id) DO UPDATE SET
                    indexed_at = excluded.indexed_at,
                    last_seen_at = excluded.last_seen_at,
                    gone_at = NULL,
                    estimated_sold = 0,
                    price_amount = excluded.price_amount,
                    price_currency = excluded.price_currency,
                    price_exalt = excluded.price_exalt,
                    fx_status = excluded.fx_status,
                    has_buyout_fee = excluded.has_buyout_fee,
                    source = excluded.source,
                    features_json = excluded.features_json,
                    raw_json = excluded.raw_json
                """,
                params,
            )
        return len(params)

    def mark_missing_listings_gone(
        self,
        search_id: str,
        present_ids: set[str],
        gone_at: str,
        sold_window_hours: float = 6.0,
    ) -> tuple[int, int]:
        """Mark previously active listings absent from present_ids as gone.

        Listings disappearing within sold_window_hours of first_seen_at are
        flagged estimated_sold=1. Returns (marked_gone, estimated_sold_count).
        """
        gone_dt = _parse_utc_iso(gone_at)
        updates: list[tuple[str, int, str, str]] = []
        estimated_sold_count = 0

        with self._lock, self._tx() as conn:
            rows = conn.execute(
                """
                SELECT listing_id, first_seen_at
                FROM listings
                WHERE search_id = ? AND gone_at IS NULL
                """,
                (search_id,),
            ).fetchall()

            for r in rows:
                lid = str(r["listing_id"])
                if lid in present_ids:
                    continue
                first_dt = _parse_utc_iso(r["first_seen_at"])
                est_sold = 0
                if gone_dt is not None and first_dt is not None:
                    elapsed_hours = (gone_dt - first_dt).total_seconds() / 3600.0
                    if elapsed_hours <= sold_window_hours:
                        est_sold = 1
                        estimated_sold_count += 1
                updates.append((gone_at, est_sold, search_id, lid))

            if updates:
                conn.executemany(
                    """
                    UPDATE listings
                    SET gone_at = ?, estimated_sold = ?
                    WHERE search_id = ? AND listing_id = ?
                    """,
                    updates,
                )

        return len(updates), estimated_sold_count

    def get_training_listings(
        self,
        search_id: str,
        instant_buyout_only: bool = True,
        max_age_hours: float = 336.0,
        include_raw: bool = False,
    ) -> list[dict[str, Any]]:
        """Return active + estimated_sold listings eligible for model training."""
        raw_col = ", raw_json" if include_raw else ""
        query = f"""
            SELECT
                listing_id, search_id, indexed_at, first_seen_at, last_seen_at,
                gone_at, estimated_sold,
                price_amount, price_currency, price_exalt, fx_status,
                has_buyout_fee, source, features_json{raw_col}
            FROM listings
            WHERE search_id = ?
              AND fx_status = 'ok'
              AND price_exalt IS NOT NULL
              AND (gone_at IS NULL OR estimated_sold = 1)
        """
        if instant_buyout_only:
            query += " AND has_buyout_fee = 1"
        query += " ORDER BY last_seen_at DESC"

        with self._lock, self._tx() as conn:
            rows = conn.execute(query, (search_id,)).fetchall()

        now_dt = datetime.now(timezone.utc)
        results: list[dict[str, Any]] = []
        for r in rows:
            ts = _parse_utc_iso(r["indexed_at"]) or _parse_utc_iso(r["last_seen_at"])
            if max_age_hours is not None and ts is not None:
                if (now_dt - ts).total_seconds() / 3600.0 > max_age_hours:
                    continue
            results.append(
                {
                    "listing_id": r["listing_id"],
                    "search_id": r["search_id"],
                    "indexed_at": r["indexed_at"],
                    "first_seen_at": r["first_seen_at"],
                    "last_seen_at": r["last_seen_at"],
                    "gone_at": r["gone_at"],
                    "estimated_sold": bool(r["estimated_sold"]),
                    "price_amount": r["price_amount"],
                    "price_currency": r["price_currency"],
                    "price_exalt": r["price_exalt"],
                    "fx_status": r["fx_status"],
                    "has_buyout_fee": bool(r["has_buyout_fee"]),
                    "source": r["source"],
                    "features": _parse_json_dict(r["features_json"]),
                    "raw": (_parse_json_dict(r["raw_json"]) if r["raw_json"] else None) if include_raw else None,
                }
            )
        return results

    def get_active_listings(
        self,
        search_id: str,
        instant_buyout_only: bool = True,
        include_raw: bool = True,
    ) -> list[dict[str, Any]]:
        raw_col = ", raw_json" if include_raw else ""
        query = f"""
            SELECT
                listing_id, search_id, indexed_at, first_seen_at, last_seen_at,
                price_amount, price_currency, price_exalt, fx_status,
                has_buyout_fee, source, features_json{raw_col}
            FROM listings
            WHERE search_id = ?
              AND gone_at IS NULL
              AND fx_status = 'ok'
              AND price_exalt IS NOT NULL
        """
        if instant_buyout_only:
            query += " AND has_buyout_fee = 1"
        query += " ORDER BY last_seen_at DESC"

        with self._lock, self._tx() as conn:
            rows = conn.execute(query, (search_id,)).fetchall()

        results: list[dict[str, Any]] = []
        for r in rows:
            results.append(
                {
                    "listing_id": r["listing_id"],
                    "search_id": r["search_id"],
                    "indexed_at": r["indexed_at"],
                    "first_seen_at": r["first_seen_at"],
                    "last_seen_at": r["last_seen_at"],
                    "price_amount": r["price_amount"],
                    "price_currency": r["price_currency"],
                    "price_exalt": r["price_exalt"],
                    "fx_status": r["fx_status"],
                    "has_buyout_fee": bool(r["has_buyout_fee"]),
                    "source": r["source"],
                    "features": _parse_json_dict(r["features_json"]),
                    "raw": (_parse_json_dict(r["raw_json"]) if r["raw_json"] else None) if include_raw else None,
                }
            )
        return results

    def count_listings(self, search_id: str) -> int:
        with self._lock, self._tx() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM listings WHERE search_id = ?",
                (search_id,),
            ).fetchone()
            return int(row["cnt"]) if row is not None else 0

    def get_listings_for_renorm(self, search_id: str) -> list[dict[str, Any]]:
        """Fetch raw and normalized price columns for re-normalization against current FX."""
        with self._lock, self._tx() as conn:
            rows = conn.execute(
                """
                SELECT listing_id, price_amount, price_currency, price_exalt, fx_status
                FROM listings
                WHERE search_id = ?
                """,
                (search_id,),
            ).fetchall()
        return [
            {
                "listing_id": r["listing_id"],
                "price_amount": r["price_amount"],
                "price_currency": r["price_currency"],
                "price_exalt": r["price_exalt"],
                "fx_status": r["fx_status"],
            }
            for r in rows
        ]

    def update_listing_fx_prices(
        self,
        search_id: str,
        updates: list[tuple[float | None, str, str]],
    ) -> int:
        """Batch update (price_exalt, fx_status, listing_id) tuples for a watchlist."""
        if not updates:
            return 0
        params = [(price_exalt, fx_status, search_id, listing_id) for price_exalt, fx_status, listing_id in updates]
        with self._lock, self._tx() as conn:
            cur = conn.executemany(
                """
                UPDATE listings
                SET price_exalt = ?, fx_status = ?
                WHERE search_id = ? AND listing_id = ?
                """,
                params,
            )
            return int(cur.rowcount) if cur.rowcount is not None and cur.rowcount >= 0 else len(params)

    # ------------------------------------------------------------------
    # Model Snapshots
    # ------------------------------------------------------------------

    def save_model_snapshot(self, search_id: str, diagnostics: ModelDiagnostics) -> int:
        schema_to_store = dict(diagnostics.feature_schema) if diagnostics.feature_schema else {}
        existing_extra = schema_to_store.get("diagnostics_extra")
        merged_extra = dict(existing_extra) if isinstance(existing_extra, dict) else {}
        merged_extra.update(
            {
                "cv_coverage": diagnostics.cv_coverage,
                "cv_skill_score": diagnostics.cv_skill_score,
                "oof_sigma": diagnostics.oof_sigma,
                "cal_shift_log": diagnostics.cal_shift_log,
            }
        )
        schema_to_store["diagnostics_extra"] = merged_extra
        with self._lock, self._tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO model_snapshots (
                    search_id, trained_at, sample_count, mode,
                    cv_pinball_loss, cv_mdape, feature_schema_json, artifact_path
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    search_id,
                    diagnostics.trained_at,
                    diagnostics.sample_count,
                    diagnostics.mode,
                    diagnostics.cv_pinball_loss,
                    diagnostics.cv_mdape,
                    json.dumps(schema_to_store),
                    diagnostics.artifact_path,
                ),
            )
            return int(cur.lastrowid or 0)

    def get_latest_model_snapshot(self, search_id: str) -> dict[str, Any] | None:
        with self._lock, self._tx() as conn:
            row = conn.execute(
                """
                SELECT
                    id, search_id, trained_at, sample_count, mode,
                    cv_pinball_loss, cv_mdape, feature_schema_json, artifact_path
                FROM model_snapshots
                WHERE search_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (search_id,),
            ).fetchone()
            if row is None:
                return None
            return {
                "id": row["id"],
                "search_id": row["search_id"],
                "trained_at": row["trained_at"],
                "sample_count": row["sample_count"],
                "mode": row["mode"],
                "cv_pinball_loss": row["cv_pinball_loss"],
                "cv_mdape": row["cv_mdape"],
                "feature_schema": _parse_json_dict(row["feature_schema_json"]),
                "artifact_path": row["artifact_path"],
            }

    # ------------------------------------------------------------------
    # Live Events
    # ------------------------------------------------------------------

    def get_last_alerted_price(self, search_id: str, listing_id: str) -> float | None:
        with self._lock, self._tx() as conn:
            row = conn.execute(
                """
                SELECT listed_exalt
                FROM live_events
                WHERE search_id = ?
                  AND listing_id = ?
                  AND alert_dispatched = 1
                  AND listed_exalt IS NOT NULL
                ORDER BY id DESC
                LIMIT 1
                """,
                (search_id, listing_id),
            ).fetchone()
            if row is None or row["listed_exalt"] is None:
                return None
            return float(row["listed_exalt"])

    def get_last_alerted_prices(
        self,
        search_id: str,
        listing_ids: list[str],
    ) -> dict[str, float]:
        """Return the most recent alerted listed_exalt per listing_id in a single query."""
        unique_ids = list(dict.fromkeys(lid for lid in listing_ids if lid))
        if not unique_ids:
            return {}
        placeholders = ",".join("?" for _ in unique_ids)
        query = f"""
            SELECT le.listing_id, le.listed_exalt
            FROM live_events le
            INNER JOIN (
                SELECT listing_id, MAX(id) AS max_id
                FROM live_events
                WHERE search_id = ?
                  AND alert_dispatched = 1
                  AND listed_exalt IS NOT NULL
                  AND listing_id IN ({placeholders})
                GROUP BY listing_id
            ) latest ON le.id = latest.max_id
        """
        with self._lock, self._tx() as conn:
            rows = conn.execute(query, [search_id, *unique_ids]).fetchall()
        return {
            str(r["listing_id"]): float(r["listed_exalt"])
            for r in rows
            if r["listed_exalt"] is not None
        }

    def _build_live_event_params(
        self,
        hit: ScoredHit,
        price_amount: float | None,
        price_currency: str | None,
        alert_dispatched: bool,
        explanation: dict[str, Any] | None = None,
    ) -> tuple[Any, ...]:
        payload: dict[str, Any] = {
            "base_type": hit.base_type,
            "listed_raw": hit.listed_raw,
            "mode": hit.mode,
            "bucket_key": hit.bucket_key,
            "bucket_fallback": hit.bucket_fallback,
            "mod_summary": [m.model_dump() for m in hit.mod_summary],
            "new_market_high_roll": hit.new_market_high_roll,
            "comparable_ids": list(hit.comparable_ids),
            "fx_status": hit.fx_status,
            "model_median_exalt": hit.model_median_exalt,
            "spread_ratio": hit.spread_ratio,
            "weighted_roll_top_pct": hit.weighted_roll_top_pct,
            "fee_gold": hit.fee_gold,
            "expected_profit_exalt": hit.expected_profit_exalt,
            "exalt_per_10k_gold": hit.exalt_per_10k_gold,
            "deal_score": hit.deal_score,
            "bucket_sigma": hit.bucket_sigma,
            "pareto_soft": hit.pareto_soft,
            "pareto_outlier_trimmed": hit.pareto_outlier_trimmed,
            "snr_sigma": hit.snr_sigma,
            "source": hit.source,
        }
        if explanation:
            payload.update(explanation)

        return (
            hit.search_id,
            hit.listing_id,
            hit.item_name,
            hit.received_at,
            price_amount,
            price_currency,
            hit.listed_exalt,
            hit.pareto_floor_exalt,
            hit.model_floor_exalt,
            hit.effective_floor_exalt,
            hit.discount_pct,
            hit.abs_savings_exalt,
            hit.roll_top_pct,
            hit.tier,
            1 if alert_dispatched else 0,
            json.dumps(payload),
        )

    def save_live_event(
        self,
        hit: ScoredHit,
        price_amount: float | None,
        price_currency: str | None,
        alert_dispatched: bool,
        explanation: dict[str, Any] | None = None,
    ) -> bool:
        params = self._build_live_event_params(
            hit=hit,
            price_amount=price_amount,
            price_currency=price_currency,
            alert_dispatched=alert_dispatched,
            explanation=explanation,
        )
        with self._lock, self._tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO live_events (
                    search_id, listing_id, item_name, received_at,
                    price_amount, price_currency, listed_exalt,
                    pareto_floor_exalt, model_floor_exalt, effective_floor_exalt,
                    discount_pct, abs_savings_exalt, roll_top_pct,
                    tier, alert_dispatched, explanation_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(search_id, listing_id, price_amount, price_currency) DO UPDATE SET
                    alert_dispatched = MAX(live_events.alert_dispatched, excluded.alert_dispatched),
                    received_at = excluded.received_at,
                    explanation_json = excluded.explanation_json
                """,
                params,
            )
            return cur.rowcount > 0

    def save_live_events(
        self,
        records: list[tuple[ScoredHit, float | None, str | None, bool]],
    ) -> int:
        """Batch upsert live events in a single transaction without alert-dedup loss."""
        if not records:
            return 0
        params = [
            self._build_live_event_params(
                hit=hit,
                price_amount=price_amount,
                price_currency=price_currency,
                alert_dispatched=alert_dispatched,
            )
            for hit, price_amount, price_currency, alert_dispatched in records
        ]
        with self._lock, self._tx() as conn:
            cur = conn.executemany(
                """
                INSERT INTO live_events (
                    search_id, listing_id, item_name, received_at,
                    price_amount, price_currency, listed_exalt,
                    pareto_floor_exalt, model_floor_exalt, effective_floor_exalt,
                    discount_pct, abs_savings_exalt, roll_top_pct,
                    tier, alert_dispatched, explanation_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(search_id, listing_id, price_amount, price_currency) DO UPDATE SET
                    alert_dispatched = MAX(live_events.alert_dispatched, excluded.alert_dispatched),
                    received_at = excluded.received_at,
                    explanation_json = excluded.explanation_json
                """,
                params,
            )
            return int(cur.rowcount) if cur.rowcount is not None and cur.rowcount >= 0 else len(params)

    def list_events(
        self,
        search_id: str | None = None,
        min_tier: int = 0,
        limit: int = 100,
    ) -> list[ScoredHit]:
        clauses = ["tier >= ?"]
        params: list[Any] = [int(min_tier)]
        if search_id:
            clauses.append("search_id = ?")
            params.append(search_id)
        params.append(max(1, int(limit)))

        query = f"""
            SELECT
                id, search_id, listing_id, item_name, received_at,
                price_amount, price_currency, listed_exalt,
                pareto_floor_exalt, model_floor_exalt, effective_floor_exalt,
                discount_pct, abs_savings_exalt, roll_top_pct,
                tier, alert_dispatched, explanation_json
            FROM live_events
            WHERE {' AND '.join(clauses)}
            ORDER BY id DESC
            LIMIT ?
        """
        with self._lock, self._tx() as conn:
            rows = conn.execute(query, params).fetchall()

        hits: list[ScoredHit] = []
        for r in rows:
            exp = _parse_json_dict(r["explanation_json"])
            raw_mods = exp.get("mod_summary")
            mod_summary = (
                [ModRollSummary.model_validate(m) for m in raw_mods]
                if isinstance(raw_mods, list)
                else []
            )
            mode = exp.get("mode", "pareto_only")
            if mode not in ("dual", "pareto_only"):
                mode = "pareto_only"
            source = exp.get("source", "live")
            if source not in ("live", "passive", "bootstrap"):
                source = "live"
            listed_raw = exp.get("listed_raw") or _format_raw_price(
                r["price_amount"], r["price_currency"]
            )
            hits.append(
                ScoredHit(
                    listing_id=r["listing_id"],
                    search_id=r["search_id"],
                    item_name=r["item_name"],
                    base_type=str(exp.get("base_type") or ""),
                    listed_raw=listed_raw,
                    listed_exalt=r["listed_exalt"],
                    pareto_floor_exalt=r["pareto_floor_exalt"],
                    model_floor_exalt=r["model_floor_exalt"],
                    model_median_exalt=exp.get("model_median_exalt"),
                    spread_ratio=exp.get("spread_ratio"),
                    effective_floor_exalt=r["effective_floor_exalt"],
                    discount_pct=r["discount_pct"],
                    abs_savings_exalt=r["abs_savings_exalt"],
                    roll_top_pct=r["roll_top_pct"],
                    weighted_roll_top_pct=exp.get("weighted_roll_top_pct"),
                    fee_gold=exp.get("fee_gold"),
                    expected_profit_exalt=exp.get("expected_profit_exalt"),
                    exalt_per_10k_gold=exp.get("exalt_per_10k_gold"),
                    deal_score=exp.get("deal_score"),
                    bucket_sigma=exp.get("bucket_sigma"),
                    tier=int(r["tier"]),
                    mode=mode,
                    bucket_key=str(exp.get("bucket_key") or ""),
                    bucket_fallback=bool(exp.get("bucket_fallback", False)),
                    pareto_soft=bool(exp.get("pareto_soft", False)),
                    pareto_outlier_trimmed=bool(exp.get("pareto_outlier_trimmed", False)),
                    snr_sigma=exp.get("snr_sigma"),
                    source=source,
                    mod_summary=mod_summary,
                    received_at=r["received_at"],
                    new_market_high_roll=bool(exp.get("new_market_high_roll", False)),
                    comparable_ids=list(exp.get("comparable_ids") or []),
                    fx_status=str(exp.get("fx_status") or "ok"),
                    alert_dispatched=bool(r["alert_dispatched"]),
                )
            )
        return hits

    def _compute_drift_status_conn(
        self,
        conn: sqlite3.Connection,
        search_id: str,
        window: int = 40,
    ) -> DriftStatus:
        lim = max(1, int(window))
        rows = conn.execute(
            """
            SELECT listed_exalt, model_floor_exalt, explanation_json
            FROM live_events
            WHERE search_id = ?
              AND listed_exalt IS NOT NULL
              AND model_floor_exalt IS NOT NULL
            ORDER BY id DESC
            LIMIT ?
            """,
            (search_id, lim * 3),
        ).fetchall()

        valid: list[tuple[float, float]] = []
        for r in rows:
            exp = _parse_json_dict(r["explanation_json"])
            if exp.get("fx_status", "ok") != "ok":
                continue
            valid.append((float(r["listed_exalt"]), float(r["model_floor_exalt"])))
            if len(valid) >= lim:
                break

        sample_count = len(valid)
        if sample_count < 15:
            return DriftStatus(
                sample_count=sample_count,
                below_p20_rate=None,
                drifted=False,
                reason=None,
            )

        below_count = sum(1 for listed, floor in valid if listed <= floor)
        rate = below_count / sample_count
        if rate > 0.45:
            return DriftStatus(
                sample_count=sample_count,
                below_p20_rate=round(rate, 4),
                drifted=True,
                reason=(
                    f"{rate * 100:.0f}% of recent {sample_count} hits are at/below P20 floor "
                    "(expected ~20%); market may have dropped."
                ),
            )
        if rate < 0.05:
            return DriftStatus(
                sample_count=sample_count,
                below_p20_rate=round(rate, 4),
                drifted=True,
                reason=(
                    f"Only {rate * 100:.0f}% of recent {sample_count} hits are at/below P20 floor "
                    "(expected ~20%); market may have risen."
                ),
            )
        return DriftStatus(
            sample_count=sample_count,
            below_p20_rate=round(rate, 4),
            drifted=False,
            reason=None,
        )

    def compute_drift_status(self, search_id: str, window: int = 40) -> DriftStatus:
        """Compute rolling live-hit coverage drift against the P20 floor."""
        with self._lock, self._tx() as conn:
            return self._compute_drift_status_conn(conn, search_id, window=window)

    def prune_old_events(self, max_age_days: int = 30) -> int:
        """Delete live_events older than max_age_days and run PRAGMA optimize."""
        days = max(1, int(max_age_days))
        cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with self._lock, self._tx() as conn:
            cur = conn.execute(
                "DELETE FROM live_events WHERE received_at < ?",
                (cutoff_iso,),
            )
            deleted = int(cur.rowcount) if cur.rowcount is not None and cur.rowcount >= 0 else 0
            optimize_db(conn)
            return deleted

    # ------------------------------------------------------------------
    # FX Rates
    # ------------------------------------------------------------------

    def save_fx_rates(
        self,
        league: str,
        provider: str,
        fetched_at: str,
        rates: dict[str, float],
        volumes: dict[str, float],
    ) -> None:
        if not rates:
            return
        rows = [
            (
                league,
                slug,
                float(value),
                float(volumes[slug]) if slug in volumes and volumes[slug] is not None else None,
                provider,
                fetched_at,
            )
            for slug, value in rates.items()
        ]
        with self._lock, self._tx() as conn:
            conn.execute("DELETE FROM fx_rates WHERE LOWER(league) = LOWER(?)", (league,))
            conn.executemany(
                """
                INSERT INTO fx_rates (
                    league, currency_slug, exalt_value, volume_exalt, provider, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    def get_fx_rates(self, league: str) -> FXSnapshot | None:
        with self._lock, self._tx() as conn:
            rows = conn.execute(
                """
                SELECT league, currency_slug, exalt_value, volume_exalt, provider, fetched_at
                FROM fx_rates
                WHERE league = ?
                """,
                (league,),
            ).fetchall()
            if not rows:
                rows = conn.execute(
                    """
                    SELECT league, currency_slug, exalt_value, volume_exalt, provider, fetched_at
                    FROM fx_rates
                    WHERE LOWER(league) = LOWER(?)
                    """,
                    (league,),
                ).fetchall()

        if not rows:
            return None

        rates: dict[str, float] = {}
        volumes: dict[str, float] = {}
        fetched_at: str | None = None
        provider: str | None = None
        resolved_league = rows[0]["league"]

        for r in rows:
            slug = r["currency_slug"]
            rates[slug] = float(r["exalt_value"])
            if r["volume_exalt"] is not None:
                volumes[slug] = float(r["volume_exalt"])
            if fetched_at is None or (r["fetched_at"] and r["fetched_at"] > fetched_at):
                fetched_at = r["fetched_at"]
            if provider is None:
                provider = r["provider"]

        return FXSnapshot(
            league=resolved_league,
            fetched_at=fetched_at,
            stale=False,
            provider=provider,
            rates=rates,
            volumes=volumes,
        )

    def get_any_fx_league(self) -> str | None:
        with self._lock, self._tx() as conn:
            row = conn.execute(
                """
                SELECT league
                FROM fx_rates
                ORDER BY fetched_at DESC
                LIMIT 1
                """
            ).fetchone()
            return str(row["league"]) if row is not None else None
