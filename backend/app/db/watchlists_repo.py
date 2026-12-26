"""Watchlist and model-snapshot persistence mixin."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from app.db.maintenance import gc_orphan_model_artifacts, prune_model_snapshots
from app.db.repo_base import (
    _WATCHLIST_SELECT,
    _parse_json_dict,
    _row_to_watchlist_summary,
    _utc_now_iso,
)
from app.db.sold_repo import _compute_bucket_sales_velocity_conn
from app.features.corruption import is_shared_item_group
from app.features.query_decoder import decode_search_query
from app.features.rare_slots import sync_rare_slot_group_conn
from app.schemas import (
    ModelDiagnostics,
    WatchlistConfig,
    WatchlistConfigPatch,
    WatchlistSummary,
)


class WatchlistsRepoMixin:
    """CRUD and pooling queries for watchlists and model_snapshots."""

    def _attach_sales_velocity_conn(
        self,
        conn: sqlite3.Connection,
        summary: WatchlistSummary,
        vel_cache: dict[tuple[str, str], dict[str, dict[str, Any]]] | None = None,
    ) -> WatchlistSummary:
        if not summary.buckets:
            return summary
        if is_shared_item_group(summary.item_group) and summary.item_group and vel_cache is not None:
            vk = (summary.league.lower(), summary.item_group)
            vel_map = vel_cache.get(vk)
            if vel_map is None:
                vel_map = _compute_bucket_sales_velocity_conn(conn, summary.search_id, summary.league, summary.item_group)
                vel_cache[vk] = vel_map
        else:
            vel_map = _compute_bucket_sales_velocity_conn(conn, summary.search_id, summary.league, summary.item_group)
        if not vel_map:
            return summary
        enriched = [
            b.model_copy(update=v)
            if (v := vel_map.get(b.bucket_key) or (vel_map.get(b.bucket_key.split("|vaal:", 1)[0]) if "|vaal:" in b.bucket_key else None))
            else b
            for b in summary.buckets
        ]
        return summary.model_copy(update={"buckets": enriched})

    def _compute_pool_count_conn(
        self,
        conn: sqlite3.Connection,
        league: str,
        item_group: str | None,
        fallback_count: int,
    ) -> int:
        if not is_shared_item_group(item_group):
            return fallback_count
        row = conn.execute(
            """
            SELECT COUNT(DISTINCT listing_id) AS cnt
            FROM listings
            WHERE LOWER(league) = LOWER(?) AND item_group = ?
            """,
            (league, item_group),
        ).fetchone()
        return int(row["cnt"]) if row is not None else fallback_count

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
        item_name: str | None = None,
        item_group: str | None = None,
        search_query_json: str | None = None,
    ) -> WatchlistSummary:
        now = _utc_now_iso()
        config_json = (config or WatchlistConfig()).model_dump_json()
        if search_query_json is None:
            _, _dec = decode_search_query(search_id, search_url)
            search_query_json = _dec.model_dump_json() if _dec is not None else None
        with self._lock, self._tx() as conn:
            conn.execute(
                """
                INSERT INTO watchlists (
                    search_id, label, league, search_url, instant_buyout_only,
                    config_json, created_at, last_bootstrapped_at, listing_count,
                    item_name, item_group, search_query_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    listing_count = COALESCE(?, watchlists.listing_count),
                    item_name = COALESCE(excluded.item_name, watchlists.item_name),
                    item_group = COALESCE(excluded.item_group, watchlists.item_group),
                    search_query_json = COALESCE(excluded.search_query_json, watchlists.search_query_json)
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
                    item_name,
                    item_group,
                    search_query_json,
                    1 if config is not None else 0,
                    listing_count,
                ),
            )
            row = conn.execute(
                f"{_WATCHLIST_SELECT} WHERE w.search_id = ?",
                (search_id,),
            ).fetchone()
            assert row is not None
            pool_cnt = self._compute_pool_count_conn(
                conn, row["league"], row["item_group"], int(row["listing_count"])
            )
            return _row_to_watchlist_summary(row, pool_listing_count=pool_cnt)

    def update_watchlist_item_group(
        self,
        search_id: str,
        item_name: str | None,
        item_group: str | None,
    ) -> None:
        with self._lock, self._tx() as conn:
            conn.execute(
                "UPDATE watchlists SET item_name = ?, item_group = ? WHERE search_id = ?",
                (item_name, item_group, search_id),
            )

    def get_sibling_search_ids(self, league: str, item_group: str) -> list[str]:
        if not is_shared_item_group(item_group):
            return []
        with self._lock, self._tx() as conn:
            rows = conn.execute(
                """
                SELECT search_id
                FROM watchlists
                WHERE LOWER(league) = LOWER(?) AND item_group = ?
                ORDER BY created_at ASC
                """,
                (league, item_group),
            ).fetchall()
        return [str(r["search_id"]) for r in rows]

    def find_pool_watchlist(self, league: str, item_group: str) -> WatchlistSummary | None:
        if not is_shared_item_group(item_group):
            return None
        with self._lock, self._tx() as conn:
            row = conn.execute(
                f"""
                {_WATCHLIST_SELECT}
                WHERE LOWER(w.league) = LOWER(?) AND w.item_group = ?
                ORDER BY COALESCE(w.last_bootstrapped_at, w.created_at) DESC
                LIMIT 1
                """,
                (league, item_group),
            ).fetchone()
            if row is None:
                return None
            pool_cnt = self._compute_pool_count_conn(
                conn, row["league"], row["item_group"], int(row["listing_count"])
            )
            drift = self._compute_drift_status_conn(conn, row["search_id"])
            return self._attach_sales_velocity_conn(
                conn, _row_to_watchlist_summary(row, drift=drift, pool_listing_count=pool_cnt)
            )

    def get_watchlist(self, search_id: str) -> WatchlistSummary | None:
        with self._lock, self._tx() as conn:
            row = conn.execute(f"{_WATCHLIST_SELECT} WHERE w.search_id = ?", (search_id,)).fetchone()
            if row is None:
                return None
            drift = self._compute_drift_status_conn(conn, search_id)
            pool_cnt = self._compute_pool_count_conn(conn, row["league"], row["item_group"], int(row["listing_count"]))
            return self._attach_sales_velocity_conn(
                conn, _row_to_watchlist_summary(row, drift=drift, pool_listing_count=pool_cnt)
            )

    def list_watchlists(self) -> list[WatchlistSummary]:
        with self._lock, self._tx() as conn:
            rows = conn.execute(f"{_WATCHLIST_SELECT} ORDER BY w.created_at DESC, w.search_id ASC").fetchall()
            pool_cache: dict[tuple[str, str], int] = {}
            vel_cache: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
            out: list[WatchlistSummary] = []
            for r in rows:
                ig, lg = r["item_group"], r["league"]
                if is_shared_item_group(ig):
                    pk = (str(lg).lower(), str(ig))
                    if pk not in pool_cache:
                        pool_cache[pk] = self._compute_pool_count_conn(conn, lg, ig, int(r["listing_count"]))
                    pool_cnt = pool_cache[pk]
                else:
                    pool_cnt = int(r["listing_count"])
                summary = _row_to_watchlist_summary(
                    r, drift=self._compute_drift_status_conn(conn, r["search_id"]), pool_listing_count=pool_cnt
                )
                out.append(self._attach_sales_velocity_conn(conn, summary, vel_cache=vel_cache))
            return out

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
            if patch.desired_prefs is not None:
                config.desired_prefs = list(patch.desired_prefs)
            if patch.alert_gate_mode is not None:
                config.alert_gate_mode = patch.alert_gate_mode
            if patch.min_fit_score is not None:
                config.min_fit_score = float(patch.min_fit_score)
            if patch.focus_training_on_desired is not None:
                config.focus_training_on_desired = bool(patch.focus_training_on_desired)
            if patch.focus_mode is not None:
                config.focus_mode = patch.focus_mode
            if patch.min_confidence_score is not None:
                config.min_confidence_score = float(patch.min_confidence_score)
            if patch.use_net_rune_price is not None:
                config.use_net_rune_price = bool(patch.use_net_rune_price)
            if patch.pool_rare_by_slot is not None:
                config.pool_rare_by_slot = bool(patch.pool_rare_by_slot)
            if patch.min_exalt_per_10k_gold is not None:
                config.min_exalt_per_10k_gold = float(patch.min_exalt_per_10k_gold)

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
            if patch.pool_rare_by_slot is not None:
                sync_rare_slot_group_conn(conn, search_id, bool(patch.pool_rare_by_slot))
            row = conn.execute(f"{_WATCHLIST_SELECT} WHERE w.search_id = ?", (search_id,)).fetchone()
            if row is None:
                return None
            drift = self._compute_drift_status_conn(conn, search_id)
            pool_cnt = self._compute_pool_count_conn(conn, row["league"], row["item_group"], int(row["listing_count"]))
            return self._attach_sales_velocity_conn(
                conn, _row_to_watchlist_summary(row, drift=drift, pool_listing_count=pool_cnt)
            )

    def update_watchlist_bootstrap_stats(
        self,
        search_id: str,
        last_bootstrapped_at: str,
        listing_count: int,
    ) -> None:
        with self._lock, self._tx() as conn:
            conn.execute(
                "UPDATE watchlists SET last_bootstrapped_at = ?, listing_count = ? WHERE search_id = ?",
                (last_bootstrapped_at, listing_count, search_id),
            )

    def update_watchlist_listing_count(self, search_id: str, listing_count: int) -> None:
        with self._lock, self._tx() as conn:
            conn.execute(
                "UPDATE watchlists SET listing_count = ? WHERE search_id = ?",
                (listing_count, search_id),
            )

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
            prune_model_snapshots(conn, keep_per_watchlist=5)
            return int(cur.lastrowid or 0)

    def prune_model_snapshots(self, keep_per_watchlist: int = 5) -> int:
        with self._lock, self._tx() as conn:
            return prune_model_snapshots(conn, keep_per_watchlist=keep_per_watchlist)

    def gc_orphan_artifacts(self, models_dir: Path | str) -> int:
        with self._lock, self._tx() as conn:
            return gc_orphan_model_artifacts(conn, models_dir)

    def get_latest_model_snapshot(self, search_id: str) -> dict[str, Any] | None:
        with self._lock, self._tx() as conn:
            row = conn.execute(
                """
                SELECT id, search_id, trained_at, sample_count, mode,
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
