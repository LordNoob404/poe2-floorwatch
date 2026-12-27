"""Pure signal extraction, reprice/flip linking, and #1-vs-#3 sold confidence scoring."""

from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from app.db.price_history_repo import summarize_price_history
from app.db.repo_base import _parse_json_dict, _parse_utc_iso
from app.features.corruption import is_shared_item_group
from app.ml.pareto_parse import make_bucket_key

_RECENT_WINDOW_HOURS = 336.0
_BATCH_DELIST_MIN_COUNT = 3
_OVERPRICED_MULT = 1.5
_MIN_FLIP_ENTROPY_MODS = 3


def linear_quantile(values: list[float], q: float) -> float:
    """Linear-interpolation quantile matching numpy.quantile(method='linear')."""
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    pos = max(0.0, min(1.0, q)) * (len(s) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (pos - lo) * (s[hi] - s[lo])


def _norm_mods(feats: dict[str, Any]) -> tuple[tuple[str, float], ...]:
    raw_mods = feats.get("mod_values")
    if not isinstance(raw_mods, dict):
        return ()
    return tuple(sorted(
        (str(k), round(float(v), 6))
        for k, v in raw_mods.items()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
    ))


def _norm_enchants(feats: dict[str, Any]) -> tuple[str, ...]:
    raw_enc = feats.get("enchant_hashes")
    if not isinstance(raw_enc, list):
        return ()
    return tuple(sorted(str(x) for x in raw_enc if x))


def _bucket_key_from_feats(feats: dict[str, Any]) -> str:
    encs = list(_norm_enchants(feats))
    return make_bucket_key(
        int(feats.get("granted_skill_level") or 0),
        int(feats.get("socket_count") or 0),
        bool(feats.get("corrupted", False)),
        encs,
    )


def reprice_signature(
    league: str | None, item_group: str | None, feats: dict[str, Any], item_name: str | None = None
) -> tuple[Any, ...] | None:
    """Same-seller item fingerprint for catching move-and-relist (#2)."""
    acct = feats.get("account_name")
    if not league or not item_group or not isinstance(acct, str) or not acct.strip():
        return None
    norm_name = str(item_name or feats.get("item_name") or "").strip().lower()
    return (
        str(league).strip().lower(), str(item_group), norm_name, acct.strip().lower(),
        int(feats.get("ilvl") or 0), int(feats.get("quality") or 0),
        int(feats.get("granted_skill_level") or 0), int(feats.get("socket_count") or 0),
        bool(feats.get("corrupted", False)), _norm_enchants(feats), _norm_mods(feats),
    )


def cross_account_flip_fingerprint(
    league: str | None, item_group: str | None, feats: dict[str, Any], item_name: str | None = None
) -> tuple[Any, ...] | None:
    """High-entropy account-agnostic fingerprint for catching flipper resales (#1 proof)."""
    if not league or not item_group or feats.get("identified") is False:
        return None
    ilvl = int(feats.get("ilvl") or 0)
    if ilvl <= 0:
        return None
    mods = _norm_mods(feats)
    enchants = _norm_enchants(feats)
    corr = bool(feats.get("corrupted", False))
    if len(mods) < _MIN_FLIP_ENTROPY_MODS and not (corr and enchants and len(mods) >= 2):
        return None
    norm_name = str(item_name or feats.get("item_name") or "").strip().lower()
    return (
        str(league).strip().lower(), str(item_group), norm_name, ilvl,
        int(feats.get("quality") or 0), int(feats.get("granted_skill_level") or 0),
        int(feats.get("socket_count") or 0), corr, enchants, mods,
    )


def compute_pool_price_quantiles_conn(
    conn: sqlite3.Connection, search_id: str, league: str | None, item_group: str | None, now_dt: datetime
) -> tuple[tuple[float | None, float | None], dict[str, tuple[float, float]]]:
    """Return pool-wide `(p40, p50)` and per-bucket `(p40, p50)` over recent non-repriced rows."""
    shared = is_shared_item_group(item_group) and bool(league)
    where_sql = "LOWER(league) = LOWER(?) AND item_group = ?" if shared else "search_id = ?"
    params: tuple[Any, ...] = (league, item_group) if shared else (search_id,)
    rows = conn.execute(
        f"SELECT listing_id, price_exalt, gone_at, features_json FROM listings "
        f"WHERE {where_sql} AND fx_status = 'ok' AND price_exalt IS NOT NULL AND price_exalt > 0 "
        "AND COALESCE(lifecycle_status, 'active') != 'repriced' "
        "ORDER BY CASE WHEN gone_at IS NULL THEN 0 ELSE 1 END, last_seen_at DESC",
        params,
    ).fetchall()

    cutoff = now_dt - timedelta(hours=_RECENT_WINDOW_HOURS)
    pool_prices: list[float] = []
    bucket_prices: dict[str, list[float]] = {}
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
        if not (math.isfinite(px) and px > 0.0):
            continue
        pool_prices.append(px)
        bkey = _bucket_key_from_feats(_parse_json_dict(r["features_json"]))
        bucket_prices.setdefault(bkey, []).append(px)

    pool_q = (
        (linear_quantile(pool_prices, 0.40), linear_quantile(pool_prices, 0.50))
        if len(pool_prices) >= 5 else (None, None)
    )
    bucket_q = {
        bk: (linear_quantile(vals, 0.40), linear_quantile(vals, 0.50))
        for bk, vals in bucket_prices.items()
        if len(vals) >= 5
    }
    return pool_q, bucket_q


def fetch_recent_price_cuts_conn(
    conn: sqlite3.Connection, listing_ids: list[str], now_dt: datetime, max_cut_age_hours: float = 24.0
) -> dict[str, dict[str, Any]]:
    """Return listings that had a confirmed price drop within `max_cut_age_hours` of `now_dt`."""
    unique_ids = list(dict.fromkeys(str(lid) for lid in listing_ids if lid))
    if not unique_ids:
        return {}
    by_lid: dict[str, list[dict[str, Any]]] = {}
    for i in range(0, len(unique_ids), 400):
        chunk = unique_ids[i : i + 400]
        ph = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT listing_id, price_amount, price_currency, price_exalt, observed_at "
            f"FROM listing_price_history WHERE listing_id IN ({ph}) ORDER BY observed_at ASC, id ASC",
            chunk,
        ).fetchall()
        for r in rows:
            by_lid.setdefault(str(r["listing_id"]), []).append(dict(r))

    cuts: dict[str, dict[str, Any]] = {}
    for lid, hist in by_lid.items():
        if len(hist) < 2:
            continue
        summary = summarize_price_history(hist)
        if summary["price_drops_count"] <= 0:
            continue
        last_dt = _parse_utc_iso(hist[-1].get("observed_at"))
        if last_dt is not None:
            age_h = (now_dt - last_dt).total_seconds() / 3600.0
            if -0.25 <= age_h <= max_cut_age_hours:
                cuts[lid] = summary
    return cuts


