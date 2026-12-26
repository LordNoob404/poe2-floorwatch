"""FX rates, market data, and application log persistence mixin."""

from __future__ import annotations

import json
from typing import Any

from app.db.repo_base import _parse_json_dict, _utc_now_iso
from app.schemas import FXSnapshot


def _normalize_log_level(level: str | None) -> str:
    raw = str(level or "info").strip().lower()
    if raw == "warning":
        return "warn"
    return raw or "info"


def _parse_json_list(raw: str | None) -> list[float]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    out: list[float] = []
    for item in parsed:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            continue
        out.append(float(item))
    return out


class MarketRepoMixin:
    """Repository mixin managing fx_rates, market_priors, static_trade_cache, and app_logs."""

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

    def insert_app_logs(self, entries: list[dict[str, Any]], max_rows: int = 2000) -> int:
        if not entries:
            return 0
        rows: list[tuple[str, str, str, str | None, str, str]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            meta_raw = entry.get("meta_json")
            if isinstance(meta_raw, str):
                meta_json = meta_raw
            else:
                meta_obj = entry.get("meta")
                meta_json = json.dumps(meta_obj if isinstance(meta_obj, dict) else {})
            ts = str(entry.get("ts") or _utc_now_iso())
            level = _normalize_log_level(entry.get("level"))
            scope = str(entry.get("scope") or "general")
            search_id = entry.get("search_id")
            message = str(entry.get("message") or "")
            rows.append((ts, level, scope, str(search_id) if search_id is not None else None, message, meta_json))
        if not rows:
            return 0
        with self._lock, self._tx() as conn:
            conn.executemany(
                """
                INSERT INTO app_logs (ts, level, scope, search_id, message, meta_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            if max_rows <= 0:
                conn.execute("DELETE FROM app_logs")
            else:
                conn.execute(
                    """
                    DELETE FROM app_logs
                    WHERE id NOT IN (
                        SELECT id FROM app_logs ORDER BY id DESC LIMIT ?
                    )
                    """,
                    (int(max_rows),),
                )
        return len(rows)

    def list_app_logs(
        self,
        level: str | None = None,
        scope: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if level and level.strip():
            norm_level = _normalize_log_level(level)
            if norm_level == "warn":
                clauses.append("LOWER(level) IN ('warn', 'warning')")
            else:
                clauses.append("LOWER(level) = ?")
                params.append(norm_level)
        if scope and scope.strip():
            clauses.append("scope = ?")
            params.append(scope.strip())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        with self._lock, self._tx() as conn:
            rows = conn.execute(
                f"""
                SELECT id, ts, level, scope, search_id, message, meta_json
                FROM app_logs
                {where_sql}
                ORDER BY id DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "ts": r["ts"],
                "level": _normalize_log_level(r["level"]),
                "scope": r["scope"],
                "search_id": r["search_id"],
                "message": r["message"],
                "meta": _parse_json_dict(r["meta_json"]),
            }
            for r in rows
        ]

    def clear_app_logs(self) -> int:
        with self._lock, self._tx() as conn:
            cur = conn.execute("DELETE FROM app_logs")
            return int(cur.rowcount) if cur.rowcount and cur.rowcount > 0 else 0

    def upsert_market_priors(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        payload: list[tuple[Any, ...]] = []
        now_iso = _utc_now_iso()
        for row in rows:
            if not isinstance(row, dict):
                continue
            league = str(row.get("league") or "").strip()
            source = str(row.get("source") or "").strip()
            category = str(row.get("category") or "").strip()
            item_key = str(row.get("item_key") or "").strip().lower()
            if not (league and source and category and item_key):
                continue
            sp_raw = row.get("sparkline_json")
            spark_json = sp_raw if isinstance(sp_raw, str) else json.dumps(row.get("sparkline") or [])
            mt_raw = row.get("meta_json")
            meta_json = mt_raw if isinstance(mt_raw, str) else json.dumps(row.get("meta") if isinstance(row.get("meta"), dict) else {})
            px = row.get("primary_exalt")
            vol = row.get("volume_exalt")
            lc = row.get("listing_count")
            tr = row.get("trend_7d_pct")
            payload.append((
                league, source, category, item_key,
                float(px) if px is not None else None,
                float(vol) if vol is not None else None,
                int(lc) if lc is not None else None,
                float(tr) if tr is not None else None,
                spark_json, meta_json, str(row.get("fetched_at") or now_iso),
            ))
        if not payload:
            return 0
        with self._lock, self._tx() as conn:
            conn.executemany(
                """
                INSERT INTO market_priors (
                    league, source, category, item_key, primary_exalt, volume_exalt,
                    listing_count, trend_7d_pct, sparkline_json, meta_json, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(league, source, category, item_key) DO UPDATE SET
                    primary_exalt = excluded.primary_exalt, volume_exalt = excluded.volume_exalt,
                    listing_count = excluded.listing_count, trend_7d_pct = excluded.trend_7d_pct,
                    sparkline_json = excluded.sparkline_json, meta_json = excluded.meta_json,
                    fetched_at = excluded.fetched_at
                """,
                payload,
            )
            self._market_priors_version = int(getattr(self, "_market_priors_version", 0)) + 1
        return len(payload)

    def get_market_priors(
        self,
        league: str,
        source: str | None = None,
        category: str | None = None,
        item_key: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["LOWER(league) = LOWER(?)"]
        params: list[Any] = [league.strip()]
        if source:
            clauses.append("LOWER(source) = LOWER(?)")
            params.append(source.strip())
        if category:
            clauses.append("LOWER(category) = LOWER(?)")
            params.append(category.strip())
        if item_key:
            clauses.append("LOWER(item_key) = LOWER(?)")
            params.append(item_key.strip())
        sql = f"""
            SELECT league, source, category, item_key, primary_exalt, volume_exalt,
                   listing_count, trend_7d_pct, sparkline_json, meta_json, fetched_at
            FROM market_priors WHERE {' AND '.join(clauses)}
            ORDER BY item_key ASC, source ASC, category ASC
        """
        with self._lock, self._tx() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [
            {
                "league": r["league"], "source": r["source"], "category": r["category"],
                "item_key": r["item_key"], "primary_exalt": r["primary_exalt"],
                "volume_exalt": r["volume_exalt"], "listing_count": r["listing_count"],
                "trend_7d_pct": r["trend_7d_pct"],
                "sparkline": _parse_json_list(r["sparkline_json"]),
                "meta": _parse_json_dict(r["meta_json"]), "fetched_at": r["fetched_at"],
            }
            for r in rows
        ]

    def get_static_cache(self, cache_key: str) -> dict[str, Any] | None:
        with self._lock, self._tx() as conn:
            row = conn.execute(
                "SELECT cache_key, etag, payload_json, fetched_at FROM static_trade_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
        return dict(row) if row is not None else None

    def save_static_cache(
        self, cache_key: str, etag: str | None, payload_json: str, fetched_at: str
    ) -> None:
        with self._lock, self._tx() as conn:
            conn.execute(
                """
                INSERT INTO static_trade_cache (cache_key, etag, payload_json, fetched_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    etag = excluded.etag, payload_json = excluded.payload_json,
                    fetched_at = excluded.fetched_at
                """,
                (cache_key, etag, payload_json, fetched_at),
            )
