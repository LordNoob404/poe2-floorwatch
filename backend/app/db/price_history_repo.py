"""Append-only listing price-history tracking and interval-censored TTS bounds."""

from __future__ import annotations

import math
import sqlite3
from typing import Any

from app.db.repo_base import _parse_utc_iso, _utc_now_iso

_CHUNK_SIZE = 500


def _to_finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _norm_currency(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    s = val.strip()
    return s if s else None


def _price_unchanged(
    prev: tuple[float | None, str | None] | None,
    new_amount: float,
    new_currency: str,
) -> bool:
    if prev is None:
        return False
    prev_amt, prev_cur = prev
    if prev_amt is None or prev_cur is None:
        return False
    return prev_cur.strip().lower() == new_currency.strip().lower() and math.isclose(
        float(prev_amt), new_amount, rel_tol=1e-9, abs_tol=1e-6
    )


def fetch_existing_prices_conn(
    conn: sqlite3.Connection,
    search_id: str,
    listing_ids: list[str],
) -> dict[str, tuple[float | None, str | None]]:
    """Load current `(price_amount, price_currency)` for the given listing IDs."""
    unique_ids = list(dict.fromkeys(str(lid) for lid in listing_ids if lid))
    if not unique_ids:
        return {}
    out: dict[str, tuple[float | None, str | None]] = {}
    for i in range(0, len(unique_ids), _CHUNK_SIZE):
        chunk = unique_ids[i : i + _CHUNK_SIZE]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT listing_id, price_amount, price_currency FROM listings "
            f"WHERE search_id = ? AND listing_id IN ({placeholders})",
            [search_id, *chunk],
        ).fetchall()
        for r in rows:
            out[str(r["listing_id"])] = (
                _to_finite_float(r["price_amount"]),
                _norm_currency(r["price_currency"]),
            )
    return out


def record_price_changes_conn(
    conn: sqlite3.Connection,
    search_id: str,
    rows: list[dict[str, Any]],
    prev_prices: dict[str, tuple[float | None, str | None]],
    now_iso: str,
) -> int:
    """Append price-history rows only for first inserts or actual price/currency changes."""
    inserts: list[tuple[str, str, float, str, float | None, str, str]] = []
    for r in rows:
        lid = str(r.get("listing_id") or "").strip()
        new_amt = _to_finite_float(r.get("price_amount"))
        new_cur = _norm_currency(r.get("price_currency"))
        if not lid or new_amt is None or new_cur is None:
            continue
        prev = prev_prices.get(lid)
        if _price_unchanged(prev, new_amt, new_cur):
            continue
        price_exalt = _to_finite_float(r.get("price_exalt"))
        observed_at = str(r.get("last_seen_at") or r.get("first_seen_at") or now_iso)
        source = str(r.get("source") or "bootstrap")
        inserts.append((search_id, lid, new_amt, new_cur, price_exalt, observed_at, source))
        prev_prices[lid] = (new_amt, new_cur)

    if inserts:
        conn.executemany(
            "INSERT INTO listing_price_history ("
            "search_id, listing_id, price_amount, price_currency, price_exalt, observed_at, source"
            ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            inserts,
        )
    return len(inserts)


def record_single_price_change_conn(
    conn: sqlite3.Connection,
    search_id: str,
    listing_id: str,
    prev_amount: Any,
    prev_currency: Any,
    new_amount: Any,
    new_currency: Any,
    price_exalt: Any,
    observed_at: str,
    source: str,
) -> bool:
    """Append one price-history row when `(new_amount, new_currency)` differs from prior."""
    amt = _to_finite_float(new_amount)
    cur = _norm_currency(new_currency)
    if not listing_id or amt is None or cur is None:
        return False
    prev = (_to_finite_float(prev_amount), _norm_currency(prev_currency))
    if _price_unchanged(prev, amt, cur):
        return False
    conn.execute(
        "INSERT INTO listing_price_history ("
        "search_id, listing_id, price_amount, price_currency, price_exalt, observed_at, source"
        ") VALUES (?, ?, ?, ?, ?, ?, ?)",
        (search_id, listing_id, amt, cur, _to_finite_float(price_exalt), observed_at, source),
    )
    return True


def compute_tts_bounds(
    indexed_at: str | None,
    last_verified_at: str | None,
    gone_at: str | None,
) -> tuple[float | None, float | None]:
    """Compute interval-censored time-to-sell bounds `(tts_lower_hours, tts_upper_hours)`."""
    idx_dt = _parse_utc_iso(indexed_at)
    if idx_dt is None:
        return (None, None)
    lv_dt = _parse_utc_iso(last_verified_at)
    gone_dt = _parse_utc_iso(gone_at)
    lower = max(0.0, (lv_dt - idx_dt).total_seconds() / 3600.0) if lv_dt is not None else None
    upper = max(0.0, (gone_dt - idx_dt).total_seconds() / 3600.0) if gone_dt is not None else None
    return (lower, upper)