def detect_batch_delist_accounts(
    gone_items: list[dict[str, Any]],
    pool_q: tuple[float | None, float | None],
    bucket_q: dict[str, tuple[float, float]],
    recent_cuts: dict[str, dict[str, Any]],
) -> set[str]:
    """Identify sellers clearing >= 3 above-P40 listings simultaneously (non-sale #3 signal)."""
    counts: dict[str, int] = {}
    for item in gone_items:
        acct = item.get("account_name")
        if not isinstance(acct, str) or not acct.strip():
            continue
        if item["listing_id"] in recent_cuts:
            continue
        p40, _ = bucket_q.get(item["bucket_key"], pool_q)
        px = item.get("price_exalt")
        if p40 is not None and px is not None and float(px) <= p40:
            continue
        key = acct.strip().lower()
        counts[key] = counts.get(key, 0) + 1
    return {acct for acct, n in counts.items() if n >= _BATCH_DELIST_MIN_COUNT}


def score_verified_gone_confidence(
    *,
    has_buyout_fee: bool,
    age_hours: float,
    price_exalt: float | None,
    p40: float | None,
    p50: float | None,
    had_recent_price_cut: bool = False,
    is_batch_delist: bool = False,
    is_flip_confirmed: bool = False,
) -> tuple[float, int]:
    """Classify `/fetch/`-verified disappearance into `(sold_confidence, estimated_sold)`."""
    if is_flip_confirmed:
        return 0.98, 1
    if is_batch_delist:
        return 0.20, 0
    if has_buyout_fee and had_recent_price_cut:
        return 0.95, 1
    overpriced = p50 is not None and price_exalt is not None and float(price_exalt) > p50 * _OVERPRICED_MULT
    if has_buyout_fee and age_hours <= 6.0 and (p40 is None or (price_exalt is not None and float(price_exalt) <= p40)):
        return 0.90, 1
    if has_buyout_fee and age_hours <= 48.0:
        if overpriced:
            return 0.35, 0
        return 0.65, 1
    if overpriced:
        return 0.15, 0
    return 0.25, 0


