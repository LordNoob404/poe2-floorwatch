"""Safe decoder and summarizer for gzipped PoE2 trade search query IDs/URLs."""

from __future__ import annotations

import base64
import binascii
import json
import math
import re
import zlib
from typing import Any
from urllib.parse import unquote, urlparse

from app.schemas_v2 import DecodedSearchQuery, DecodedStatFilter

MAX_DECOMPRESSED_BYTES = 128 * 1024  # 128 KB zip-bomb ceiling
_GZIP_B64_SEG_RE = re.compile(r"^(H4sI[A-Za-z0-9+/_-]*={0,2})$")
_GZIP_B64_FIND_RE = re.compile(r"(?<![A-Za-z0-9_-])(H4sI[A-Za-z0-9+/_-]*={0,2})")
_GZIP_MAGIC = b"\x1f\x8b"


def _extract_b64_segment(raw_id_or_url: str) -> str | None:
    text = raw_id_or_url.strip()
    if not text:
        return None
    if _GZIP_B64_SEG_RE.match(text):
        return text
    if "://" in text or "/" in text:
        try:
            segs = [unquote(s).strip() for s in (urlparse(text).path or "").split("/") if s.strip()]
            for seg in reversed(segs):
                if _GZIP_B64_SEG_RE.match(seg):
                    return seg
        except Exception:
            pass
    match = _GZIP_B64_FIND_RE.search(unquote(text))
    return match.group(1) if match else None


def decode_gzip_search_id(raw_id_or_url: str | None) -> dict[str, Any] | None:
    """Decode a gzipped base64url PoE2 search query from a raw ID or full URL.

    Returns None for short saved IDs, invalid base64, payloads >128 KB decompressed,
    truncated gzip streams, or malformed JSON.
    """
    if not raw_id_or_url or not isinstance(raw_id_or_url, str):
        return None
    seg = _extract_b64_segment(raw_id_or_url)
    if not seg:
        return None
    try:
        padded = (seg.replace("+", "-").replace("/", "_")) + "=" * (-len(seg) % 4)
        compressed = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, UnicodeEncodeError, binascii.Error):
        return None
    if len(compressed) < 10 or not compressed.startswith(_GZIP_MAGIC):
        return None
    try:
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        out = decomp.decompress(compressed, MAX_DECOMPRESSED_BYTES + 1)
        if len(out) > MAX_DECOMPRESSED_BYTES or decomp.unconsumed_tail:
            return None
        out += decomp.flush(MAX_DECOMPRESSED_BYTES + 1 - len(out))
        if len(out) > MAX_DECOMPRESSED_BYTES or not decomp.eof:
            return None
        parsed = json.loads(out.decode("utf-8"))
    except (zlib.error, ValueError, TypeError, UnicodeDecodeError, OSError):
        return None
    if not isinstance(parsed, dict):
        return None
    inner = parsed.get("query")
    return inner if isinstance(inner, dict) and "status" not in parsed else parsed


