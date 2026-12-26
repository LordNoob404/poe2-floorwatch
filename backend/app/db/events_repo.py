"""Live-events persistence, alert deduplication, drift, and pruning mixin."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from app.db.database import optimize_db
from app.db.precision_queries import query_alert_precision_scorecard
from app.db.repo_base import _format_raw_price, _parse_json_dict
from app.features.corruption import is_shared_item_group
from app.schemas import DriftStatus, FloorAttribution, ModRollSummary, ScoredHit


_UPSERT_LIVE_EVENT_SQL = """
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
"""


class EventsRepoMixin:
    """Repository mixin managing live_events storage, dedup, drift, and pruning."""

    def get_last_alerted_price(self, search_id: str, listing_id: str) -> float | None:
        with self._lock, self._tx() as conn:
            row = conn.execute(
                "SELECT listed_exalt FROM live_events "
                "WHERE search_id = ? AND listing_id = ? AND alert_dispatched = 1 AND listed_exalt IS NOT NULL "
                "ORDER BY id DESC LIMIT 1",
                (search_id, listing_id),
            ).fetchone()
            return float(row["listed_exalt"]) if row is not None and row["listed_exalt"] is not None else None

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
        return {str(r["listing_id"]): float(r["listed_exalt"]) for r in rows if r["listed_exalt"] is not None}

    def get_pool_last_alerted_prices(self, league: str, item_group: str, listing_ids: list[str]) -> dict[str, float]:
        """Deduplicate alerts across sibling searches sharing `(league, item_group)`."""
        unique_ids = list(dict.fromkeys(lid for lid in listing_ids if lid))
        if not unique_ids or not is_shared_item_group(item_group):
            return {}
        placeholders = ",".join("?" for _ in unique_ids)
        query = (
            "SELECT le.listing_id, le.listed_exalt FROM live_events le "
            "INNER JOIN (SELECT le2.listing_id, MAX(le2.id) AS max_id FROM live_events le2 "
            "INNER JOIN watchlists w ON w.search_id = le2.search_id "
            f"WHERE LOWER(w.league) = LOWER(?) AND w.item_group = ? AND le2.alert_dispatched = 1 "
            f"AND le2.listed_exalt IS NOT NULL AND le2.listing_id IN ({placeholders}) GROUP BY le2.listing_id) latest "
            "ON le.id = latest.max_id"
        )
        with self._lock, self._tx() as conn:
            rows = conn.execute(query, [league, item_group, *unique_ids]).fetchall()
        return {str(r["listing_id"]): float(r["listed_exalt"]) for r in rows if r["listed_exalt"] is not None}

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
            "indexed_at": hit.indexed_at,
            "listing_age_hours": hit.listing_age_hours,
            "identified": bool(hit.identified),
            "corrupted": bool(hit.corrupted),
            "socket_count": int(hit.socket_count or 0),
            "quality": int(hit.quality or 0),
            "ilvl": int(hit.ilvl or 0),
            "granted_skill_level": int(hit.granted_skill_level or 0),
            "rune_mods": list(hit.rune_mods or []),
            "account_name": hit.account_name,
            "direct_trade_url": hit.direct_trade_url,
            "broad_seller_url": hit.broad_seller_url,
            "empty_socket_count": int(hit.empty_socket_count or 0),
            "filled_socket_count": int(hit.filled_socket_count or 0),
            "socketed_rune_names": list(hit.socketed_rune_names or []),
            "socketed_gem_details": list(hit.socketed_gem_details or []),
            "socketed_value_exalt": hit.socketed_value_exalt,
            "net_price_exalt": hit.net_price_exalt,
            "player_fit_score": hit.player_fit_score,
            "desired_roll_top_pct": hit.desired_roll_top_pct,
            "meets_desired_mins": hit.meets_desired_mins,
            "confidence_score": hit.confidence_score,
            "confidence_band": hit.confidence_band,
            "confidence_reasons": list(hit.confidence_reasons or []),
            "focus_mode_active": bool(hit.focus_mode_active),
            "floor_attribution": hit.floor_attribution.model_dump() if hit.floor_attribution is not None else None,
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
        self, hit: ScoredHit, price_amount: float | None, price_currency: str | None,
        alert_dispatched: bool, explanation: dict[str, Any] | None = None,
    ) -> bool:
        params = self._build_live_event_params(hit, price_amount, price_currency, alert_dispatched, explanation)
        with self._lock, self._tx() as conn:
            return conn.execute(_UPSERT_LIVE_EVENT_SQL, params).rowcount > 0

    def save_live_events(self, records: list[tuple[ScoredHit, float | None, str | None, bool]]) -> int:
        """Batch upsert live events in a single transaction without alert-dedup loss."""
        if not records:
            return 0
        params = [self._build_live_event_params(h, pa, pc, ad) for h, pa, pc, ad in records]
        with self._lock, self._tx() as conn:
            cur = conn.executemany(_UPSERT_LIVE_EVENT_SQL, params)
            return int(cur.rowcount) if cur.rowcount is not None and cur.rowcount >= 0 else len(params)

    def list_events(
        self,
        search_id: str | None = None,
        min_tier: int = 0,
        limit: int = 100,
        item_name: str | None = None,
        league: str | None = None,
    ) -> list[ScoredHit]:
        clauses = ["le.tier >= ?"]
        params: list[Any] = [int(min_tier)]
        if search_id:
            clauses.append("le.search_id = ?")
            params.append(search_id)
        if item_name:
            clauses.append("LOWER(le.item_name) = LOWER(?)")
            params.append(item_name.strip())
        join_sql = ""
        league_clean = league.strip() if isinstance(league, str) else ""
        if league_clean:
            join_sql = "INNER JOIN watchlists w ON w.search_id = le.search_id"
            clauses.append("LOWER(w.league) = LOWER(?)")
            params.append(league_clean)
        lim = max(1, int(limit))
        dedupe_cross_search = not bool(search_id)
        fetch_limit = max(lim * 3, lim) if dedupe_cross_search else lim
        params.append(fetch_limit)

        query = f"""
            SELECT
                le.id, le.search_id, le.listing_id, le.item_name, le.received_at,
                le.price_amount, le.price_currency, le.listed_exalt,
                le.pareto_floor_exalt, le.model_floor_exalt, le.effective_floor_exalt,
                le.discount_pct, le.abs_savings_exalt, le.roll_top_pct,
                le.tier, le.alert_dispatched, le.explanation_json
            FROM live_events le
            {join_sql}
            WHERE {' AND '.join(clauses)}
            ORDER BY le.id DESC
            LIMIT ?
        """
        with self._lock, self._tx() as conn:
            rows = conn.execute(query, params).fetchall()

        hits: list[ScoredHit] = []
        seen_cross: set[tuple[str, Any, Any]] = set()
        for r in rows:
            if dedupe_cross_search:
                dedup_key = (str(r["listing_id"]), r["price_amount"], r["price_currency"])
                if dedup_key in seen_cross:
                    continue
                seen_cross.add(dedup_key)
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
                    indexed_at=exp.get("indexed_at"),
                    listing_age_hours=exp.get("listing_age_hours"),
                    identified=bool(exp.get("identified", True)),
                    corrupted=bool(exp.get("corrupted", False)),
                    socket_count=int(exp.get("socket_count") or 0),
                    quality=int(exp.get("quality") or 0),
                    ilvl=int(exp.get("ilvl") or 0),
                    granted_skill_level=int(exp.get("granted_skill_level") or 0),
                    rune_mods=list(exp.get("rune_mods") or []),
                    account_name=exp.get("account_name"),
                    direct_trade_url=exp.get("direct_trade_url"),
                    broad_seller_url=exp.get("broad_seller_url"),
                    empty_socket_count=int(exp.get("empty_socket_count") or 0),
                    filled_socket_count=int(exp.get("filled_socket_count") or 0),
                    socketed_rune_names=list(exp.get("socketed_rune_names") or []),
                    socketed_gem_details=list(exp.get("socketed_gem_details") or []),
                    socketed_value_exalt=exp.get("socketed_value_exalt"),
                    net_price_exalt=exp.get("net_price_exalt"),
                    player_fit_score=exp.get("player_fit_score"),
                    desired_roll_top_pct=exp.get("desired_roll_top_pct"),
                    meets_desired_mins=exp.get("meets_desired_mins"),
                    confidence_score=exp.get("confidence_score"),
                    confidence_band=exp.get("confidence_band") if exp.get("confidence_band") in ("high", "medium", "low") else None,
                    confidence_reasons=list(exp.get("confidence_reasons") or []),
                    focus_mode_active=bool(exp.get("focus_mode_active", False)),
                    floor_attribution=(
                        FloorAttribution.model_validate(exp["floor_attribution"])
                        if isinstance(exp.get("floor_attribution"), dict)
                        else None
                    ),
                )
            )
            if len(hits) >= lim:
                break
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
            return DriftStatus(sample_count=sample_count, below_p20_rate=None, drifted=False, reason=None)

        rate = sum(1 for listed, floor in valid if listed <= floor) / sample_count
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
        return DriftStatus(sample_count=sample_count, below_p20_rate=round(rate, 4), drifted=False, reason=None)

    def compute_drift_status(self, search_id: str, window: int = 40) -> DriftStatus:
        """Compute rolling live-hit coverage drift against the P20 floor."""
        with self._lock, self._tx() as conn:
            return self._compute_drift_status_conn(conn, search_id, window=window)

    def get_alert_precision_scorecard(
        self, window_days: int = 7, league: str | None = None
    ) -> dict[str, Any]:
        """Return closed-loop alert precision scorecard over recent live_events."""
        with self._lock, self._tx() as conn:
            return query_alert_precision_scorecard(conn, window_days=window_days, league=league)

    def prune_old_events(self, max_age_days: int = 30) -> int:
        """Delete live_events older than max_age_days and run PRAGMA optimize."""
        cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=max(1, int(max_age_days)))).isoformat()
        with self._lock, self._tx() as conn:
            cur = conn.execute("DELETE FROM live_events WHERE received_at < ?", (cutoff_iso,))
            deleted = int(cur.rowcount) if cur.rowcount is not None and cur.rowcount >= 0 else 0
            optimize_db(conn)
            return deleted
