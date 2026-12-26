"""Repository mixin for persistent JSON key/value application settings."""

from __future__ import annotations

import json
from typing import Any

from app.db.repo_base import _utc_now_iso


class SettingsRepoMixin:
    """Thread-safe JSON key/value settings backed by the app_settings SQLite table."""

    def get_setting(self, key: str, default: Any = None) -> Any:
        """Return the deserialized JSON setting for *key*, or *default* if missing or invalid."""
        with self._lock:
            row = self._get_conn().execute(
                "SELECT value_json FROM app_settings WHERE key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value_json"])
        except (TypeError, ValueError):
            return default

    def set_setting(self, key: str, value: Any) -> None:
        """Upsert *value* serialized as JSON under *key* with a UTC timestamp."""
        payload = json.dumps(value)
        now = _utc_now_iso()
        with self._lock, self._tx() as conn:
            conn.execute(
                """
                INSERT INTO app_settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (key, payload, now),
            )

    def delete_setting(self, key: str) -> bool:
        """Delete *key* from app_settings and return True if a row was removed."""
        with self._lock, self._tx() as conn:
            cur = conn.execute("DELETE FROM app_settings WHERE key = ?", (key,))
            return bool(cur.rowcount and cur.rowcount > 0)
