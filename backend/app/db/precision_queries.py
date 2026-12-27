"""Closed-loop alert precision scorecard SQLite query helper."""

from __future__ import annotations

import sqlite3
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any

from app.db.repo_base import _parse_json_dict
from app.schemas import DriftStatus

from app.db.repo_base import _parse_utc_iso

_FAST_CLEAR_SECONDS = 6 * 3600.0
_UNSOLD_STALE_SECONDS = 24 * 3600.0
_TIER_ORDER: tuple[int, ...] = (3, 2, 1, 0)


def _pct(part: int, whole: int) -> float | None:
    if whole <= 0:
        return None
    return round((part / whole) * 100.0, 1)


def _empty_bucket() -> dict[str, Any]:
    return {
        "total": 0, "gone_count": 0, "verified_gone_count": 0,
        "estimated_sold_count": 0, "fast_clear_6h_count": 0, "unsold_24h_count": 0, "tts_hours": [],
    }


def _finalize_bucket(raw: dict[str, Any], *, tier: int | None = None, label: str | None = None) -> dict[str, Any]:
    total = int(raw["total"])
    gone_count = int(raw["gone_count"])
    estimated_sold_count = int(raw["estimated_sold_count"])
    fast_clear_6h_count = int(raw["fast_clear_6h_count"])
    unsold_24h_count = int(raw["unsold_24h_count"])
    tts_vals: list[float] = raw["tts_hours"]
    median_tts = round(float(statistics.median(tts_vals)), 2) if tts_vals else None

    out: dict[str, Any] = {}
    if tier is not None:
        out["tier"] = tier
    if label is not None:
        out["label"] = label
    out.update({
        "total": total,
        "gone_count": gone_count,
        "gone_pct": _pct(gone_count, total),
        "verified_gone_count": int(raw["verified_gone_count"]),
        "estimated_sold_count": estimated_sold_count,
        "estimated_sold_pct": _pct(estimated_sold_count, total),
        "fast_clear_6h_count": fast_clear_6h_count,
        "fast_clear_6h_pct": _pct(fast_clear_6h_count, total),
        "unsold_24h_count": unsold_24h_count,
        "unsold_24h_pct": _pct(unsold_24h_count, total),
        "median_tts_hours": median_tts,
    })
    return out


def _accumulate(bucket: dict[str, Any], *, is_gone: bool, is_verified: bool, is_est_sold: bool, is_fast_6h: bool, is_unsold_24h: bool, tts_hours: float | None) -> None:
    bucket["total"] += 1
    bucket["gone_count"] += int(is_gone)
    bucket["verified_gone_count"] += int(is_verified)
    bucket["estimated_sold_count"] += int(is_est_sold)
    bucket["fast_clear_6h_count"] += int(is_fast_6h)
    bucket["unsold_24h_count"] += int(is_unsold_24h)
    if tts_hours is not None:
        bucket["tts_hours"].append(tts_hours)