def summarize_price_history(history: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute price-drop count, initial/latest Exalt prices, and total drop percentage."""
    drops = 0
    for prev, curr in zip(history, history[1:]):
        prev_ex = _to_finite_float(prev.get("price_exalt"))
        curr_ex = _to_finite_float(curr.get("price_exalt"))
        if prev_ex is not None and curr_ex is not None and prev_ex > 0.0 and curr_ex > 0.0:
            if curr_ex < prev_ex - 1e-6:
                drops += 1
            continue
        p_cur = _norm_currency(prev.get("price_currency"))
        c_cur = _norm_currency(curr.get("price_currency"))
        p_amt = _to_finite_float(prev.get("price_amount"))
        c_amt = _to_finite_float(curr.get("price_amount"))
        if p_cur and c_cur and p_cur.lower() == c_cur.lower() and p_amt is not None and c_amt is not None:
            if c_amt < p_amt - 1e-6:
                drops += 1

    exalt_vals = [
        v for h in history if (v := _to_finite_float(h.get("price_exalt"))) is not None and v > 0.0
    ]
    initial_ex = exalt_vals[0] if exalt_vals else None
    latest_ex = exalt_vals[-1] if exalt_vals else None
    total_drop_pct: float | None = None
    if initial_ex is not None and latest_ex is not None and initial_ex > 0.0:
        total_drop_pct = round(((initial_ex - latest_ex) / initial_ex) * 100.0, 2)

    return {
        "price_drops_count": drops,
        "initial_price_exalt": initial_ex,
        "latest_price_exalt": latest_ex,
        "total_drop_pct": total_drop_pct,
    }


def fetch_price_cut_summaries_conn(
    conn: sqlite3.Connection, listing_ids: list[str]
) -> dict[str, dict[str, Any]]:
    """Batch-load price-drop summaries from `listing_price_history` for visible feed IDs."""
    unique_ids = list(dict.fromkeys(str(lid) for lid in listing_ids if lid))
    if not unique_ids:
        return {}
    by_lid: dict[str, list[dict[str, Any]]] = {}
    for i in range(0, len(unique_ids), _CHUNK_SIZE):
        chunk = unique_ids[i : i + _CHUNK_SIZE]
        ph = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT listing_id, price_amount, price_currency, price_exalt, observed_at "
            f"FROM listing_price_history WHERE listing_id IN ({ph}) ORDER BY observed_at ASC, id ASC",
            chunk,
        ).fetchall()
        for r in rows:
            by_lid.setdefault(str(r["listing_id"]), []).append(dict(r))

    out: dict[str, dict[str, Any]] = {}
    for lid, hist in by_lid.items():
        if len(hist) < 2:
            continue
        summary = summarize_price_history(hist)
        if summary["price_drops_count"] > 0:
            out[lid] = summary
    return out


class PriceHistoryRepoMixin:
    """Repository mixin providing append-only listing price history queries."""

    def get_listing_price_history(
        self, listing_id: str, search_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Return chronological price-history rows for `listing_id`."""
        with self._lock, self._tx() as conn:
            if search_id:
                rows = conn.execute(
                    "SELECT id, search_id, listing_id, price_amount, price_currency, "
                    "price_exalt, observed_at, source FROM listing_price_history "
                    "WHERE listing_id = ? AND search_id = ? ORDER BY observed_at ASC, id ASC",
                    (listing_id, search_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, search_id, listing_id, price_amount, price_currency, "
                    "price_exalt, observed_at, source FROM listing_price_history "
                    "WHERE listing_id = ? ORDER BY observed_at ASC, id ASC",
                    (listing_id,),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_listing_price_history_summary(
        self, listing_id: str, search_id: str | None = None
    ) -> dict[str, Any]:
        """Return chronological price history plus drop count and total drop percent."""
        history = self.get_listing_price_history(listing_id, search_id=search_id)
        summary = summarize_price_history(history)
        return {"listing_id": listing_id, "history": history, **summary}

    def record_listing_price(
        self,
        search_id: str,
        listing_id: str,
        price_amount: float,
        price_currency: str,
        price_exalt: float | None = None,
        observed_at: str | None = None,
        source: str = "manual",
    ) -> bool:
        """Append a price-history observation only if different from the latest stored row."""
        obs = observed_at or _utc_now_iso()
        with self._lock, self._tx() as conn:
            last = conn.execute(
                "SELECT price_amount, price_currency FROM listing_price_history "
                "WHERE search_id = ? AND listing_id = ? ORDER BY observed_at DESC, id DESC LIMIT 1",
                (search_id, listing_id),
            ).fetchone()
            prev_amt = last["price_amount"] if last is not None else None
            prev_cur = last["price_currency"] if last is not None else None
            return record_single_price_change_conn(
                conn, search_id, listing_id, prev_amt, prev_cur,
                price_amount, price_currency, price_exalt, obs, source,
            )
