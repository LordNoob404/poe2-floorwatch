"""Strictly read-only SQLite, artifact, stat-cache, and HTTP helpers for CLI."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from app.db.database import DEFAULT_DB_PATH
from app.features.corruption import is_shared_item_group, pool_model_key
from app.logging_bus import REDACTED, scrub_sensitive_text
from app.market.ggg_static import STATS_CACHE_KEY, _index_stats
from app.ml.quantile_model import DEFAULT_MODELS_DIR, model_artifact_path
from app.schemas import WatchlistConfig

DEFAULT_API_URL = "http://127.0.0.1:8787"
_DROP_TRADE_KEYS = frozenset(
    {
        "hideout_token",
        "whisper_token",
        "whisper",
        "poesessid",
        "set-cookie",
        "cookie",
        "authorization",
    }
)


@dataclass(frozen=True, slots=True)
class CliContext:
    """Shared read-only CLI configuration."""

    db_path: Path = DEFAULT_DB_PATH
    models_dir: Path = DEFAULT_MODELS_DIR
    api_url: str = DEFAULT_API_URL
    json_mode: bool = False
    compact: bool = False


def open_ro_conn(db_path: Path) -> sqlite3.Connection:
    """Open SQLite strictly read-only (`mode=ro`, `PRAGMA query_only=ON`)."""
    resolved = Path(db_path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Database file not found: {resolved}")
    uri = f"file:{resolved.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON;")
    conn.execute("PRAGMA busy_timeout = 3000;")
    return conn


def table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    if not table_exists(conn, table_name):
        return set()
    return {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}


def parse_json_obj(raw: Any, default: Any = None) -> Any:
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def load_stat_labels_ro(conn: sqlite3.Connection) -> dict[str, str]:
    """Load cached GGG `data/stats` labels without writing or hitting the network."""
    if not table_exists(conn, "static_trade_cache"):
        return {}
    row = conn.execute(
        "SELECT payload_json FROM static_trade_cache WHERE cache_key = ? LIMIT 1",
        (STATS_CACHE_KEY,),
    ).fetchone()
    if row is None or not row["payload_json"]:
        return {}
    payload = parse_json_obj(row["payload_json"])
    return _index_stats(payload) if isinstance(payload, dict) else {}


def make_stat_lookup(labels: dict[str, str]) -> Callable[[str], str | None]:
    """Mirror `GGGStaticCache.get_stat_label` using an in-memory label map."""

    def _lookup(stat_hash: str) -> str | None:
        key = str(stat_hash or "").strip()
        if not key:
            return None
        hit = labels.get(key) or labels.get(key.lower())
        if hit is not None:
            return hit
        if "." in key:
            suffix = key.split(".", 1)[1]
            return labels.get(suffix) or labels.get(suffix.lower())
        return None

    return _lookup


def load_watchlist_config(wl_row: sqlite3.Row) -> WatchlistConfig:
    raw = parse_json_obj(wl_row["config_json"], {})
    if isinstance(raw, dict):
        try:
            return WatchlistConfig.model_validate(raw)
        except Exception:
            pass
    return WatchlistConfig()


def resolve_watchlist(conn: sqlite3.Connection, selector: str) -> sqlite3.Row | None:
    """Resolve a watchlist by search_id, prefix, exact name/label, or substring."""
    q = str(selector or "").strip()
    if not q or not table_exists(conn, "watchlists"):
        return None
    rows = conn.execute("SELECT * FROM watchlists ORDER BY listing_count DESC, created_at DESC").fetchall()
    if not rows:
        return None
    q_low = q.lower()
    for r in rows:
        if str(r["search_id"]) == q:
            return r
    prefix_hits = [r for r in rows if str(r["search_id"]).lower().startswith(q_low)]
    if len(prefix_hits) == 1:
        return prefix_hits[0]
    exact_hits = [
        r for r in rows
        if str(r["item_name"] or "").strip().lower() == q_low
        or str(r["label"] or "").strip().lower() == q_low
        or str(r["item_group"] or "").strip().lower() == q_low
    ]
    if exact_hits:
        return exact_hits[0]
    sub_hits = [
        r for r in rows
        if q_low in str(r["item_name"] or "").lower()
        or q_low in str(r["label"] or "").lower()
        or q_low in str(r["item_group"] or "").lower()
        or q_low in str(r["search_id"]).lower()
    ]
    return sub_hits[0] if sub_hits else (prefix_hits[0] if prefix_hits else None)


def latest_snapshot(conn: sqlite3.Connection, search_id: str) -> sqlite3.Row | None:
    if not table_exists(conn, "model_snapshots"):
        return None
    return conn.execute(
        "SELECT * FROM model_snapshots WHERE search_id = ? ORDER BY id DESC LIMIT 1",
        (search_id,),
    ).fetchone()


def resolve_model_artifact(
    conn: sqlite3.Connection,
    wl_row: sqlite3.Row,
    models_dir: Path,
) -> tuple[str, Path | None]:
    """Return `(model_key, artifact_path_if_exists)` without mutating anything."""
    cols = set(wl_row.keys())
    item_group = wl_row["item_group"] if "item_group" in cols else None
    sid = str(wl_row["search_id"])
    league = str(wl_row["league"])
    mkey = pool_model_key(league, item_group, sid)

    candidates = [
        model_artifact_path(models_dir, mkey),
        models_dir / f"{sid}.pkl",
    ]
    snap = latest_snapshot(conn, sid)
    if snap is not None and snap["artifact_path"]:
        snap_path = Path(str(snap["artifact_path"]))
        candidates.append(snap_path)
    for cand in candidates:
        if cand.is_file():
            return (mkey, cand)
    return (mkey, None)


def load_active_pool_rows(
    conn: sqlite3.Connection,
    wl_row: sqlite3.Row,
    *,
    exclude_listing_id: str | None = None,
) -> list[dict[str, Any]]:
    """Load deduplicated active listings mirroring `Repository.get_pool_active_listings`."""
    cols = set(wl_row.keys())
    item_group = wl_row["item_group"] if "item_group" in cols else None
    sid = str(wl_row["search_id"])
    league = str(wl_row["league"])
    lcols = table_columns(conn, "listings")
    has_net = "socketed_value_exalt" in lcols and "net_price_exalt" in lcols
    extra_sel = ", socketed_value_exalt, net_price_exalt" if has_net else ", NULL AS socketed_value_exalt, NULL AS net_price_exalt"
    life_sel = (
        ", lifecycle_status, sold_confidence"
        if "lifecycle_status" in lcols
        else ", 'active' AS lifecycle_status, NULL AS sold_confidence"
    )
    if is_shared_item_group(item_group):
        sql = (
            f"SELECT listing_id, search_id, league, item_name, item_group, indexed_at, "
            f"first_seen_at, last_seen_at, gone_at, estimated_sold, price_amount, price_currency, "
            f"price_exalt, fx_status, has_buyout_fee, source, features_json{extra_sel}{life_sel} "
            f"FROM listings WHERE LOWER(league) = LOWER(?) AND item_group = ? AND gone_at IS NULL "
            f"ORDER BY last_seen_at DESC"
        )
        raw_rows = conn.execute(sql, (league, item_group)).fetchall()
    else:
        sql = (
            f"SELECT listing_id, search_id, league, item_name, item_group, indexed_at, "
            f"first_seen_at, last_seen_at, gone_at, estimated_sold, price_amount, price_currency, "
            f"price_exalt, fx_status, has_buyout_fee, source, features_json{extra_sel}{life_sel} "
            f"FROM listings WHERE search_id = ? AND gone_at IS NULL "
            f"ORDER BY last_seen_at DESC"
        )
        raw_rows = conn.execute(sql, (sid,)).fetchall()
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for r in raw_rows:
        lid = str(r["listing_id"])
        if exclude_listing_id and lid == exclude_listing_id:
            continue
        if lid in seen:
            continue
        seen.add(lid)
        d = dict(r)
        d["features"] = parse_json_obj(d.get("features_json"), {})
        out.append(d)
    return out


def scrub_trade_payload(obj: Any) -> Any:
    """Recursively remove trade tokens/whispers and scrub account discriminators."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in _DROP_TRADE_KEYS or "token" in kl or "secret" in kl or "cookie" in kl or "poesessid" in kl:
                cleaned[str(k)] = REDACTED
            else:
                cleaned[str(k)] = scrub_trade_payload(v)
        return cleaned
    if isinstance(obj, list):
        return [scrub_trade_payload(v) for v in obj]
    if isinstance(obj, str):
        return scrub_sensitive_text(obj)
    return obj


def fetch_live_api(api_url: str, path: str, timeout: float = 2.0) -> dict[str, Any]:
    """Safely query the local FloorWatch HTTP API without failing if stopped."""
    url = api_url.rstrip("/") + "/" + path.lstrip("/")
    try:
        resp = httpx.get(url, timeout=timeout)
        try:
            body: Any = resp.json()
        except ValueError:
            body = resp.text[:400]
        return {
            "reachable": True,
            "url": url,
            "status_code": resp.status_code,
            "data": body,
            "error": None,
        }
    except Exception as exc:
        return {
            "reachable": False,
            "url": url,
            "status_code": None,
            "data": None,
            "error": scrub_sensitive_text(f"{type(exc).__name__}: {exc}"),
        }
