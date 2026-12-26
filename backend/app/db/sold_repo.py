"""Sold-lifecycle verification, repricing detection, and bucket sales velocity mixin."""

from __future__ import annotations

import math
import sqlite3
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any

from app.db.price_history_repo import compute_tts_bounds, record_single_price_change_conn
from app.db.repo_base import _parse_json_dict, _parse_utc_iso
from app.features.corruption import is_shared_item_group
from app.ml.pareto_parse import make_bucket_key

_RECENT_WINDOW_HOURS = 336.0


def _linear_quantile(values: list[float], q: float) -> float:
    """Linear-interpolation quantile matching numpy.quantile(method='linear')."""
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    pos = max(0.0, min(1.0, q)) * (len(s) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (pos - lo) * (s[hi] - s[lo])


def _reprice_signature(
    league: str | None, item_group: str | None, feats: dict[str, Any], item_name: str | None = None
) -> tuple[str, str, str, str, int, int, bool, tuple[tuple[str, float], ...]] | None:
    acct = feats.get("account_name")
    if not league or not item_group or not isinstance(acct, str) or not acct.strip():
        return None
    raw_mods = feats.get("mod_values")
    mods = (
        tuple(sorted(
            (str(k), round(float(v), 6))
            for k, v in raw_mods.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
        ))
        if isinstance(raw_mods, dict) else ()
    )
    norm_name = str(item_name or feats.get("item_name") or "").strip().lower()
    return (
        str(league).strip().lower(), str(item_group), norm_name, acct.strip().lower(),
        int(feats.get("granted_skill_level") or 0), int(feats.get("socket_count") or 0),
        bool(feats.get("corrupted", False)), mods,
    )


def _compute_p40_threshold_conn(
    conn: sqlite3.Connection, search_id: str, league: str | None, item_group: str | None, now_dt: datetime
) -> float | None:
    """Return 40th percentile price_exalt across active/recent rows if >= 5 priced rows exist."""
    shared = is_shared_item_group(item_group) and bool(league)
    if shared:
        rows = conn.execute(
            "SELECT listing_id, price_exalt, gone_at FROM listings "
            "WHERE LOWER(league) = LOWER(?) AND item_group = ? AND fx_status = 'ok' "
            "AND price_exalt IS NOT NULL AND price_exalt > 0 AND COALESCE(lifecycle_status, 'active') != 'repriced' "
            "ORDER BY CASE WHEN gone_at IS NULL THEN 0 ELSE 1 END, last_seen_at DESC",
            (league, item_group),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT listing_id, price_exalt, gone_at FROM listings "
            "WHERE search_id = ? AND fx_status = 'ok' AND price_exalt IS NOT NULL AND price_exalt > 0 "
            "AND COALESCE(lifecycle_status, 'active') != 'repriced'",
            (search_id,),
        ).fetchall()

    cutoff = now_dt - timedelta(hours=_RECENT_WINDOW_HOURS)
    prices: list[float] = []
    seen_ids: set[str] = set()
    for r in rows:
        lid = str(r["listing_id"])
        if shared:
            if lid in seen_ids:
                continue
            seen_ids.add(lid)
        if r["gone_at"] is not None:
            gone_dt = _parse_utc_iso(r["gone_at"])
            if gone_dt is None or gone_dt < cutoff:
                continue
        px = float(r["price_exalt"])
        if math.isfinite(px) and px > 0.0:
            prices.append(px)
    return _linear_quantile(prices, 0.40) if len(prices) >= 5 else None


def _detect_and_link_repriced_conn(
    conn: sqlite3.Connection, search_id: str, now_iso: str, window_hours: float = 72.0
) -> set[str]:
    """Link gone/removed rows to active re-listings sharing item_name, seller, and rolls."""
    now_dt = _parse_utc_iso(now_iso) or datetime.now(timezone.utc)
    max_age_sec = max(0.0, float(window_hours)) * 3600.0
    gone_rows = conn.execute(
        "SELECT listing_id, league, item_group, item_name, gone_at, price_exalt, features_json FROM listings "
        "WHERE search_id = ? AND gone_at IS NOT NULL AND repriced_to_id IS NULL "
        "AND COALESCE(lifecycle_status, 'active') != 'repriced'",
        (search_id,),
    ).fetchall()
    if not gone_rows:
        return set()

    eligible: list[tuple[str, float | None, tuple[Any, ...]]] = []
    shared_pools: set[tuple[str, str]] = set()
    for r in gone_rows:
        gone_dt = _parse_utc_iso(r["gone_at"])
        if gone_dt is None or not (-300.0 <= (now_dt - gone_dt).total_seconds() <= max_age_sec):
            continue
        sig = _reprice_signature(r["league"], r["item_group"], _parse_json_dict(r["features_json"]), r["item_name"])
        if sig is None:
            continue
        px = float(r["price_exalt"]) if r["price_exalt"] is not None else None
        eligible.append((str(r["listing_id"]), px, sig))
        if is_shared_item_group(r["item_group"]) and r["league"]:
            shared_pools.add((str(r["league"]).lower(), str(r["item_group"])))
    if not eligible:
        return set()

    clauses = ["search_id = ?"]
    params: list[Any] = [search_id]
    for lg_low, ig in sorted(shared_pools):
        clauses.append("(LOWER(league) = ? AND item_group = ?)")
        params.extend((lg_low, ig))
    active_rows = conn.execute(
        "SELECT listing_id, league, item_group, item_name, price_exalt, features_json FROM listings "
        f"WHERE gone_at IS NULL AND ({' OR '.join(clauses)}) ORDER BY last_seen_at DESC",
        params,
    ).fetchall()

    by_sig: dict[tuple[Any, ...], list[tuple[str, float | None]]] = {}
    for ar in active_rows:
        sig = _reprice_signature(ar["league"], ar["item_group"], _parse_json_dict(ar["features_json"]), ar["item_name"])
        if sig is not None:
            apx = float(ar["price_exalt"]) if ar["price_exalt"] is not None else None
            by_sig.setdefault(sig, []).append((str(ar["listing_id"]), apx))

    updates: list[tuple[str, str, str]] = []
    matched_ids: set[str] = set()
    for g_lid, g_px, sig in eligible:
        if g_px is None:
            continue
        for a_lid, a_px in by_sig.get(sig, ()):
            if a_lid != g_lid and a_px is not None and not math.isclose(g_px, a_px, rel_tol=1e-9, abs_tol=1e-6):
                updates.append((a_lid, search_id, g_lid))
                matched_ids.add(g_lid)
                break
    if updates:
        conn.executemany(
            "UPDATE listings SET repriced_to_id = ?, lifecycle_status = 'repriced', "
            "sold_confidence = 0.0, estimated_sold = 0 WHERE search_id = ? AND listing_id = ?",
            updates,
        )
    return matched_ids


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
    """Repository mixin for sold verification, repricing links, and sales velocity."""

    def get_verify_candidates(self, search_id: str, limit: int = 40) -> list[dict[str, Any]]:
        """Return prioritized listings to verify against live trade2 API."""
        lim = int(limit)
        if lim <= 0:
            return []
        tier_hit = (
            "EXISTS (SELECT 1 FROM live_events le WHERE le.search_id = l.search_id "
            "AND le.listing_id = l.listing_id AND le.tier >= 1)"
        )
        with self._lock, self._tx() as conn:
            rows = conn.execute(
                "SELECT l.listing_id, l.search_id, l.lifecycle_status, l.price_exalt, l.indexed_at "
                f"FROM listings l WHERE l.search_id = ? AND (l.lifecycle_status = 'removed_fast' "
                f"OR (l.lifecycle_status NOT IN ('gone_verified', 'repriced') AND {tier_hit}) "
                "OR l.lifecycle_status = 'active') "
                f"ORDER BY CASE WHEN l.lifecycle_status = 'removed_fast' THEN 0 WHEN {tier_hit} THEN 1 ELSE 2 END ASC, "
                "CASE WHEN l.last_verified_at IS NULL THEN 0 ELSE 1 END ASC, l.last_verified_at ASC, l.last_seen_at ASC "
                "LIMIT ?",
                (search_id, lim),
            ).fetchall()
        return [
            {
                "listing_id": str(r["listing_id"]), "search_id": str(r["search_id"]),
                "query_id": str(r["search_id"]), "lifecycle_status": str(r["lifecycle_status"] or "active"),
                "price_exalt": r["price_exalt"], "indexed_at": r["indexed_at"],
            }
            for r in rows
        ]

    def apply_verify_sold_results(
        self, search_id: str, results: list[dict[str, Any]], now_iso: str
    ) -> dict[str, int]:
        """Persist present/gone verification results, score confidence, and detect repricing."""
        if not results:
            return {"verified_present": 0, "verified_gone": 0, "high_confidence_sold": 0, "repriced": 0}
        now_dt = _parse_utc_iso(now_iso) or datetime.now(timezone.utc)
        verified_present = verified_gone = 0
        high_conf_ids: set[str] = set()

        with self._lock, self._tx() as conn:
            wrow = conn.execute("SELECT league, item_group FROM watchlists WHERE search_id = ?", (search_id,)).fetchone()
            league = wrow["league"] if wrow is not None else None
            item_group = wrow["item_group"] if wrow is not None else None
            p40 = _compute_p40_threshold_conn(conn, search_id, league, item_group, now_dt)

            for item in results:
                lid = str(item.get("listing_id") or "").strip()
                if not lid:
                    continue
                existing = conn.execute(
                    "SELECT indexed_at, last_verified_at, has_buyout_fee, price_amount, price_currency, price_exalt "
                    "FROM listings WHERE search_id = ? AND listing_id = ?",
                    (search_id, lid),
                ).fetchone()
                if existing is None:
                    continue
                status = item.get("status")
                if status == "present":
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
                        "price_currency = COALESCE(?, price_currency) WHERE search_id = ? AND listing_id = ?",
                        (now_iso, now_iso, new_amt, new_cur, search_id, lid),
                    )
                    if new_amt is not None or new_cur is not None:
                        record_single_price_change_conn(
                            conn, search_id, lid,
                            existing["price_amount"], existing["price_currency"],
                            new_amt if new_amt is not None else existing["price_amount"],
                            new_cur if new_cur is not None else existing["price_currency"],
                            None, now_iso, "verify_sold",
                        )
                    high_conf_ids.discard(lid)
                    verified_present += 1
                elif status == "gone":
                    idx_dt = _parse_utc_iso(existing["indexed_at"])
                    age_h = max(0.0, (now_dt - idx_dt).total_seconds() / 3600.0) if idx_dt is not None else float("inf")
                    has_bo, px = bool(existing["has_buyout_fee"]), existing["price_exalt"]
                    px_ok = p40 is None or (px is not None and float(px) <= p40)
                    conf = 0.90 if (has_bo and age_h <= 6.0 and px_ok) else (0.65 if (has_bo and age_h <= 48.0) else 0.25)
                    est_sold = 1 if conf >= 0.55 else 0
                    conn.execute(
                        "UPDATE listings SET lifecycle_status = 'gone_verified', gone_at = COALESCE(gone_at, ?), "
                        "gone_verified_at = ?, sold_confidence = ?, estimated_sold = ? "
                        "WHERE search_id = ? AND listing_id = ?",
                        (now_iso, now_iso, conf, est_sold, search_id, lid),
                    )
                    high_conf_ids.add(lid) if est_sold == 1 else high_conf_ids.discard(lid)
                    verified_gone += 1

            repriced_ids = _detect_and_link_repriced_conn(conn, search_id, now_iso)

        return {
            "verified_present": verified_present,
            "verified_gone": verified_gone,
            "high_confidence_sold": len(high_conf_ids - repriced_ids),
            "repriced": len(repriced_ids),
        }

    def detect_and_link_repriced(self, search_id: str, now_iso: str, window_hours: float = 72.0) -> int:
        """Link gone/removed rows to active re-listings sharing item_name, seller, and rolls."""
        with self._lock, self._tx() as conn:
            return len(_detect_and_link_repriced_conn(conn, search_id, now_iso, window_hours=window_hours))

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
