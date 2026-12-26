"""Auto-watchlist suggestion engine calibrating tier thresholds and PoE2 trade URLs."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any

import numpy as np

from app.features.direct_url import _encode_trade_url, _resolve_trade_target
from app.schemas import ExtractedItem, ModelDiagnostics, WatchlistConfig
from app.schemas_v2 import DesiredPref, WatchlistSuggestion

_BUCKET_SOCK_RE = re.compile(r"sock(\d+)")
_BUCKET_CORR_RE = re.compile(r"corr([01*])")
_STAT_PREFIXES: tuple[str, ...] = (
    "explicit.", "implicit.", "enchant.", "fractured.", "desecrated.", "mutated.", "rune.",
)
_EQUIP_FILTER_MAP: dict[str, str] = {
    "dps": "dps", "pdps": "pdps", "edps": "edps", "ar": "ar", "ev": "ev", "es": "es",
    "aps": "aps", "crit": "crit", "socket_count": "total_augment_sockets",
    "empty_socket_count": "empty_augment_sockets",
}
_TYPE_FILTER_MAP: dict[str, str] = {"quality": "quality", "ilvl": "ilvl"}


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _load_feats(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("features")
    if isinstance(raw, ExtractedItem):
        return raw.model_dump()
    if isinstance(raw, dict):
        return raw
    fj = row.get("features_json")
    if isinstance(fj, dict):
        return fj
    if isinstance(fj, str) and fj:
        try:
            parsed = json.loads(fj)
            if isinstance(parsed, dict):
                return parsed
        except (TypeError, ValueError):
            pass
    return row


def _infer_item_meta(pool_rows: list[dict[str, Any]], item_group: str, item_name: str) -> tuple[str, bool]:
    base_counts: Counter[str] = Counter()
    id_votes = total_votes = 0
    for row in pool_rows:
        if not isinstance(row, dict):
            continue
        feats = _load_feats(row)
        bt = str(feats.get("base_type") or "").strip()
        if bt:
            base_counts[bt] += 1
        if "identified" in feats and feats["identified"] is not None:
            total_votes += 1
            id_votes += int(bool(feats["identified"]))
    base_type = base_counts.most_common(1)[0][0] if base_counts else ""
    if item_group.startswith("unid:"):
        identified = False
    else:
        identified = (id_votes >= total_votes / 2.0) if total_votes > 0 else True
    if not base_type and not identified:
        base_type = item_name.replace("Unidentified ", "", 1).strip()
    return base_type, identified


def _pool_price_stats(
    pool_rows: list[dict[str, Any]], diagnostics: ModelDiagnostics | None
) -> tuple[float, float, float] | None:
    ok_prices: list[float] = []
    any_prices: list[float] = []
    for row in pool_rows:
        rp = row.get("price_exalt") if isinstance(row, dict) else None
        if rp is None or isinstance(rp, bool) or not isinstance(rp, (int, float)) or not math.isfinite(float(rp)) or float(rp) <= 0.0:
            continue
        fp = float(rp)
        any_prices.append(fp)
        if row.get("fx_status") == "ok":
            ok_prices.append(fp)
    prices = ok_prices or any_prices
    if not prices:
        return None
    arr = np.asarray(prices, dtype=np.float64)
    p20 = float(np.quantile(arr, 0.20))
    p50 = max(p20, float(np.quantile(arr, 0.50)))
    sigma: float | None = None
    if diagnostics is not None:
        raw_sig = diagnostics.oof_sigma
        if raw_sig is None and isinstance(diagnostics.feature_schema, dict):
            extra = diagnostics.feature_schema.get("diagnostics_extra")
            raw_sig = extra.get("oof_sigma") if isinstance(extra, dict) else None
        if isinstance(raw_sig, (int, float)) and not isinstance(raw_sig, bool) and math.isfinite(float(raw_sig)) and float(raw_sig) > 0.0:
            sigma = float(raw_sig)
    if sigma is None:
        logs = np.log(arr)
        sigma = max(0.05, 1.4826 * float(np.median(np.abs(logs - float(np.median(logs))))))
    return p20, p50, sigma


def _calibrate_thresholds(p20_exalt: float, sigma: float) -> tuple[dict[str, float], float]:
    t1 = round(min(0.30, max(0.15, 0.12 + 0.6 * sigma)), 3)
    t2 = round(min(0.45, max(0.25, 0.20 + 1.0 * sigma)), 3)
    t3 = round(min(0.65, max(0.40, 0.32 + 1.4 * sigma)), 3)
    return {"t1_discount_pct": t1, "t2_discount_pct": t2, "t3_discount_pct": t3}, max(10.0, round(0.15 * p20_exalt, 1))


def _bound_dict(val: float, polarity: str) -> dict[str, int | float]:
    num: int | float = int(val) if float(val).is_integer() else round(float(val), 2)
    return {"max": num} if polarity == "lower" else {"min": num}


def _build_suggestion_trade_url(
    search_url: str | None, league: str, item_name: str, base_type: str,
    identified: bool, price_max: int | float, bucket_key: str, desired_prefs: list[DesiredPref],
) -> str | None:
    resolved = _resolve_trade_target(search_url, league, item_name, base_type, None)
    if resolved is None:
        return None
    origin, is_poe2_domain, league_clean, name_clean, base_clean, _ = resolved
    stat_filters: list[dict[str, Any]] = []
    equipment_filters: dict[str, Any] = {}
    type_filters: dict[str, Any] = {}
    misc_filters: dict[str, Any] = {}

    if bucket_key != "__pool__":
        if (m_sock := _BUCKET_SOCK_RE.search(bucket_key)) is not None:
            sv = int(m_sock.group(1))
            equipment_filters["total_augment_sockets"] = {"min": sv, "max": sv}
        if (m_corr := _BUCKET_CORR_RE.search(bucket_key)) is not None and m_corr.group(1) in ("0", "1"):
            misc_filters["corrupted"] = {"option": "true" if m_corr.group(1) == "1" else "false"}

    seen_stats: set[str] = set()
    for pref in desired_prefs:
        if pref.min_value is None or not math.isfinite(float(pref.min_value)):
            continue
        raw_t = pref.target.strip()
        t = raw_t[5:] if raw_t.startswith("stat.") else raw_t
        bnd = _bound_dict(float(pref.min_value), "lower" if pref.polarity == "lower" else "higher")
        if t.startswith(_STAT_PREFIXES):
            if t not in seen_stats and len(stat_filters) < 6:
                seen_stats.add(t)
                stat_filters.append({"id": t, "value": bnd, "disabled": False})
        elif t in _EQUIP_FILTER_MAP:
            fk = _EQUIP_FILTER_MAP[t]
            ex = equipment_filters.get(fk)
            if isinstance(ex, dict):
                if "min" in bnd:
                    ex["min"] = max(ex["min"], bnd["min"]) if "min" in ex else bnd["min"]
                if "max" in bnd:
                    ex["max"] = min(ex["max"], bnd["max"]) if "max" in ex else bnd["max"]
            else:
                equipment_filters[fk] = bnd
        elif t in _TYPE_FILTER_MAP:
            type_filters[_TYPE_FILTER_MAP[t]] = bnd

    trade_filters: dict[str, Any] = {"price": {"option": "exalted", "max": price_max}}
    query: dict[str, Any] = {"status": {"option": "securable"}}
    if identified and name_clean:
        query["name"] = name_clean
    if base_clean:
        query["type"] = base_clean
    elif not identified and name_clean:
        query["type"] = name_clean
    query["stats"] = [{"type": "and", "filters": stat_filters}]
    groups = (
        ("type_filters", type_filters), ("equipment_filters", equipment_filters),
        ("misc_filters", misc_filters), ("trade_filters", trade_filters),
    )
    query["filters"] = {k: {"filters": v} for k, v in groups if v}
    return _encode_trade_url(origin, is_poe2_domain, league_clean, query)


def _make_diff_summary(cfg: WatchlistConfig, tiers: dict[str, float], min_savings: float) -> dict[str, Any]:
    return {
        "t1_discount_pct": {"old": cfg.tiers.t1_discount_pct, "new": tiers["t1_discount_pct"]},
        "t2_discount_pct": {"old": cfg.tiers.t2_discount_pct, "new": tiers["t2_discount_pct"]},
        "t3_discount_pct": {"old": cfg.tiers.t3_discount_pct, "new": tiers["t3_discount_pct"]},
        "min_savings_exalt": {"old": cfg.min_savings_exalt, "new": min_savings},
    }


def generate_suggestions(
    league: str,
    item_group: str,
    item_name: str,
    source_search_id: str | None,
    current_config: WatchlistConfig | None,
    search_url: str | None,
    pool_rows: list[dict[str, Any]],
    diagnostics: ModelDiagnostics | None,
    min_samples: int = 200,
    bucket_min_samples: int = 40,
) -> list[WatchlistSuggestion]:
    """Generate non-destructive pool and bucket watchlist threshold suggestions."""
    if len(pool_rows) < min_samples:
        return []
    stats = _pool_price_stats(pool_rows, diagnostics)
    if stats is None:
        return []

    cfg = current_config if current_config is not None else WatchlistConfig()
    league_low, now_iso = league.strip().lower(), _now_utc_iso()
    base_type, identified = _infer_item_meta(pool_rows, item_group, item_name)
    diag_extra = (
        diagnostics.feature_schema.get("diagnostics_extra", {})
        if diagnostics is not None and isinstance(diagnostics.feature_schema, dict)
        else {}
    )
    top_drivers = list(diag_extra.get("top_drivers") or []) if isinstance(diag_extra, dict) else []

    def _build_one(bucket_key: str, sample_count: int, p20: float, p50: float, sigma: float) -> WatchlistSuggestion:
        tiers, min_savings = _calibrate_thresholds(p20, sigma)
        price_max: int | float = max(1, int(round(p20 * 1.05))) if p20 >= 1.0 else round(p20 * 1.05, 2)
        trade_url = _build_suggestion_trade_url(
            search_url, league, item_name, base_type, identified, price_max, bucket_key, cfg.desired_prefs
        )
        return WatchlistSuggestion(
            suggestion_key=f"{league_low}|{item_group}|{bucket_key}",
            league=league, item_group=item_group, item_name=item_name,
            source_search_id=source_search_id, bucket_key=bucket_key,
            sample_count=int(sample_count), status="pending",
            suggested_tiers=tiers, suggested_min_savings_exalt=min_savings,
            top_drivers=top_drivers, price_max_exalt=float(price_max),
            p20_exalt=round(p20, 2), p50_exalt=round(p50, 2), oof_sigma=round(sigma, 4),
            trade_url=trade_url, diff_summary=_make_diff_summary(cfg, tiers, min_savings),
            created_at=now_iso, updated_at=now_iso,
        )

    p20_pool, p50_pool, sigma_pool = stats
    suggestions = [_build_one("__pool__", len(pool_rows), p20_pool, p50_pool, sigma_pool)]
    raw_buckets = diag_extra.get("buckets") if isinstance(diag_extra, dict) else None
    if isinstance(raw_buckets, list):
        eligible = [
            b for b in raw_buckets
            if isinstance(b, dict) and b.get("bucket_key") and b.get("bucket_key") != "__pool__"
            and int(b.get("sample_count") or 0) >= bucket_min_samples
            and float(b.get("p20_exalt") or 0.0) > 0.0
        ]
        eligible.sort(key=lambda b: (-int(b["sample_count"]), str(b["bucket_key"])))
        for b in eligible[:5]:
            bp20 = float(b["p20_exalt"])
            bp50 = max(bp20, float(b.get("p50_exalt") or bp20))
            bsig = float(b.get("oof_sigma") or sigma_pool)
            suggestions.append(_build_one(str(b["bucket_key"]), int(b["sample_count"]), bp20, bp50, bsig if bsig > 0.0 else sigma_pool))
    return suggestions
