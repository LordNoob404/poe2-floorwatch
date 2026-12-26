"""In-process log bus, sensitive-text scrubbing, and stdlib logging bridge."""

from __future__ import annotations

import json
import logging
import re
import threading
import traceback
from collections import deque
from datetime import datetime, timezone
from typing import Any, Literal

from app.schemas import LogEntry

REDACTED = "[REDACTED]"
_QUOTED_SECRET_KV_RE = re.compile(r"""(?i)(["']?(?:hideout_token|whisper_token|poesessid|amo_jwt_[a-z0-9_]*|authorization|set-cookie|cookie)["']?\s*[:=]\s*)(["'])(?:\\.|(?!\2).)*\2""")
_COOKIE_HEADER_RE = re.compile(r"(?i)\b((?:set-)?cookie\s*[:=]\s*)([^\r\n]+)")
_AUTH_HEADER_RE = re.compile(r"(?i)\b(authorization\s*[:=]\s*)(?:(?:bearer|jwt|basic|token)\s+)?([^\s\"',;\r\n]+)")
_SECRET_KV_RE = re.compile(r"(?i)\b((?:hideout_token|whisper_token|poesessid|amo_jwt_[a-z0-9_]*)\s*[:=]\s*)([^\s\"',;&\r\n]+)")
_BEARER_JWT_RE = re.compile(r"(?i)\b(bearer|jwt)\s+([^\s\"',;\r\n]+)")
_AMO_JWT_BARE_RE = re.compile(r"(?i)\b(amo_jwt_)(?!(?:secret|issuer|token|key)\b)[a-z0-9._\-]{8,}")
_DISCRIMINATOR_RE = re.compile(r"#\d{4}\b")
_SENSITIVE_KEY_RE = re.compile(r"(?i)(token|secret|cookie|auth|whisper|hideout|account|poesessid|amo_jwt)")
_SAFE_INFO_SCOPES = frozenset({"main", "fx", "ml", "scorer", "alerts", "watchlists", "bootstrap", "system", "priors", "suggestions"})
_EXC_SUMMARY_MAX_CHARS = 1200


def _parse_iso_dt(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _matches_entry_query(entry: LogEntry, q_lower: str) -> bool:
    if q_lower in entry.message.lower() or q_lower in entry.scope.lower():
        return True
    if entry.search_id and q_lower in entry.search_id.lower():
        return True
    if entry.meta:
        try:
            if q_lower in json.dumps(entry.meta, ensure_ascii=False, default=str).lower():
                return True
        except (TypeError, ValueError):
            pass
    return False


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_level(level: str | None) -> Literal["debug", "info", "warn", "error"]:
    """Normalize log levels, collapsing 'warning' into 'warn'."""
    raw = str(level or "info").strip().lower()
    if raw == "warning":
        return "warn"
    if raw in ("debug", "info", "warn", "error"):
        return raw  # type: ignore[return-value]
    return "error" if raw in ("critical", "fatal") else "info"


def scrub_sensitive_text(text: str) -> str:
    """Redact tokens, cookies, auth headers, and #1234 account discriminators."""
    if not text:
        return ""
    out = _QUOTED_SECRET_KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}{m.group(2)}", str(text))
    out = _COOKIE_HEADER_RE.sub(lambda m: f"{m.group(1)}{REDACTED}", out)
    out = _AUTH_HEADER_RE.sub(lambda m: f"{m.group(1)}{REDACTED}", out)
    out = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}{REDACTED}", out)
    out = _BEARER_JWT_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", out)
    out = _AMO_JWT_BARE_RE.sub(lambda m: f"{m.group(1)}{REDACTED}", out)
    return _DISCRIMINATOR_RE.sub(REDACTED, out)


def _scrub_value(value: Any) -> Any:
    if isinstance(value, dict):
        return scrub_meta(value)
    if isinstance(value, (list, tuple)):
        return [_scrub_value(item) for item in value]
    if isinstance(value, str):
        return scrub_sensitive_text(value)
    return value if (value is None or isinstance(value, (bool, int, float))) else scrub_sensitive_text(str(value))


def scrub_meta(meta: dict[str, Any] | None) -> dict[str, Any]:
    """Recursively redact sensitive dict keys and scrub string values."""
    if not isinstance(meta, dict) or not meta:
        return {}
    return {
        str(k): REDACTED if _SENSITIVE_KEY_RE.search(str(k)) else _scrub_value(v)
        for k, v in meta.items()
    }