def query_alert_precision_scorecard(
    conn: sqlite3.Connection,
    window_days: int = 7,
    league: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute observational closed-loop alert precision metrics over recent live_events."""
    days = max(1, min(int(window_days), 365))
    ref_now = (now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc))
    cutoff_dt = ref_now - timedelta(days=days)
    # Pad SQL lower bound by 1 day to tolerate mixed ISO offset strings; exact cutoff runs in Python.
    sql_cutoff_iso = (cutoff_dt - timedelta(days=1)).isoformat()
    league_clean = league.strip() if isinstance(league, str) and league.strip() else None

    clauses = ["le.received_at >= ?"]
    params: list[Any] = [sql_cutoff_iso]
    if league_clean:
        clauses.append("LOWER(w.league) = LOWER(?)")
        params.append(league_clean)

    query = f"""
        SELECT
            le.search_id,
            le.listing_id,
            le.tier,
            le.received_at,
            l.gone_at,
            l.gone_verified_at,
            l.estimated_sold,
            l.indexed_at
        FROM live_events le
        INNER JOIN (
            SELECT search_id, listing_id, MAX(id) AS max_id
            FROM live_events
            WHERE received_at >= ?
            GROUP BY search_id, listing_id
        ) latest ON le.id = latest.max_id
        LEFT JOIN listings l
            ON l.search_id = le.search_id AND l.listing_id = le.listing_id
        INNER JOIN watchlists w
            ON w.search_id = le.search_id
        WHERE {' AND '.join(clauses)}
    """
    rows = conn.execute(query, [sql_cutoff_iso, *params]).fetchall()

    by_tier: dict[int, dict[str, Any]] = {t: _empty_bucket() for t in _TIER_ORDER}
    alerted = _empty_bucket()
    total_evaluated = 0

    for row in rows:
        received_dt = _parse_utc_iso(row["received_at"])
        if received_dt is None or received_dt < cutoff_dt:
            continue

        tier_val = int(row["tier"]) if row["tier"] is not None else 0
        tier_val = max(0, min(3, tier_val))

        gone_dt = _parse_utc_iso(row["gone_at"])
        verified_dt = _parse_utc_iso(row["gone_verified_at"])
        indexed_dt = _parse_utc_iso(row["indexed_at"])

        is_gone = gone_dt is not None
        is_verified = verified_dt is not None
        is_est_sold = bool(row["estimated_sold"])

        is_fast_6h = False
        if gone_dt is not None:
            clear_sec = (gone_dt - received_dt).total_seconds()
            is_fast_6h = 0.0 <= clear_sec <= _FAST_CLEAR_SECONDS

        age_since_recv = (ref_now - received_dt).total_seconds()
        is_unsold_24h = (not is_gone) and age_since_recv >= _UNSOLD_STALE_SECONDS

        tts_hours: float | None = None
        if gone_dt is not None and indexed_dt is not None:
            tts_sec = (gone_dt - indexed_dt).total_seconds()
            if tts_sec >= 0.0:
                tts_hours = tts_sec / 3600.0

        total_evaluated += 1
        flags = {
            "is_gone": is_gone, "is_verified": is_verified, "is_est_sold": is_est_sold,
            "is_fast_6h": is_fast_6h, "is_unsold_24h": is_unsold_24h, "tts_hours": tts_hours,
        }
        _accumulate(by_tier[tier_val], **flags)
        if tier_val >= 1:
            _accumulate(alerted, **flags)

    tiers_out = [_finalize_bucket(by_tier[t], tier=t) for t in _TIER_ORDER]
    alerted_out = _finalize_bucket(alerted, label="T1-T3 Alerted")

    note = (
        "Cleared/Est. Sold metrics are observational proxies (listings leaving trade may be sold, repriced, or delisted)."
    )
    if alerted["total"] == 0:
        note = "No Tier 1-3 alerted listings in this window yet. " + note
    elif alerted["total"] < 20:
        note = f"Small sample ({alerted['total']} alerted); treat rates as directional only. " + note

    return {
        "window_days": days,
        "league": league_clean,
        "total_evaluated": total_evaluated,
        "tiers": tiers_out,
        "alerted_summary": alerted_out,
        "note": note,
    }


def compute_drift_status_conn(
    conn: sqlite3.Connection,
    search_id: str,
    window: int = 40,
) -> DriftStatus:
    """Compute post-retrain live-hit drift without false alarms on discrete floor ties."""
    lim = max(1, int(window))
    ms = conn.execute(
        "SELECT trained_at FROM model_snapshots WHERE search_id = ? ORDER BY id DESC LIMIT 1",
        (search_id,),
    ).fetchone()
    trained_at = str(ms["trained_at"]) if (ms is not None and ms["trained_at"]) else None

    if trained_at:
        rows = conn.execute(
            """
            SELECT listed_exalt, model_floor_exalt, explanation_json
            FROM live_events
            WHERE search_id = ?
              AND received_at > ?
              AND listed_exalt IS NOT NULL
              AND model_floor_exalt IS NOT NULL
            ORDER BY id DESC
            LIMIT ?
            """,
            (search_id, trained_at, lim * 3),
        ).fetchall()
    else:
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
        return DriftStatus(sample_count=sample_count, below_p20_rate=None, drifted=False, reason=None)

    strictly_below = sum(1 for listed, floor in valid if listed < floor * 0.995) / sample_count
    at_or_below = sum(1 for listed, floor in valid if listed <= floor * 1.005) / sample_count

    if strictly_below > 0.45:
        return DriftStatus(
            sample_count=sample_count,
            below_p20_rate=round(strictly_below, 4),
            drifted=True,
            reason=(
                f"{strictly_below * 100:.0f}% of recent {sample_count} post-train hits undercut P20 floor "
                "(expected ~20%); market may have dropped."
            ),
        )
    if at_or_below < 0.05:
        return DriftStatus(
            sample_count=sample_count,
            below_p20_rate=round(at_or_below, 4),
            drifted=True,
            reason=(
                f"Only {at_or_below * 100:.0f}% of recent {sample_count} post-train hits are at/below P20 floor "
                "(expected ~20%); market may have risen."
            ),
        )
    return DriftStatus(sample_count=sample_count, below_p20_rate=round(strictly_below, 4), drifted=False, reason=None)
