"""Sold-lifecycle verification, repricing detection, and bucket sales velocity mixin."""

from __future__ import annotations

import math
import sqlite3
import statistics
from datetime import datetime, timezone
from typing import Any

from app.db.price_history_repo import compute_tts_bounds, record_single_price_change_conn
from app.db.repo_base import _parse_json_dict, _parse_utc_iso
from app.db.sold_signals import (
    _bucket_key_from_feats,
    compute_pool_price_quantiles_conn,
    detect_and_link_repriced_conn,
    detect_batch_delist_accounts,
    detect_cross_account_flips_conn,
    fetch_recent_price_cuts_conn,
    score_verified_gone_confidence,
)
from app.features.corruption import is_shared_item_group
from app.ml.pareto_parse import make_bucket_key


def _compute_bucket_sales_velocity_conn(
    conn: sqlite3.Connection, search_id: str, league: str | None = None,
    item_group: str | None = None, now_dt: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute per-bucket sales velocity over high-confidence non-repriced gone rows."""
    if league is None or item_group is None:
        wrow = conn.execute("SELECT league, item_group FROM watchlists WHERE search_id = ?", (search_id,)).fetchone()
        if wrow is not None:
            league = league if league is not None else wrow["league"]
            item_group = item_group if item_group is not None else wrow["item_group"]

    shared = is_shared_item_group(item_group) and bool(league)
    where_scope = "LOWER(league) = LOWER(?) AND item_group = ?" if shared else "search_id = ?"
    rows = conn.execute(
        "SELECT listing_id, indexed_at, gone_at, lifecycle_status, price_exalt, fx_status, features_json "
        f"FROM listings WHERE {where_scope} AND gone_at IS NOT NULL "
        "AND COALESCE(lifecycle_status, 'active') != 'repriced' "
        "AND (COALESCE(sold_confidence, 0.0) >= 0.55 OR estimated_sold = 1) "
        "ORDER BY COALESCE(sold_confidence, 0.0) DESC, gone_at DESC",
        (league, item_group) if shared else (search_id,),
    ).fetchall()

    ref_now = now_dt if now_dt is not None else datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    agg: dict[str, dict[str, Any]] = {}
    seen_ids: set[str] = set()
    for r in rows:
        lid = str(r["listing_id"])
        if shared:
            if lid in seen_ids:
                continue
            seen_ids.add(lid)
        feats = _parse_json_dict(r["features_json"])
        encs = [str(x) for x in feats["enchant_hashes"] if x] if isinstance(feats.get("enchant_hashes"), list) else []
        bkey = make_bucket_key(
            int(feats.get("granted_skill_level") or 0), int(feats.get("socket_count") or 0),
            bool(feats.get("corrupted", False)), encs,
        )
        entry = agg.setdefault(
            bkey, {"sold_24h": 0, "verified_gone_24h": 0, "removed_fast_24h": 0, "tts": [], "prices": []}
        )
        gone_dt = _parse_utc_iso(r["gone_at"])
        if gone_dt is not None:
            if -0.1 <= (ref_now - gone_dt).total_seconds() / 3600.0 <= 24.0:
                entry["sold_24h"] += 1
                lc_status = str(r["lifecycle_status"] or "")
                if lc_status == "gone_verified":
                    entry["verified_gone_24h"] += 1
                elif lc_status == "removed_fast":
                    entry["removed_fast_24h"] += 1
            idx_dt = _parse_utc_iso(r["indexed_at"])
            if idx_dt is not None and (tts_h := (gone_dt - idx_dt).total_seconds() / 3600.0) >= 0.0:
                entry["tts"].append(tts_h)
        if r["fx_status"] == "ok" and r["price_exalt"] is not None:
            if math.isfinite(fpx := float(r["price_exalt"])) and fpx > 0.0:
                entry["prices"].append(fpx)

    return {
        bk: {
            "sold_24h": int(d["sold_24h"]),
            "verified_gone_24h": int(d["verified_gone_24h"]),
            "removed_fast_24h": int(d["removed_fast_24h"]),
            "median_time_to_sell_hours": float(statistics.median(d["tts"])) if d["tts"] else None,
            "median_clearing_exalt": float(statistics.median(d["prices"])) if d["prices"] else None,
        }
        for bk, d in agg.items()
    }


class SoldLifecycleMixin:
    """Repository mixin for pool-aware sold verification, repricing/flip links, and sales velocity."""

    def get_verify_candidates(self, search_id: str, limit: int = 40) -> list[dict[str, Any]]:
        """Return prioritized pool-aware listings to verify against live trade2 API."""
        lim = int(limit)
        if lim <= 0:
            return []
        tier_hit = (
            "EXISTS (SELECT 1 FROM live_events le WHERE le.search_id = l.search_id "
            "AND le.listing_id = l.listing_id AND le.tier >= 1)"
        )
        with self._lock, self._tx() as conn:
            wrow = conn.execute(
                "SELECT league, item_group FROM watchlists WHERE search_id = ?", (search_id,)
            ).fetchone()
            league = wrow["league"] if wrow is not None else None
            item_group = wrow["item_group"] if wrow is not None else None
            shared = is_shared_item_group(item_group) and bool(league)
            where_scope = "LOWER(l.league) = LOWER(?) AND l.item_group = ?" if shared else "l.search_id = ?"
            params: list[Any] = [league, item_group] if shared else [search_id]
            fetch_lim = lim * 4 if shared else lim
            rows = conn.execute(
                "SELECT l.listing_id, l.search_id, l.lifecycle_status, l.price_exalt, l.indexed_at "
                f"FROM listings l WHERE {where_scope} AND (l.lifecycle_status = 'removed_fast' "
                f"OR (l.lifecycle_status NOT IN ('gone_verified', 'repriced') AND {tier_hit}) "
                "OR l.lifecycle_status = 'active') "
                f"ORDER BY CASE WHEN l.lifecycle_status = 'removed_fast' THEN 0 WHEN {tier_hit} THEN 1 ELSE 2 END ASC, "
                "CASE WHEN l.last_verified_at IS NULL THEN 0 ELSE 1 END ASC, l.last_verified_at ASC, "
                "CASE WHEN l.search_id = ? THEN 0 ELSE 1 END ASC, l.last_seen_at ASC LIMIT ?",
                [*params, search_id, fetch_lim],
            ).fetchall()

        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for r in rows:
            lid = str(r["listing_id"])
            if lid in seen:
                continue
            seen.add(lid)
            sid = str(r["search_id"])
            out.append({
                "listing_id": lid, "search_id": sid, "query_id": sid,
                "lifecycle_status": str(r["lifecycle_status"] or "active"),
                "price_exalt": r["price_exalt"], "indexed_at": r["indexed_at"],
            })
            if len(out) >= lim:
                break
        return out

    def apply_verify_sold_results(
        self, search_id: str, results: list[dict[str, Any]], now_iso: str
    ) -> dict[str, int]:
        """Persist pool-aware present/gone verification results, score #1-vs-#3, link reprices & flips."""
        if not results:
            return {"verified_present": 0, "verified_gone": 0, "high_confidence_sold": 0, "repriced": 0}
        now_dt = _parse_utc_iso(now_iso) or datetime.now(timezone.utc)
        verified_present = verified_gone = 0
        high_conf_ids: set[str] = set()
        gone_lids_seen: set[str] = set()

        with self._lock, self._tx() as conn:
            wrow = conn.execute("SELECT league, item_group FROM watchlists WHERE search_id = ?", (search_id,)).fetchone()
            league = wrow["league"] if wrow is not None else None
            item_group = wrow["item_group"] if wrow is not None else None
            shared = is_shared_item_group(item_group) and bool(league)
            scope_sql = "LOWER(league) = LOWER(?) AND item_group = ?" if shared else "search_id = ?"
            scope_params: tuple[Any, ...] = (league, item_group) if shared else (search_id,)
            pool_q, bucket_q = compute_pool_price_quantiles_conn(conn, search_id, league, item_group, now_dt)

            def _fetch_existing(lid: str) -> list[sqlite3.Row]:
                return conn.execute(
                    f"SELECT search_id, indexed_at, last_verified_at, has_buyout_fee, "
                    f"price_amount, price_currency, price_exalt, features_json "
                    f"FROM listings WHERE {scope_sql} AND listing_id = ? "
                    "ORDER BY CASE WHEN search_id = ? THEN 0 ELSE 1 END, last_seen_at DESC",
                    (*scope_params, lid, search_id),
                ).fetchall()

            present_items: list[tuple[str, dict[str, Any], list[sqlite3.Row]]] = []
            gone_items: list[dict[str, Any]] = []
            for item in results:
                lid = str(item.get("listing_id") or "").strip()
                if not lid:
                    continue
                existing_rows = _fetch_existing(lid)
                if not existing_rows:
                    continue
                status = item.get("status")
                if status == "present":
                    present_items.append((lid, item, existing_rows))
                elif status == "gone":
                    primary = existing_rows[0]
                    feats = _parse_json_dict(primary["features_json"])
                    gone_items.append({
                        "listing_id": lid,
                        "primary": primary,
                        "bucket_key": _bucket_key_from_feats(feats),
                        "account_name": feats.get("account_name"),
                        "price_exalt": primary["price_exalt"],
                    })

            for lid, item, existing_rows in present_items:
                raw_amt = item.get("price_amount")
                new_amt = (
                    float(raw_amt)
                    if isinstance(raw_amt, (int, float)) and not isinstance(raw_amt, bool)
                    and math.isfinite(float(raw_amt)) and float(raw_amt) > 0.0
                    else None
                )
                raw_cur = item.get("price_currency")
                new_cur = raw_cur.strip() if isinstance(raw_cur, str) and raw_cur.strip() else None
                conn.execute(
                    "UPDATE listings SET lifecycle_status = 'active', gone_at = NULL, gone_verified_at = NULL, "
                    "sold_confidence = NULL, estimated_sold = 0, repriced_to_id = NULL, last_verified_at = ?, "
                    "last_seen_at = ?, price_amount = COALESCE(?, price_amount), "
                    f"price_currency = COALESCE(?, price_currency) WHERE {scope_sql} AND listing_id = ?",
                    (now_iso, now_iso, new_amt, new_cur, *scope_params, lid),
                )
                if new_amt is not None or new_cur is not None:
                    for ex in existing_rows:
                        record_single_price_change_conn(
                            conn, str(ex["search_id"]), lid,
                            ex["price_amount"], ex["price_currency"],
                            new_amt if new_amt is not None else ex["price_amount"],
                            new_cur if new_cur is not None else ex["price_currency"],
                            None, now_iso, "verify_sold",
                        )
                high_conf_ids.discard(lid)
                verified_present += 1

            gone_lids = [g["listing_id"] for g in gone_items]
            recent_cuts = fetch_recent_price_cuts_conn(conn, gone_lids, now_dt)
            batch_delist_accts = detect_batch_delist_accounts(gone_items, pool_q, bucket_q, recent_cuts)

            for g in gone_items:
                lid = g["listing_id"]
                primary = g["primary"]
                idx_dt = _parse_utc_iso(primary["indexed_at"])
                age_h = max(0.0, (now_dt - idx_dt).total_seconds() / 3600.0) if idx_dt is not None else float("inf")
                p40, p50 = bucket_q.get(g["bucket_key"], pool_q)
                acct_low = g["account_name"].strip().lower() if isinstance(g["account_name"], str) and g["account_name"].strip() else ""
                conf, est_sold = score_verified_gone_confidence(
                    has_buyout_fee=bool(primary["has_buyout_fee"]),
                    age_hours=age_h,
                    price_exalt=primary["price_exalt"],
                    p40=p40,
                    p50=p50,
                    had_recent_price_cut=lid in recent_cuts,
                    is_batch_delist=bool(acct_low and acct_low in batch_delist_accts and lid not in recent_cuts),
                )
                conn.execute(
                    "UPDATE listings SET lifecycle_status = 'gone_verified', gone_at = COALESCE(gone_at, ?), "
                    "gone_verified_at = ?, sold_confidence = ?, estimated_sold = ? "
                    f"WHERE {scope_sql} AND listing_id = ?",
                    (now_iso, now_iso, conf, est_sold, *scope_params, lid),
                )
                gone_lids_seen.add(lid)
                high_conf_ids.add(lid) if est_sold == 1 else high_conf_ids.discard(lid)
                verified_gone += 1

            repriced_ids = detect_and_link_repriced_conn(conn, search_id, now_iso)
            flipped_ids = detect_cross_account_flips_conn(conn, search_id, now_iso)
            high_conf_ids |= (flipped_ids & gone_lids_seen)

        return {
            "verified_present": verified_present,
            "verified_gone": verified_gone,
            "high_confidence_sold": len(high_conf_ids - repriced_ids),
            "repriced": len(repriced_ids),
        }

    def detect_and_link_repriced(self, search_id: str, now_iso: str, window_hours: float = 72.0) -> int:
        """Link gone/removed rows to active re-listings sharing item_name, seller, and rolls."""
        with self._lock, self._tx() as conn:
            return len(detect_and_link_repriced_conn(conn, search_id, now_iso, window_hours=window_hours))

    def detect_cross_account_flips(self, search_id: str, now_iso: str, window_hours: float = 72.0) -> int:
        """Upgrade `gone_verified` rows relisted by a different seller to 0.98 confidence."""
        with self._lock, self._tx() as conn:
            return len(detect_cross_account_flips_conn(conn, search_id, now_iso, window_hours=window_hours))

    def link_lifecycle_signals(self, search_id: str, now_iso: str, window_hours: float = 72.0) -> tuple[int, int]:
        """Run pool-aware reprice & cross-account flip linking in one transaction."""
        with self._lock, self._tx() as conn:
            rep = len(detect_and_link_repriced_conn(conn, search_id, now_iso, window_hours=window_hours))
            flips = len(detect_cross_account_flips_conn(conn, search_id, now_iso, window_hours=window_hours))
        return rep, flips

    def compute_listing_tts_bounds(
        self, search_id: str, listing_id: str
    ) -> dict[str, float | None]:
        """Return interval-censored TTS bounds (`tts_lower_hours`, `tts_upper_hours`)."""
        with self._lock, self._tx() as conn:
            row = conn.execute(
                "SELECT indexed_at, last_verified_at, gone_at FROM listings "
                "WHERE search_id = ? AND listing_id = ?",
                (search_id, listing_id),
            ).fetchone()
        if row is None:
            return {"tts_lower_hours": None, "tts_upper_hours": None}
        lower, upper = compute_tts_bounds(row["indexed_at"], row["last_verified_at"], row["gone_at"])
        return {"tts_lower_hours": lower, "tts_upper_hours": upper}

    def get_bucket_sales_velocity(
        self, search_id: str, league: str | None = None, item_group: str | None = None
    ) -> dict[str, dict[str, Any]]:
        """Compute per-bucket sales velocity (`sold_24h`, split verified/removed, median TTS/price)."""
        with self._lock, self._tx() as conn:
            return _compute_bucket_sales_velocity_conn(conn, search_id, league=league, item_group=item_group)
