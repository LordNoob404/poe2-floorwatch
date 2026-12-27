"""Listing persistence, lifecycle, pooling, and legacy feature-lookup mixin."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.db.price_history_repo import fetch_existing_prices_conn, record_price_changes_conn
from app.db.repo_base import (
    _parse_json_dict, _parse_utc_iso, _row_to_listing_dict, _serialize_json_field, _utc_now_iso,
)
from app.db.sold_signals import detect_and_link_repriced_conn
from app.features.corruption import compute_item_group

_LISTING_COLS_BASE = (
    "listing_id, search_id, indexed_at, first_seen_at, last_seen_at, "
    "price_amount, price_currency, price_exalt, socketed_value_exalt, net_price_exalt, "
    "fx_status, has_buyout_fee, source, features_json"
)
_LISTING_COLS_TRAIN = (
    "listing_id, search_id, indexed_at, first_seen_at, last_seen_at, gone_at, estimated_sold, "
    "lifecycle_status, sold_confidence, price_amount, price_currency, price_exalt, "
    "socketed_value_exalt, net_price_exalt, fx_status, has_buyout_fee, source, features_json"
)


class ListingsRepoMixin:
    """Repository mixin managing listings CRUD, pooling, re-norm, and re-extract."""

    def _prepare_listing_params(
        self,
        search_id: str,
        row: dict[str, Any],
        now: str,
        default_league: str | None = None,
    ) -> tuple[Any, ...]:
        features_raw = row.get("features_json") if "features_json" in row else row.get("features")
        features_json = _serialize_json_field(features_raw)
        feats_dict = _parse_json_dict(features_json) if isinstance(features_json, str) else {}

        item_name = row.get("item_name")
        item_group = row.get("item_group")
        if not item_group or not item_name:
            calc_group, calc_name = compute_item_group(
                feats_dict.get("item_name"),
                feats_dict.get("base_type"),
                feats_dict.get("rarity"),
                bool(feats_dict.get("identified", True)),
                search_id,
            )
            item_group = item_group or calc_group
            item_name = item_name or calc_name

        raw_val = row.get("raw_json") if "raw_json" in row else row.get("raw")
        return (
            row["listing_id"], search_id, row.get("league") or default_league, item_name, item_group,
            row.get("indexed_at"), row.get("first_seen_at") or now, row.get("last_seen_at") or now,
            row.get("gone_at"), 1 if row.get("estimated_sold") else 0,
            row.get("price_amount"), row.get("price_currency"), row.get("price_exalt"),
            row.get("fx_status") or "ok", 1 if row.get("has_buyout_fee") else 0,
            row.get("source") or "bootstrap", features_json, _serialize_json_field(raw_val),
            row.get("socketed_value_exalt"), row.get("net_price_exalt"),
        )

    def upsert_listing(self, search_id: str, row: dict[str, Any]) -> None:
        self.upsert_listings(search_id, [row])

    def upsert_listings(self, search_id: str, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        now = _utc_now_iso()
        with self._lock, self._tx() as conn:
            default_league: str | None = None
            if any(not r.get("league") for r in rows):
                wrow = conn.execute("SELECT league FROM watchlists WHERE search_id = ?", (search_id,)).fetchone()
                default_league = str(wrow["league"]) if wrow is not None else None
            params = [self._prepare_listing_params(search_id, r, now, default_league=default_league) for r in rows]
            prev_prices = fetch_existing_prices_conn(conn, search_id, [p[0] for p in params])
            conn.executemany(
                "INSERT INTO listings ("
                "listing_id, search_id, league, item_name, item_group, indexed_at, first_seen_at, last_seen_at, "
                "gone_at, estimated_sold, price_amount, price_currency, price_exalt, fx_status, has_buyout_fee, "
                "source, features_json, raw_json, socketed_value_exalt, net_price_exalt"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(search_id, listing_id) DO UPDATE SET "
                "league = COALESCE(excluded.league, listings.league), "
                "item_name = COALESCE(excluded.item_name, listings.item_name), "
                "item_group = COALESCE(excluded.item_group, listings.item_group), "
                "indexed_at = excluded.indexed_at, last_seen_at = excluded.last_seen_at, "
                "gone_at = NULL, estimated_sold = 0, lifecycle_status = 'active', "
                "gone_verified_at = NULL, sold_confidence = NULL, repriced_to_id = NULL, "
                "price_amount = excluded.price_amount, price_currency = excluded.price_currency, "
                "price_exalt = excluded.price_exalt, fx_status = excluded.fx_status, "
                "has_buyout_fee = excluded.has_buyout_fee, source = excluded.source, "
                "features_json = excluded.features_json, raw_json = excluded.raw_json, "
                "socketed_value_exalt = excluded.socketed_value_exalt, "
                "net_price_exalt = excluded.net_price_exalt",
                params,
            )
            record_price_changes_conn(conn, search_id, rows, prev_prices, now)
        return len(params)

    def mark_missing_listings_gone(
        self,
        search_id: str,
        present_ids: set[str],
        gone_at: str,
        sold_window_hours: float = 6.0,
        max_indexed_age_hours: float = 48.0,
        result_total: int | None = None,
        window_ids: set[str] | None = None,
    ) -> tuple[int, int]:
        """Mark previously active listings absent from present_ids as gone.

        When `result_total` exceeds `len(effective_window_ids)`, the search window
        is truncated: active rows with `price_exalt >= window_max_price` (or NULL)
        are preserved untouched. Returns (marked_gone, estimated_sold_count).
        """
        if not present_ids and result_total != 0:
            return 0, 0
        gone_dt = _parse_utc_iso(gone_at)
        effective_window_ids = window_ids if window_ids is not None else present_ids
        truncated = result_total is not None and result_total > len(effective_window_ids)
        updates: list[tuple[str, int, str, float, str, str]] = []
        estimated_sold_count = 0

        with self._lock, self._tx() as conn:
            rows = conn.execute(
                "SELECT listing_id, first_seen_at, indexed_at, price_exalt, gone_at, lifecycle_status "
                "FROM listings WHERE search_id = ?",
                (search_id,),
            ).fetchall()
            window_max_price: float | None = None
            if truncated:
                window_prices = [
                    float(r["price_exalt"]) for r in rows
                    if str(r["listing_id"]) in effective_window_ids and r["price_exalt"] is not None
                ]
                if not window_prices:
                    return 0, 0
                window_max_price = max(window_prices)

            for r in rows:
                lid = str(r["listing_id"])
                if r["gone_at"] is not None or r["lifecycle_status"] in ("gone_verified", "repriced") or lid in present_ids:
                    continue
                if truncated and window_max_price is not None:
                    pe = r["price_exalt"]
                    if pe is None or float(pe) >= window_max_price - 1e-9:
                        continue
                first_dt = _parse_utc_iso(r["first_seen_at"])
                est_sold = 0
                if gone_dt is not None and first_dt is not None:
                    elapsed_hours = (gone_dt - first_dt).total_seconds() / 3600.0
                    indexed_dt = _parse_utc_iso(r["indexed_at"])
                    indexed_ok = (
                        indexed_dt is None or max_indexed_age_hours is None
                        or (gone_dt - indexed_dt).total_seconds() / 3600.0 <= max_indexed_age_hours
                    )
                    if elapsed_hours <= sold_window_hours and indexed_ok:
                        est_sold = 1
                        estimated_sold_count += 1
                lc_status, conf = ("removed_fast", 0.55) if est_sold == 1 else ("removed_slow", 0.15)
                updates.append((gone_at, est_sold, lc_status, conf, search_id, lid))

            if updates:
                conn.executemany(
                    "UPDATE listings SET gone_at = ?, estimated_sold = ?, lifecycle_status = ?, sold_confidence = ? "
                    "WHERE search_id = ? AND listing_id = ? AND lifecycle_status NOT IN ('gone_verified', 'repriced')",
                    updates,
                )
                detect_and_link_repriced_conn(conn, search_id, gone_at)
        return len(updates), estimated_sold_count

    def _query_training(
        self,
        where_sql: str,
        params: list[Any],
        instant_buyout_only: bool,
        max_age_hours: float,
        include_raw: bool,
        order_sql: str,
        dedupe: bool,
    ) -> list[dict[str, Any]]:
        raw_col = ", raw_json" if include_raw else ""
        bo_clause = " AND has_buyout_fee = 1" if instant_buyout_only else ""
        sql = (
            f"SELECT {_LISTING_COLS_TRAIN}{raw_col} FROM listings "
            f"WHERE {where_sql} AND fx_status = 'ok' AND price_exalt IS NOT NULL "
            f"AND COALESCE(lifecycle_status, 'active') != 'repriced' "
            f"AND (gone_at IS NULL OR estimated_sold = 1){bo_clause} {order_sql}"
        )
        with self._lock, self._tx() as conn:
            rows = conn.execute(sql, params).fetchall()
        now_dt = datetime.now(timezone.utc)
        out: list[dict[str, Any]] = []
        by_id: dict[str, dict[str, Any]] = {}
        for r in rows:
            ts = _parse_utc_iso(r["indexed_at"]) or _parse_utc_iso(r["last_seen_at"])
            if max_age_hours is not None and ts is not None:
                if (now_dt - ts).total_seconds() / 3600.0 > max_age_hours:
                    continue
            if dedupe:
                lid = str(r["listing_id"])
                if lid in by_id:
                    if r["estimated_sold"]:
                        by_id[lid]["estimated_sold"] = True
                    rc, bc = r["sold_confidence"], by_id[lid].get("sold_confidence")
                    if rc is not None and (bc is None or float(rc) > float(bc)):
                        by_id[lid]["sold_confidence"] = float(rc)
                        by_id[lid]["lifecycle_status"] = r["lifecycle_status"]
                    continue
                by_id[lid] = _row_to_listing_dict(r, include_raw=include_raw, include_gone=True)
            else:
                out.append(_row_to_listing_dict(r, include_raw=include_raw, include_gone=True))
        return list(by_id.values()) if dedupe else out

    def _query_active(
        self,
        where_sql: str,
        params: list[Any],
        instant_buyout_only: bool,
        include_raw: bool,
        dedupe: bool,
    ) -> list[dict[str, Any]]:
        raw_col = ", raw_json" if include_raw else ""
        bo_clause = " AND has_buyout_fee = 1" if instant_buyout_only else ""
        sql = (
            f"SELECT {_LISTING_COLS_BASE}{raw_col} FROM listings "
            f"WHERE {where_sql} AND gone_at IS NULL AND fx_status = 'ok' "
            f"AND price_exalt IS NOT NULL{bo_clause} ORDER BY last_seen_at DESC"
        )
        with self._lock, self._tx() as conn:
            rows = conn.execute(sql, params).fetchall()
        if not dedupe:
            return [_row_to_listing_dict(r, include_raw=include_raw) for r in rows]
        by_id: dict[str, dict[str, Any]] = {}
        for r in rows:
            lid = str(r["listing_id"])
            if lid not in by_id:
                by_id[lid] = _row_to_listing_dict(r, include_raw=include_raw)
        return list(by_id.values())

    def get_training_listings(
        self, search_id: str, instant_buyout_only: bool = True,
        max_age_hours: float = 336.0, include_raw: bool = False,
    ) -> list[dict[str, Any]]:
        """Return active + estimated_sold listings eligible for model training."""
        return self._query_training(
            "search_id = ?", [search_id], instant_buyout_only, max_age_hours,
            include_raw, "ORDER BY last_seen_at DESC", dedupe=False,
        )

    def get_active_listings(self, search_id: str, instant_buyout_only: bool = True, include_raw: bool = True) -> list[dict[str, Any]]:
        return self._query_active("search_id = ?", [search_id], instant_buyout_only, include_raw, dedupe=False)

    def get_pool_training_listings(
        self, league: str, item_group: str, instant_buyout_only: bool = True,
        max_age_hours: float = 336.0, include_raw: bool = False,
    ) -> list[dict[str, Any]]:
        """Return deduplicated active + estimated_sold listings across `(league, item_group)`."""
        return self._query_training(
            "LOWER(league) = LOWER(?) AND item_group = ?", [league, item_group],
            instant_buyout_only, max_age_hours, include_raw,
            "ORDER BY CASE WHEN gone_at IS NULL THEN 0 ELSE 1 END, last_seen_at DESC", dedupe=True,
        )

    def get_pool_active_listings(
        self, league: str, item_group: str, search_id: str | None = None,
        instant_buyout_only: bool = True, include_raw: bool = False,
    ) -> list[dict[str, Any]]:
        """Return deduplicated active listings across `(league, item_group)` (plus search_id if given)."""
        where_sql = "LOWER(league) = LOWER(?) AND (item_group = ? OR search_id = ?)" if search_id else "LOWER(league) = LOWER(?) AND item_group = ?"
        params = [league, item_group, search_id] if search_id else [league, item_group]
        return self._query_active(where_sql, params, instant_buyout_only, include_raw, dedupe=True)

    def count_listings(self, search_id: str) -> int:
        with self._lock, self._tx() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM listings WHERE search_id = ?", (search_id,)).fetchone()
            return int(row["cnt"]) if row is not None else 0

    def get_listings_for_renorm(self, search_id: str) -> list[dict[str, Any]]:
        with self._lock, self._tx() as conn:
            rows = conn.execute(
                "SELECT listing_id, price_amount, price_currency, price_exalt, fx_status, "
                "features_json, socketed_value_exalt, net_price_exalt FROM listings WHERE search_id = ?",
                (search_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_pool_listings_for_renorm(self, league: str, item_group: str) -> list[dict[str, Any]]:
        with self._lock, self._tx() as conn:
            rows = conn.execute(
                "SELECT search_id, listing_id, price_amount, price_currency, price_exalt, fx_status, "
                "features_json, socketed_value_exalt, net_price_exalt "
                "FROM listings WHERE LOWER(league) = LOWER(?) AND item_group = ?",
                (league, item_group),
            ).fetchall()
        return [{**dict(r), "search_id": str(r["search_id"]), "listing_id": str(r["listing_id"])} for r in rows]

    def update_listing_fx_prices(self, search_id: str, updates: list[tuple[Any, ...]]) -> int:
        if not updates:
            return 0
        params3: list[tuple[Any, ...]] = []
        params5: list[tuple[Any, ...]] = []
        for u in updates:
            if len(u) == 5:
                pe, st, sock_val, net_px, lid = u
                params5.append((pe, st, sock_val, net_px, search_id, lid))
            else:
                pe, st, lid = u
                params3.append((pe, st, search_id, lid))
        updated = 0
        with self._lock, self._tx() as conn:
            if params3:
                cur = conn.executemany(
                    "UPDATE listings SET price_exalt = ?, fx_status = ? WHERE search_id = ? AND listing_id = ?",
                    params3,
                )
                updated += int(cur.rowcount) if cur.rowcount is not None and cur.rowcount >= 0 else len(params3)
            if params5:
                cur = conn.executemany(
                    "UPDATE listings SET price_exalt = ?, fx_status = ?, socketed_value_exalt = ?, net_price_exalt = ? "
                    "WHERE search_id = ? AND listing_id = ?",
                    params5,
                )
                updated += int(cur.rowcount) if cur.rowcount is not None and cur.rowcount >= 0 else len(params5)
        return updated

    def get_listings_for_reextract(self, search_id: str) -> list[dict[str, Any]]:
        with self._lock, self._tx() as conn:
            rows = conn.execute("SELECT listing_id, raw_json FROM listings WHERE search_id = ? AND raw_json IS NOT NULL", (search_id,)).fetchall()
        return [{"listing_id": r["listing_id"], "raw": _parse_json_dict(r["raw_json"])} for r in rows]

    def get_pool_listings_for_reextract(self, league: str, item_group: str) -> list[dict[str, Any]]:
        with self._lock, self._tx() as conn:
            rows = conn.execute(
                "SELECT search_id, listing_id, raw_json FROM listings WHERE LOWER(league) = LOWER(?) AND item_group = ? AND raw_json IS NOT NULL",
                (league, item_group),
            ).fetchall()
        return [{"search_id": str(r["search_id"]), "listing_id": str(r["listing_id"]), "raw": _parse_json_dict(r["raw_json"])} for r in rows]

    def update_listing_features(self, search_id: str, updates: list[tuple[Any, ...]]) -> int:
        if not updates:
            return 0
        norm_params: list[tuple[Any, ...]] = []
        for u in updates:
            if len(u) == 5:
                features_json, has_buyout_fee, item_name, item_group, listing_id = u
            else:
                features_json, has_buyout_fee, listing_id = u
                feats = _parse_json_dict(features_json) if isinstance(features_json, str) else {}
                item_group, item_name = compute_item_group(
                    feats.get("item_name"), feats.get("base_type"),
                    feats.get("rarity"), bool(feats.get("identified", True)), search_id,
                )
            norm_params.append((features_json, 1 if has_buyout_fee else 0, item_name, item_group, search_id, listing_id))
        with self._lock, self._tx() as conn:
            cur = conn.executemany(
                "UPDATE listings SET features_json = ?, has_buyout_fee = ?, item_name = ?, item_group = ? "
                "WHERE search_id = ? AND listing_id = ?",
                norm_params,
            )
            return int(cur.rowcount) if cur.rowcount is not None and cur.rowcount >= 0 else len(norm_params)

    def lookup_listing_features_map(
        self,
        search_id_pairs: list[tuple[str, str]],
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """Batch lookup parsed features_json + price/buyout fields for `(search_id, listing_id)` pairs."""
        unique_pairs = list(dict.fromkeys((s, l) for s, l in search_id_pairs if s and l))
        if not unique_pairs:
            return {}
        out: dict[tuple[str, str], dict[str, Any]] = {}
        chunk_size = 200
        with self._lock, self._tx() as conn:
            for i in range(0, len(unique_pairs), chunk_size):
                chunk = unique_pairs[i : i + chunk_size]
                clauses = " OR ".join("(search_id = ? AND listing_id = ?)" for _ in chunk)
                params: list[Any] = [val for pair in chunk for val in pair]
                rows = conn.execute(
                    f"SELECT search_id, listing_id, price_amount, price_currency, has_buyout_fee, features_json "
                    f"FROM listings WHERE {clauses}",
                    params,
                ).fetchall()
                for r in rows:
                    feats = _parse_json_dict(r["features_json"])
                    if feats.get("price_amount") is None and r["price_amount"] is not None:
                        feats["price_amount"] = r["price_amount"]
                    if not feats.get("price_currency") and r["price_currency"]:
                        feats["price_currency"] = r["price_currency"]
                    feats["has_buyout_fee"] = bool(r["has_buyout_fee"])
                    out[(str(r["search_id"]), str(r["listing_id"]))] = feats
        return out
