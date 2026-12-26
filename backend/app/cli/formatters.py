"""Formatting and table-rendering helpers for the FloorWatch CLI."""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from typing import Any, Callable


def emit(
    payload: Any,
    render_text: Callable[[Any], str],
    json_mode: bool,
    *,
    compact: bool = False,
) -> None:
    """Print payload either as formatted/compact JSON or human-readable text."""
    if json_mode:
        if compact:
            print(json.dumps(payload, separators=(",", ":"), ensure_ascii=False, default=str))
        else:
            print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    else:
        print(render_text(payload))


def truncate(text: Any, max_width: int = 44) -> str:
    """Truncate text cleanly with an ellipsis."""
    s = "" if text is None else str(text).replace("\r", " ").replace("\n", " ")
    if max_width <= 1 or len(s) <= max_width:
        return s
    return s[: max_width - 1] + "…"


def render_table(headers: list[str], rows: list[list[Any]], max_width: int = 44) -> str:
    """Render an aligned plain-text table suitable for terminals and agents."""
    if not rows:
        return "(none)"
    str_rows = [[truncate(c, max_width) for c in row] for row in rows]
    widths = [len(h) for h in headers]
    for row in str_rows:
        for i, cell in enumerate(row):
            if i < len(widths) and len(cell) > widths[i]:
                widths[i] = len(cell)
    header_line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    sep_line = "  ".join("-" * w for w in widths)
    body_lines = [
        "  ".join(
            (row[i] if i < len(row) else "").ljust(widths[i])
            for i in range(len(headers))
        )
        for row in str_rows
    ]
    return "\n".join([header_line, sep_line, *body_lines])


def fmt_num(val: Any, digits: int = 2, fallback: str = "-") -> str:
    if val is None or isinstance(val, bool):
        return fallback
    try:
        num = float(val)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(num):
        return fallback
    return f"{num:.{digits}f}"


def fmt_ex(val: Any, fallback: str = "-") -> str:
    if val is None or isinstance(val, bool):
        return fallback
    try:
        num = float(val)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(num):
        return fallback
    if abs(num) >= 100.0:
        return f"{num:.0f} ex"
    if abs(num) >= 10.0:
        return f"{num:.1f} ex"
    return f"{num:.2f} ex"


def fmt_pct(val: Any, *, already_pct: bool = False, digits: int = 1, fallback: str = "-") -> str:
    if val is None or isinstance(val, bool):
        return fallback
    try:
        num = float(val)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(num):
        return fallback
    pct = num if already_pct else num * 100.0
    return f"{pct:.{digits}f}%"


def parse_utc_iso(ts: str | None) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    raw = ts.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def fmt_age(ts: str | None, fallback: str = "-") -> str:
    dt = parse_utc_iso(ts)
    if dt is None:
        return fallback
    secs = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())
    if secs < 90.0:
        return f"{int(secs)}s"
    if secs < 5400.0:
        return f"{secs / 60.0:.0f}m"
    if secs < 172800.0:
        return f"{secs / 3600.0:.1f}h"
    return f"{secs / 86400.0:.1f}d"


def age_hours_since(ts: str | None) -> float | None:
    dt = parse_utc_iso(ts)
    if dt is None:
        return None
    return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0)


def short_id(val: Any, length: int = 12) -> str:
    s = str(val or "")
    return s[:length] if len(s) > length else s


def fmt_bytes(size: int | None) -> str:
    if size is None or size < 0:
        return "-"
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024.0:.1f} KB"
    return f"{size / (1024.0 * 1024.0):.2f} MB"