def _resolve_pool_scope(
    conn: sqlite3.Connection, search_id: str
) -> tuple[str | None, str | None, bool]:
    wrow = conn.execute(
        "SELECT league, item_group FROM watchlists WHERE search_id = ?", (search_id,)
    ).fetchone()
    if wrow is None:
        return None, None, False
    league, item_group = wrow["league"], wrow["item_group"]
    return league, item_group, bool(is_shared_item_group(item_group) and league)


def detect_and_link_repriced_conn(
    conn: sqlite3.Connection, search_id: str, now_iso: str, window_hours: float = 72.0
) -> set[str]:
    """Link gone/removed rows to active re-listings sharing seller and item fingerprint."""
    now_dt = _parse_utc_iso(now_iso) or datetime.now(timezone.utc)
    max_age_sec = max(0.0, float(window_hours)) * 3600.0
    league, item_group, shared = _resolve_pool_scope(conn, search_id)
    scope_sql = "LOWER(league) = LOWER(?) AND item_group = ?" if shared else "search_id = ?"
    scope_params: tuple[Any, ...] = (league, item_group) if shared else (search_id,)

    gone_rows = conn.execute(
        f"SELECT listing_id, search_id, league, item_group, item_name, gone_at, price_exalt, features_json "
        f"FROM listings WHERE {scope_sql} AND gone_at IS NOT NULL AND repriced_to_id IS NULL "
        "AND COALESCE(lifecycle_status, 'active') != 'repriced'",
        scope_params,
    ).fetchall()
    if not gone_rows:
        return set()

    eligible: list[tuple[str, str, float | None, datetime, tuple[Any, ...]]] = []
    shared_pools: set[tuple[str, str]] = set()
    for r in gone_rows:
        gone_dt = _parse_utc_iso(r["gone_at"])
        if gone_dt is None or not (-300.0 <= (now_dt - gone_dt).total_seconds() <= max_age_sec):
            continue
        sig = reprice_signature(r["league"], r["item_group"], _parse_json_dict(r["features_json"]), r["item_name"])
        if sig is None:
            continue
        px = float(r["price_exalt"]) if r["price_exalt"] is not None else None
        eligible.append((str(r["listing_id"]), str(r["search_id"]), px, gone_dt, sig))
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
        "SELECT listing_id, league, item_group, item_name, indexed_at, first_seen_at, price_exalt, features_json FROM listings "
        f"WHERE gone_at IS NULL AND ({' OR '.join(clauses)}) ORDER BY last_seen_at DESC",
        params,
    ).fetchall()

    by_sig: dict[tuple[Any, ...], list[tuple[str, float | None, datetime | None]]] = {}
    for ar in active_rows:
        sig = reprice_signature(ar["league"], ar["item_group"], _parse_json_dict(ar["features_json"]), ar["item_name"])
        if sig is not None:
            apx = float(ar["price_exalt"]) if ar["price_exalt"] is not None else None
            a_dt = _parse_utc_iso(ar["indexed_at"]) or _parse_utc_iso(ar["first_seen_at"])
            by_sig.setdefault(sig, []).append((str(ar["listing_id"]), apx, a_dt))

    updates: list[tuple[str, str, str]] = []
    matched_ids: set[str] = set()
    for g_lid, g_sid, g_px, g_gone_dt, sig in eligible:
        if g_px is None:
            continue
        for a_lid, a_px, a_dt in by_sig.get(sig, ()):
            if a_lid != g_lid and a_px is not None and not math.isclose(g_px, a_px, rel_tol=1e-9, abs_tol=1e-6):
                if a_dt is not None and a_dt < g_gone_dt - timedelta(minutes=15):
                    continue
                updates.append((a_lid, g_sid, g_lid))
                matched_ids.add(g_lid)
                break
    if updates:
        conn.executemany(
            "UPDATE listings SET repriced_to_id = ?, lifecycle_status = 'repriced', "
            "sold_confidence = 0.0, estimated_sold = 0 WHERE search_id = ? AND listing_id = ?",
            updates,
        )
    return matched_ids