def _sanitize_entry(
    level: str, scope: str, message: str,
    search_id: str | None = None, meta: dict[str, Any] | None = None, ts: str | None = None,
) -> LogEntry:
    clean_scope = (scrub_sensitive_text(str(scope or "general")).strip() or "general")[:80]
    clean_sid = scrub_sensitive_text(str(search_id)) if search_id is not None else None
    return LogEntry(
        ts=str(ts).strip() if ts else _utc_now_iso(), level=normalize_level(level),
        scope=clean_scope, search_id=clean_sid,
        message=scrub_sensitive_text(str(message or "")), meta=scrub_meta(meta),
    )


class LogBus:
    """Bounded in-memory ring buffer with optional SQLite persistence and SSE push."""

    def __init__(
        self, repo: Any | None = None, sse_bus: Any | None = None,
        max_buffer: int = 500, max_db_rows: int = 2000,
    ) -> None:
        self._repo, self._sse_bus, self._max_db_rows = repo, sse_bus, max_db_rows
        self._buffer: deque[LogEntry] = deque(maxlen=max_buffer)
        self._lock = threading.RLock()

    def _publish_sse(self, entry: LogEntry) -> None:
        if self._sse_bus is not None and hasattr(self._sse_bus, "publish"):
            try:
                self._sse_bus.publish("log_event", entry.model_dump())
            except Exception:  # noqa: BLE001 - logging must never raise
                pass

    def _persist_batch(self, entries: list[LogEntry]) -> None:
        if entries and self._repo is not None and hasattr(self._repo, "insert_app_logs"):
            try:
                self._repo.insert_app_logs([e.model_dump() for e in entries], max_rows=self._max_db_rows)
            except Exception:  # noqa: BLE001 - logging must never raise
                pass

    def record(
        self, level: str, scope: str, message: str, search_id: str | None = None,
        meta: dict[str, Any] | None = None, ts: str | None = None, persist: bool = True,
    ) -> LogEntry:
        entry = _sanitize_entry(level, scope, message, search_id=search_id, meta=meta, ts=ts)
        with self._lock:
            self._buffer.append(entry)
        if persist:
            self._persist_batch([entry])
        self._publish_sse(entry)
        return entry

    def record_many(self, entries: list[LogEntry]) -> list[LogEntry]:
        if not entries:
            return []
        sanitized = [
            _sanitize_entry(e.level, e.scope, e.message, search_id=e.search_id, meta=e.meta, ts=e.ts)
            for e in entries
        ]
        with self._lock:
            self._buffer.extend(sanitized)
        self._persist_batch(sanitized)
        for entry in sanitized:
            self._publish_sse(entry)
        return sanitized

    def list_entries(
        self,
        level: str | None = None,
        scope: str | None = None,
        limit: int = 200,
        q: str | None = None,
        since: str | None = None,
    ) -> list[LogEntry]:
        clamped = max(1, min(int(limit), 500))
        norm_level = normalize_level(level) if level and level.strip() else None
        norm_scope = scope.strip() if scope and scope.strip() else None
        q_lower = q.strip().lower() if q and q.strip() else None
        since_raw = since.strip() if since and since.strip() else None
        since_dt = _parse_iso_dt(since_raw) if since_raw is not None else None
        if since_raw is not None and since_dt is None:
            return []
        has_extra_filter = q_lower is not None or since_dt is not None
        fetch_limit = max(clamped, 1000) if has_extra_filter else clamped
        if self._repo is not None and hasattr(self._repo, "list_app_logs"):
            entries = [
                LogEntry(
                    id=r.get("id"), ts=str(r.get("ts") or _utc_now_iso()),
                    level=normalize_level(r.get("level")), scope=str(r.get("scope") or "general"),
                    search_id=r.get("search_id"), message=str(r.get("message") or ""),
                    meta=r.get("meta") if isinstance(r.get("meta"), dict) else {},
                )
                for r in self._repo.list_app_logs(level=norm_level, scope=norm_scope, limit=fetch_limit)
            ]
        else:
            with self._lock:
                snapshot = list(reversed(self._buffer))
            entries = [
                e for e in snapshot
                if (norm_level is None or normalize_level(e.level) == norm_level)
                and (norm_scope is None or e.scope == norm_scope)
            ]
        if has_extra_filter:
            filtered: list[LogEntry] = []
            for e in entries:
                if since_dt is not None:
                    e_dt = _parse_iso_dt(e.ts)
                    if e_dt is None or e_dt < since_dt:
                        continue
                if q_lower is not None and not _matches_entry_query(e, q_lower):
                    continue
                filtered.append(e)
            return filtered[:clamped]
        return entries[:clamped]

    def clear(self) -> int:
        with self._lock:
            buf_count = len(self._buffer)
            self._buffer.clear()
        if self._repo is not None and hasattr(self._repo, "clear_app_logs"):
            return int(self._repo.clear_app_logs())
        return buf_count


