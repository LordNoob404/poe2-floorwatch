"""Watchlist suggestions persistence mixin."""

from __future__ import annotations

import sqlite3
from typing import Any

from app.db.repo_base import _parse_json_dict, _utc_now_iso
from app.schemas_v2 import WatchlistSuggestion

_VALID_STATUSES = ("pending", "applied", "dismissed")
_SUGGESTION_COLS = (
    "id, suggestion_key, league, item_group, source_search_id, "
    "sample_count, status, payload_json, created_at, updated_at"
)


def _row_to_suggestion(row: sqlite3.Row) -> WatchlistSuggestion:
    payload = _parse_json_dict(row["payload_json"])
    payload.setdefault("item_name", str(row["item_group"]))
    payload.update(
        id=int(row["id"]),
        suggestion_key=str(row["suggestion_key"]),
        league=str(row["league"]),
        item_group=str(row["item_group"]),
        source_search_id=row["source_search_id"],
        sample_count=int(row["sample_count"]),
        status=str(row["status"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
    return WatchlistSuggestion.model_validate(payload)


def _sample_grew_25pct(old_count: int, new_count: int) -> bool:
    return (new_count > 0) if old_count <= 0 else (new_count * 4 >= old_count * 5)


class SuggestionsRepoMixin:
    """Repository mixin managing watchlist_suggestions storage and lifecycle."""

    def upsert_watchlist_suggestions(self, suggestions: list[WatchlistSuggestion]) -> int:
        """Upsert suggestions while preserving dismissed/applied state until >=25% sample growth."""
        if not suggestions:
            return 0
        now = _utc_now_iso()
        written = 0
        with self._lock, self._tx() as conn:
            for item in suggestions:
                s = item if isinstance(item, WatchlistSuggestion) else WatchlistSuggestion.model_validate(item)
                payload_json = s.model_dump_json(exclude={"id", "status", "created_at", "updated_at"})
                existing = conn.execute(
                    "SELECT id, sample_count, status, source_search_id "
                    "FROM watchlist_suggestions WHERE suggestion_key = ?",
                    (s.suggestion_key,),
                ).fetchone()
                if existing is None:
                    status = s.status if s.status in _VALID_STATUSES else "pending"
                    conn.execute(
                        "INSERT INTO watchlist_suggestions ("
                        "suggestion_key, league, item_group, source_search_id, "
                        "sample_count, status, payload_json, created_at, updated_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            s.suggestion_key, s.league, s.item_group, s.source_search_id,
                            int(s.sample_count), status, payload_json, s.created_at or now, s.updated_at or now,
                        ),
                    )
                    written += 1
                    continue

                old_status = str(existing["status"])
                new_count = int(s.sample_count)
                if old_status in ("dismissed", "applied") and not _sample_grew_25pct(int(existing["sample_count"]), new_count):
                    continue

                new_status = (
                    "pending" if old_status in ("dismissed", "applied")
                    else (s.status if s.status in _VALID_STATUSES else "pending")
                )
                source_sid = s.source_search_id if s.source_search_id is not None else existing["source_search_id"]
                conn.execute(
                    "UPDATE watchlist_suggestions SET league = ?, item_group = ?, source_search_id = ?, "
                    "sample_count = ?, status = ?, payload_json = ?, updated_at = ? WHERE suggestion_key = ?",
                    (
                        s.league, s.item_group, source_sid, new_count,
                        new_status, payload_json, s.updated_at or now, s.suggestion_key,
                    ),
                )
                written += 1
        return written

    def list_watchlist_suggestions(
        self,
        status: str | None = None,
        league: str | None = None,
        item_group: str | None = None,
    ) -> list[WatchlistSuggestion]:
        """List suggestions sorted newest updated_at DESC."""
        clauses: list[str] = []
        params: list[Any] = []
        if status and status.strip():
            clauses.append("LOWER(status) = LOWER(?)")
            params.append(status.strip())
        if league and league.strip():
            clauses.append("LOWER(league) = LOWER(?)")
            params.append(league.strip())
        if item_group and item_group.strip():
            clauses.append("item_group = ?")
            params.append(item_group.strip())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._tx() as conn:
            rows = conn.execute(
                f"SELECT {_SUGGESTION_COLS} FROM watchlist_suggestions "
                f"{where_sql} ORDER BY updated_at DESC, id DESC",
                tuple(params),
            ).fetchall()
        return [_row_to_suggestion(r) for r in rows]

    def get_watchlist_suggestion(self, suggestion_key: str) -> WatchlistSuggestion | None:
        """Fetch a single suggestion by suggestion_key."""
        with self._lock, self._tx() as conn:
            row = conn.execute(
                f"SELECT {_SUGGESTION_COLS} FROM watchlist_suggestions WHERE suggestion_key = ?",
                (suggestion_key,),
            ).fetchone()
        return _row_to_suggestion(row) if row is not None else None

    def update_suggestion_status(self, suggestion_key: str, status: str) -> bool:
        """Update suggestion status to pending, applied, or dismissed."""
        norm = str(status).strip().lower()
        if norm not in _VALID_STATUSES:
            raise ValueError(f"Invalid suggestion status: {status!r}")
        with self._lock, self._tx() as conn:
            cur = conn.execute(
                "UPDATE watchlist_suggestions SET status = ?, updated_at = ? WHERE suggestion_key = ?",
                (norm, _utc_now_iso(), suggestion_key),
            )
            return cur.rowcount > 0