def detect_cross_account_flips_conn(
    conn: sqlite3.Connection, search_id: str, now_iso: str, window_hours: float = 72.0
) -> set[str]:
    """Upgrade `gone_verified` rows to 0.98 confidence when a different seller relists the exact item."""
    now_dt = _parse_utc_iso(now_iso) or datetime.now(timezone.utc)
    max_age_sec = max(0.0, float(window_hours)) * 3600.0
    league, item_group, shared = _resolve_pool_scope(conn, search_id)
    scope_sql = "LOWER(league) = LOWER(?) AND item_group = ?" if shared else "search_id = ?"
    scope_params: tuple[Any, ...] = (league, item_group) if shared else (search_id,)

    gone_rows = conn.execute(
        f"SELECT listing_id, search_id, league, item_group, item_name, indexed_at, gone_at, "
        f"sold_confidence, features_json FROM listings WHERE {scope_sql} "
        "AND lifecycle_status = 'gone_verified' AND repriced_to_id IS NULL "
        "AND COALESCE(sold_confidence, 0.0) < 0.98",
        scope_params,
    ).fetchall()
    if not gone_rows:
        return set()

    eligible: list[tuple[str, str, str, datetime, tuple[Any, ...]]] = []
    for r in gone_rows:
        gone_dt = _parse_utc_iso(r["gone_at"])
        if gone_dt is None or not (-300.0 <= (now_dt - gone_dt).total_seconds() <= max_age_sec):
            continue
        feats = _parse_json_dict(r["features_json"])
        acct = feats.get("account_name")
        if not isinstance(acct, str) or not acct.strip():
            continue
        fp = cross_account_flip_fingerprint(r["league"], r["item_group"], feats, r["item_name"])
        if fp is None:
            continue
        eligible.append((str(r["listing_id"]), str(r["search_id"]), acct.strip().lower(), gone_dt, fp))
    if not eligible:
        return set()

    active_rows = conn.execute(
        f"SELECT listing_id, league, item_group, item_name, indexed_at, first_seen_at, features_json "
        f"FROM listings WHERE {scope_sql} AND gone_at IS NULL",
        scope_params,
    ).fetchall()
    by_fp: dict[tuple[Any, ...], list[tuple[str, str, datetime | None]]] = {}
    for ar in active_rows:
        feats = _parse_json_dict(ar["features_json"])
        acct = feats.get("account_name")
        if not isinstance(acct, str) or not acct.strip():
            continue
        fp = cross_account_flip_fingerprint(ar["league"], ar["item_group"], feats, ar["item_name"])
        if fp is not None:
            a_dt = _parse_utc_iso(ar["indexed_at"]) or _parse_utc_iso(ar["first_seen_at"])
            by_fp.setdefault(fp, []).append((str(ar["listing_id"]), acct.strip().lower(), a_dt))

    updates: list[tuple[str, str]] = []
    flipped_ids: set[str] = set()
    for g_lid, g_sid, g_acct, g_gone_dt, fp in eligible:
        cands = by_fp.get(fp, ())
        if len(cands) > 2:
            continue
        for a_lid, a_acct, a_dt in cands:
            if a_lid != g_lid and a_acct != g_acct and (a_dt is not None and a_dt >= g_gone_dt - timedelta(minutes=15)):
                updates.append((g_sid, g_lid))
                flipped_ids.add(g_lid)
                break
    if updates:
        conn.executemany(
            "UPDATE listings SET sold_confidence = 0.98, estimated_sold = 1 "
            "WHERE search_id = ? AND listing_id = ? AND lifecycle_status = 'gone_verified'",
            updates,
        )
    return flipped_ids