def build_debug_bundle(
    repo: Any | None,
    fx: Any | None,
    log_bus: LogBus,
    limit: int = 200,
) -> dict[str, Any]:
    """Build a scrubbed diagnostic bundle suitable for bug reports and support exports."""
    clamped = max(1, min(int(limit), 500))
    watchlists_count = 0
    if repo is not None and hasattr(repo, "list_watchlists"):
        try:
            watchlists_count = len(repo.list_watchlists())
        except Exception:  # noqa: BLE001
            watchlists_count = 0

    fx_stale = False
    fx_summary: dict[str, Any] = {}
    if fx is not None:
        try:
            if hasattr(fx, "is_stale"):
                fx_stale = bool(fx.is_stale())
        except Exception:  # noqa: BLE001
            fx_stale = False
        try:
            snap = fx.get_snapshot() if hasattr(fx, "get_snapshot") else None
            if snap is not None:
                rates = getattr(snap, "rates", None)
                fx_summary = scrub_meta({
                    "league": getattr(snap, "league", None),
                    "provider": getattr(snap, "provider", None),
                    "fetched_at": getattr(snap, "fetched_at", None),
                    "stale": bool(getattr(snap, "stale", fx_stale)),
                    "rate_count": len(rates) if isinstance(rates, dict) else 0,
                })
        except Exception:  # noqa: BLE001
            fx_summary = {}

    entries = log_bus.list_entries(limit=clamped)
    level_counts = {"debug": 0, "info": 0, "warn": 0, "error": 0}
    scrubbed_logs: list[dict[str, Any]] = []
    for entry in entries:
        lv = normalize_level(entry.level)
        level_counts[lv] = level_counts.get(lv, 0) + 1
        dumped = entry.model_dump()
        dumped["level"] = lv
        dumped["scope"] = scrub_sensitive_text(str(dumped.get("scope") or "general"))
        dumped["search_id"] = scrub_sensitive_text(str(dumped["search_id"])) if dumped.get("search_id") is not None else None
        dumped["message"] = scrub_sensitive_text(str(dumped.get("message") or ""))
        dumped["meta"] = scrub_meta(dumped.get("meta") if isinstance(dumped.get("meta"), dict) else {})
        scrubbed_logs.append(dumped)

    return {
        "generated_at": _utc_now_iso(),
        "health": {
            "status": "ok",
            "fx_stale": fx_stale,
            "watchlists": watchlists_count,
        },
        "watchlists_count": watchlists_count,
        "fx_summary": fx_summary,
        "logs": scrubbed_logs,
        "level_counts": level_counts,
    }


class PythonLogHandler(logging.Handler):
    """Forwards floorwatch.* and app.* records (>= INFO) into LogBus safely."""

    def __init__(self, log_bus: LogBus) -> None:
        super().__init__(level=logging.INFO)
        self._log_bus = log_bus
        self._local = threading.local()

    def _format_exc_summary(self, exc_info: Any) -> str | None:
        if not exc_info or exc_info is True:
            return None
        try:
            if isinstance(exc_info, tuple) and len(exc_info) == 3 and exc_info[0] is not None:
                raw_tb = (
                    self.formatter.formatException(exc_info)
                    if self.formatter is not None
                    else "".join(traceback.format_exception(*exc_info))
                )
            else:
                return None
        except Exception:  # noqa: BLE001
            return None
        scrubbed = scrub_sensitive_text(raw_tb).strip()
        if not scrubbed:
            return None
        return scrubbed[:_EXC_SUMMARY_MAX_CHARS]

    def emit(self, record: logging.LogRecord) -> None:
        name = record.name or ""
        if record.levelno < logging.INFO or not (name == "floorwatch" or name.startswith("floorwatch.") or name == "app" or name.startswith("app.")):
            return
        if getattr(self._local, "in_emit", False):
            return
        self._local.in_emit = True
        try:
            scope = name.removeprefix("floorwatch.") if name.startswith("floorwatch.") else name.removeprefix("app.")
            level = "error" if record.levelno >= logging.ERROR else ("warn" if record.levelno >= logging.WARNING else "info")
            persist = record.levelno >= logging.WARNING or scope.split(".", 1)[0].lower() in _SAFE_INFO_SCOPES
            sid, meta_raw = getattr(record, "search_id", None), getattr(record, "meta", None)
            meta = dict(meta_raw) if isinstance(meta_raw, dict) else {}
            exc_summary = self._format_exc_summary(record.exc_info)
            if exc_summary is not None:
                meta["exc"] = exc_summary
            msg = record.getMessage() if exc_summary is not None else self.format(record)
            self._log_bus.record(level=level, scope=scope, message=msg, search_id=str(sid) if sid is not None else None, meta=meta or None, persist=persist)
        except Exception:  # noqa: BLE001 - never break stdlib logging
            pass
        finally:
            self._local.in_emit = False