def _clean_str(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        fv = float(value)
    except (TypeError, ValueError):
        return None
    return fv if math.isfinite(fv) else None


def _to_int(value: Any) -> int | None:
    fv = _to_float(value)
    return int(fv) if fv is not None else None


def _parse_bool_option(entry: Any) -> bool | None:
    if not isinstance(entry, dict) or entry.get("disabled") is True:
        return None
    opt = entry.get("option")
    if isinstance(opt, bool):
        return opt
    if isinstance(opt, str):
        low = opt.strip().lower()
        return True if low == "true" else (False if low == "false" else None)
    return None


def _nested_filters(filters_root: dict[str, Any], section: str) -> dict[str, Any]:
    sec = filters_root.get(section)
    if not isinstance(sec, dict) or sec.get("disabled") is True:
        return {}
    inner = sec.get("filters")
    return inner if isinstance(inner, dict) else {}


def _extract_range(entry: Any, *, as_int: bool = False) -> tuple[Any, Any]:
    if not isinstance(entry, dict) or entry.get("disabled") is True:
        return None, None
    conv = _to_int if as_int else _to_float
    return conv(entry.get("min")), conv(entry.get("max"))


def _first_int_range(*candidates: Any) -> tuple[int | None, int | None]:
    for cand in candidates:
        lo, hi = _extract_range(cand, as_int=True)
        if lo is not None or hi is not None:
            return lo, hi
    return None, None


def _format_range(label: str, lo: Any, hi: Any, unit: str = "") -> str | None:
    suffix = f" {unit}" if unit else ""
    fmt = (lambda v: str(v)) if isinstance(lo if lo is not None else hi, int) else (lambda v: f"{v:g}")
    if lo is not None and hi is not None:
        return f"{label} {fmt(lo)}-{fmt(hi)}{suffix}"
    if lo is not None:
        return f"{label}>={fmt(lo)}{suffix}"
    if hi is not None:
        return f"{label}<={fmt(hi)}{suffix}"
    return None


def _extract_stat_filters(stats_raw: Any) -> list[DecodedStatFilter]:
    out: list[DecodedStatFilter] = []
    if not isinstance(stats_raw, list):
        return out
    for group in stats_raw:
        if not isinstance(group, dict) or group.get("disabled") is True:
            continue
        for flt in group.get("filters") if isinstance(group.get("filters"), list) else ():
            if not isinstance(flt, dict) or flt.get("disabled") is True:
                continue
            stat_id = _clean_str(flt.get("id"))
            if not stat_id:
                continue
            val = flt.get("value") if isinstance(flt.get("value"), dict) else {}
            out.append(DecodedStatFilter(stat_id=stat_id, min=_to_float(val.get("min")), max=_to_float(val.get("max"))))
    return out


def summarize_decoded_query(raw_query: dict[str, Any]) -> DecodedSearchQuery:
    """Extract normalized filter metadata and a compact summary from a decoded query dict."""
    item_name = _clean_str(raw_query.get("name"))
    base_type = _clean_str(raw_query.get("type"))
    status_obj = raw_query.get("status")
    status_option = _clean_str(status_obj.get("option")) if isinstance(status_obj, dict) else None

    froot = raw_query.get("filters") if isinstance(raw_query.get("filters"), dict) else {}
    trade_f, misc_f = _nested_filters(froot, "trade_filters"), _nested_filters(froot, "misc_filters")
    equip_f, socket_f = _nested_filters(froot, "equipment_filters"), _nested_filters(froot, "socket_filters")
    type_f = _nested_filters(froot, "type_filters")

    price_entry = trade_f.get("price")
    price_min, price_max = _extract_range(price_entry)
    price_currency = _clean_str(price_entry.get("option")) if isinstance(price_entry, dict) and price_entry.get("disabled") is not True else None
    corrupted, identified = _parse_bool_option(misc_f.get("corrupted")), _parse_bool_option(misc_f.get("identified"))
    socket_min, socket_max = _first_int_range(
        socket_f.get("sockets"), socket_f.get("rune_sockets"),
        equip_f.get("rune_sockets"), misc_f.get("rune_sockets"), misc_f.get("sockets"),
    )
    ilvl_min, ilvl_max = _first_int_range(misc_f.get("ilvl"), equip_f.get("ilvl"), type_f.get("ilvl"))
    stat_filters = _extract_stat_filters(raw_query.get("stats"))

    parts: list[str] = []
    if (pp := _format_range("price", price_min, price_max, price_currency or "")):
        parts.append(pp)
    elif price_currency:
        parts.append(f"price({price_currency})")
    if corrupted is not None:
        parts.append(f"corrupted={'true' if corrupted else 'false'}")
    if identified is not None:
        parts.append(f"identified={'true' if identified else 'false'}")
    for p in (_format_range("sockets", socket_min, socket_max), _format_range("ilvl", ilvl_min, ilvl_max)):
        if p:
            parts.append(p)
    if stat_filters:
        n = len(stat_filters)
        parts.append(f"{n} stat filter" if n == 1 else f"{n} stat filters")

    is_filtered = bool(parts)
    return DecodedSearchQuery(
        item_name=item_name, base_type=base_type, status_option=status_option,
        price_min=price_min, price_max=price_max, price_currency=price_currency,
        corrupted=corrupted, identified=identified,
        socket_min=socket_min, socket_max=socket_max,
        ilvl_min=ilvl_min, ilvl_max=ilvl_max,
        stat_filters=stat_filters, is_filtered=is_filtered,
        summary_text=f"Filtered: {', '.join(parts)}" if is_filtered else "Unfiltered item search",
    )


def decode_search_query(
    search_id: str | None, search_url: str | None = None
) -> tuple[dict[str, Any] | None, DecodedSearchQuery | None]:
    """Decode and summarize a watchlist search query from search_id or search_url."""
    raw = decode_gzip_search_id(search_id)
    if raw is None and search_url:
        raw = decode_gzip_search_id(search_url)
    return (None, None) if raw is None else (raw, summarize_decoded_query(raw))
