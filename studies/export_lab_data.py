"""Read-only anonymized CSV exporter for PoE2 FloorWatch offline R / MATLAB studies."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import secrets
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.db.price_history_repo import compute_tts_bounds
from app.features.corruption import classify_corrupted_rolls
from app.ml.hierarchy import _bucket_hierarchy, canonical_enchant_key
from app.ml.variants import discover_mutually_exclusive_variants, extract_variant_tag

DEFAULT_DB_PATH = BACKEND_DIR / "data" / "floorwatch.db"
DEFAULT_OUT_DIR = ROOT_DIR / "studies" / "snapshots" / "latest"


def _parse_iso(ts: str | None) -> datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    text = ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _parse_json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def _num_or_blank(val: Any, digits: int | None = None) -> Any:
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return ""
    fv = float(val)
    if not math.isfinite(fv):
        return ""
    return round(fv, digits) if digits is not None else fv


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    resolved = db_path.resolve()
    uri = f"file:{resolved.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def _anonymize_seller(raw_name: Any, salt: str, cache: dict[str, int]) -> int | str:
    if not isinstance(raw_name, str) or not raw_name.strip():
        return ""
    key = hashlib.sha256(f"{salt}:{raw_name.strip().lower()}".encode("utf-8")).hexdigest()
    if key not in cache:
        cache[key] = len(cache) + 1
    return cache[key]


def _event_status_code(lifecycle_status: str) -> int:
    if lifecycle_status in ("gone_verified", "removed_fast"):
        return 1
    if lifecycle_status == "repriced":
        return 2
    if lifecycle_status == "removed_slow":
        return 3
    return 0


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def export_lab_snapshot(
    db_path: Path = DEFAULT_DB_PATH,
    out_dir: Path = DEFAULT_OUT_DIR,
    now: datetime | None = None,
) -> dict[str, int]:
    """Export anonymized flat CSV tables from `db_path` (strictly read-only) into `out_dir`."""
    now_dt = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    salt = secrets.token_hex(16)
    seller_cache: dict[str, int] = {}

    conn = _open_readonly(db_path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        raw_rows = conn.execute(
            """
            SELECT l.listing_id, l.search_id,
                   COALESCE(l.league, w.league) AS league,
                   COALESCE(l.item_name, w.item_name, w.label) AS item_name,
                   COALESCE(l.item_group, w.item_group) AS item_group,
                   l.indexed_at, l.first_seen_at, l.last_seen_at,
                   l.last_verified_at, l.gone_at, l.lifecycle_status,
                   l.estimated_sold, l.sold_confidence,
                   l.price_amount, l.price_currency, l.price_exalt,
                   l.socketed_value_exalt, l.net_price_exalt,
                   l.fx_status, l.has_buyout_fee, l.source, l.features_json
            FROM listings l
            LEFT JOIN watchlists w ON l.search_id = w.search_id
            WHERE l.fx_status = 'ok' AND l.price_exalt IS NOT NULL AND l.price_exalt > 0
            ORDER BY l.last_seen_at DESC
            """
        ).fetchall()

        # Deduplicate across sibling searches by (item_group, listing_id), preferring latest / gone rows.
        dedup: dict[tuple[str, str], dict[str, Any]] = {}
        for r in raw_rows:
            rd = dict(r)
            ig = str(rd.get("item_group") or f"search:{rd['search_id']}")
            key = (ig, str(rd["listing_id"]))
            if key not in dedup:
                dedup[key] = rd

        # Discover mutually-exclusive variants per pool so bucket_key matches production exactly.
        by_group: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
        for (_ig, _lid), rd in dedup.items():
            feats = _parse_json(rd.get("features_json"))
            ig = str(rd.get("item_group") or f"search:{rd['search_id']}")
            by_group.setdefault(ig, []).append((rd, feats))

        listing_rows: list[dict[str, Any]] = []
        mod_rows: list[dict[str, Any]] = []

        for ig, items in sorted(by_group.items()):
            variant_hashes, _ = discover_mutually_exclusive_variants([f for _, f in items])
            # Pick top-2 most common variable explicit hashes per pool for convenience wide columns.
            var_counts: dict[str, int] = {}
            for _rd, feats in items:
                mvals = feats.get("mod_values") or {}
                mbounds = feats.get("mod_bounds") or {}
                for h in feats.get("explicit_stat_hashes") or list(mvals.keys()):
                    if h in mvals:
                        b = mbounds.get(h)
                        if not isinstance(b, (list, tuple)) or len(b) != 2 or float(b[1]) != float(b[0]):
                            var_counts[str(h)] = var_counts.get(str(h), 0) + 1
            top_hashes = [h for h, _ in sorted(var_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:2]]

            for rd, feats in items:
                px = float(rd["price_exalt"])
                corrupted = bool(feats.get("corrupted", False))
                mvals = feats.get("mod_values") if isinstance(feats.get("mod_values"), dict) else {}
                mbounds = feats.get("mod_bounds") if isinstance(feats.get("mod_bounds"), dict) else {}
                mlabels = feats.get("mod_labels") if isinstance(feats.get("mod_labels"), dict) else {}
                exp_hashes = feats.get("explicit_stat_hashes") if isinstance(feats.get("explicit_stat_hashes"), list) else []
                enc_hashes = feats.get("enchant_hashes") if isinstance(feats.get("enchant_hashes"), list) else []
                special = feats.get("special_mod_counts") if isinstance(feats.get("special_mod_counts"), dict) else {}
                pseudo = feats.get("pseudo_stats") if isinstance(feats.get("pseudo_stats"), dict) else {}
                lstats = feats.get("local_stats") if isinstance(feats.get("local_stats"), dict) else {}
                affixes = feats.get("affix_counts") if isinstance(feats.get("affix_counts"), dict) else {}

                over_c, under_c, vaal_regime = classify_corrupted_rolls(corrupted, mvals, mbounds, exp_hashes)
                enc_key = canonical_enchant_key(enc_hashes)
                v_tag = extract_variant_tag(feats, variant_hashes)
                skill = int(feats.get("granted_skill_level") or 0)
                sock = int(feats.get("socket_count") or 0)
                chain = _bucket_hierarchy(skill, sock, corrupted, enc_key, vaal_regime=vaal_regime, variant_tag=v_tag)
                bucket_key = chain[0]
                parent_bucket_key = chain[1] if len(chain) > 1 else "__global__"

                idx_dt = _parse_iso(rd.get("indexed_at"))
                gone_dt = _parse_iso(rd.get("gone_at"))
                last_dt = _parse_iso(rd.get("last_seen_at")) or now_dt
                end_dt = gone_dt if gone_dt is not None else max(last_dt, now_dt)
                age_h = max(0.0, (now_dt - idx_dt).total_seconds() / 3600.0) if idx_dt else _num_or_blank(feats.get("age_hours"), 2)
                obs_dur_h = max(0.01, (end_dt - idx_dt).total_seconds() / 3600.0) if idx_dt else ""
                tts_lo, tts_hi = compute_tts_bounds(rd.get("indexed_at"), rd.get("last_verified_at"), rd.get("gone_at"))
                lifecycle = str(rd.get("lifecycle_status") or ("gone_verified" if gone_dt else "active"))

                r1_h = top_hashes[0] if len(top_hashes) >= 1 else ""
                r2_h = top_hashes[1] if len(top_hashes) >= 2 else ""
                r1_b = mbounds.get(r1_h) if r1_h else None

                listing_rows.append({
                    "listing_id": rd["listing_id"],
                    "item_name": rd.get("item_name") or feats.get("item_name") or "",
                    "item_group": ig,
                    "league": rd.get("league") or "",
                    "seller_anon_id": _anonymize_seller(feats.get("account_name"), salt, seller_cache),
                    "rarity": str(feats.get("rarity") or ""),
                    "identified": int(bool(feats.get("identified", True))),
                    "source": str(rd.get("source") or ""),
                    "price_amount": _num_or_blank(rd.get("price_amount"), 4),
                    "price_currency": str(rd.get("price_currency") or ""),
                    "price_exalt": round(px, 4),
                    "log_price": round(math.log(px), 6),
                    "net_price_exalt": _num_or_blank(rd.get("net_price_exalt"), 4),
                    "socketed_value_exalt": _num_or_blank(rd.get("socketed_value_exalt"), 4),
                    "fee_gold": _num_or_blank(feats.get("fee_gold"), 0),
                    "has_buyout_fee": int(bool(rd.get("has_buyout_fee"))),
                    "bucket_key": bucket_key,
                    "parent_bucket_key": parent_bucket_key,
                    "granted_skill_level": skill,
                    "socket_count": sock,
                    "empty_socket_count": int(feats.get("empty_socket_count") or 0),
                    "corrupted": int(corrupted),
                    "vaal_regime": vaal_regime,
                    "corrupted_over_rolls": over_c,
                    "corrupted_under_rolls": under_c,
                    "enchant_key": enc_key,
                    "variant_tag": v_tag or "",
                    "quality": int(feats.get("quality") or 0),
                    "ilvl": int(feats.get("ilvl") or 0),
                    "sanctified": int(special.get("sanctified") or 0),
                    "twice_corrupted": int(special.get("twice_corrupted") or 0),
                    "mutated": int(special.get("mutated") or 0),
                    "corrupted_implicit": int(special.get("corrupted_implicit") or 0),
                    "indexed_at": rd.get("indexed_at") or "",
                    "first_seen_at": rd.get("first_seen_at") or "",
                    "last_seen_at": rd.get("last_seen_at") or "",
                    "last_verified_at": rd.get("last_verified_at") or "",
                    "gone_at": rd.get("gone_at") or "",
                    "lifecycle_status": lifecycle,
                    "estimated_sold": int(rd["estimated_sold"]) if rd.get("estimated_sold") is not None else 0,
                    "sold_confidence": _num_or_blank(rd.get("sold_confidence"), 3),
                    "age_hours": round(age_h, 3) if isinstance(age_h, float) else age_h,
                    "observed_duration_hours": round(obs_dur_h, 3) if isinstance(obs_dur_h, float) else obs_dur_h,
                    "tts_lower_hours": _num_or_blank(tts_lo, 3),
                    "tts_upper_hours": _num_or_blank(tts_hi, 3),
                    "event_status": _event_status_code(lifecycle),
                    "total_ele_res": _num_or_blank(pseudo.get("total_ele_res"), 2),
                    "total_all_res": _num_or_blank(pseudo.get("total_all_res"), 2),
                    "effective_life_es": _num_or_blank(pseudo.get("effective_life_es"), 2),
                    "total_life": _num_or_blank(pseudo.get("total_life"), 2),
                    "move_speed": _num_or_blank(pseudo.get("move_speed"), 2),
                    "defense_total": _num_or_blank(pseudo.get("defense_total"), 2),
                    "open_prefixes": _num_or_blank(affixes.get("open_prefixes"), 0),
                    "open_suffixes": _num_or_blank(affixes.get("open_suffixes"), 0),
                    "pdps": _num_or_blank(lstats.get("pdps"), 2),
                    "edps": _num_or_blank(lstats.get("edps"), 2),
                    "dps": _num_or_blank(lstats.get("dps"), 2),
                    "roll_1_hash": r1_h,
                    "roll_1_val": _num_or_blank(mvals.get(r1_h), 3) if r1_h else "",
                    "roll_1_lo": _num_or_blank(r1_b[0], 3) if isinstance(r1_b, (list, tuple)) and len(r1_b) == 2 else "",
                    "roll_1_hi": _num_or_blank(r1_b[1], 3) if isinstance(r1_b, (list, tuple)) and len(r1_b) == 2 else "",
                    "roll_2_hash": r2_h,
                    "roll_2_val": _num_or_blank(mvals.get(r2_h), 3) if r2_h else "",
                })

                for h, val in mvals.items():
                    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                        continue
                    fv = float(val)
                    rb = mbounds.get(h)
                    lo = float(rb[0]) if isinstance(rb, (list, tuple)) and len(rb) == 2 else None
                    hi = float(rb[1]) if isinstance(rb, (list, tuple)) and len(rb) == 2 else None
                    if lo is not None and hi is not None and lo > hi:
                        lo, hi = hi, lo
                    mod_rows.append({
                        "listing_id": rd["listing_id"],
                        "item_group": ig,
                        "stat_hash": str(h),
                        "stat_label": str(mlabels.get(h) or h),
                        "value": round(fv, 4),
                        "bound_lo": _num_or_blank(lo, 4),
                        "bound_hi": _num_or_blank(hi, 4),
                        "is_over_roll": int(corrupted and hi is not None and fv > hi + 1e-9),
                        "is_under_roll": int(corrupted and lo is not None and fv < lo - 1e-9),
                    })

        event_rows: list[dict[str, Any]] = []
        if "live_events" in tables:
            for r in conn.execute(
                """
                SELECT listing_id, item_name, received_at, listed_exalt,
                       pareto_floor_exalt, model_floor_exalt, effective_floor_exalt,
                       discount_pct, abs_savings_exalt, roll_top_pct, tier,
                       alert_dispatched, explanation_json
                FROM live_events ORDER BY id DESC
                """
            ).fetchall():
                exp = _parse_json(r["explanation_json"])
                event_rows.append({
                    "listing_id": r["listing_id"],
                    "item_name": r["item_name"],
                    "received_at": r["received_at"],
                    "listed_exalt": _num_or_blank(r["listed_exalt"], 4),
                    "pareto_floor_exalt": _num_or_blank(r["pareto_floor_exalt"], 4),
                    "model_floor_exalt": _num_or_blank(r["model_floor_exalt"], 4),
                    "effective_floor_exalt": _num_or_blank(r["effective_floor_exalt"], 4),
                    "discount_pct": _num_or_blank(r["discount_pct"], 5),
                    "abs_savings_exalt": _num_or_blank(r["abs_savings_exalt"], 4),
                    "roll_top_pct": _num_or_blank(r["roll_top_pct"], 3),
                    "deal_score": _num_or_blank(exp.get("deal_score"), 2),
                    "confidence_score": _num_or_blank(exp.get("confidence_score"), 2),
                    "snr_sigma": _num_or_blank(exp.get("snr_sigma"), 4),
                    "bucket_sigma": _num_or_blank(exp.get("bucket_sigma"), 4),
                    "tier": int(r["tier"]),
                    "mode": str(exp.get("mode") or "pareto_only"),
                    "alert_dispatched": int(bool(r["alert_dispatched"])),
                })

        history_rows: list[dict[str, Any]] = []
        if "listing_price_history" in tables:
            prev_px: dict[tuple[str, str], float] = {}
            for r in conn.execute(
                """
                SELECT h.search_id, h.listing_id,
                       COALESCE(l.item_name, w.item_name, '') AS item_name,
                       h.observed_at, h.price_amount, h.price_currency, h.price_exalt, h.source
                FROM listing_price_history h
                LEFT JOIN listings l ON l.search_id = h.search_id AND l.listing_id = h.listing_id
                LEFT JOIN watchlists w ON w.search_id = h.search_id
                ORDER BY h.search_id, h.listing_id, h.observed_at ASC, h.id ASC
                """
            ).fetchall():
                k = (str(r["search_id"]), str(r["listing_id"]))
                cur_px = float(r["price_exalt"]) if r["price_exalt"] is not None else None
                drop_pct: float | str = ""
                if cur_px is not None and k in prev_px and prev_px[k] > 0.0:
                    drop_pct = round((cur_px - prev_px[k]) / prev_px[k], 5)
                if cur_px is not None:
                    prev_px[k] = cur_px
                history_rows.append({
                    "listing_id": r["listing_id"],
                    "item_name": r["item_name"],
                    "observed_at": r["observed_at"],
                    "price_amount": _num_or_blank(r["price_amount"], 4),
                    "price_currency": r["price_currency"],
                    "price_exalt": _num_or_blank(cur_px, 4),
                    "source": r["source"],
                    "drop_from_prev_pct": drop_pct,
                })
    finally:
        conn.close()

    out_dir.mkdir(parents=True, exist_ok=True)
    l_cols = list(listing_rows[0].keys()) if listing_rows else ["listing_id", "item_name", "item_group", "price_exalt", "log_price"]
    m_cols = list(mod_rows[0].keys()) if mod_rows else ["listing_id", "item_group", "stat_hash", "stat_label", "value", "bound_lo", "bound_hi", "is_over_roll", "is_under_roll"]
    e_cols = list(event_rows[0].keys()) if event_rows else ["listing_id", "item_name", "received_at", "listed_exalt", "effective_floor_exalt", "tier"]
    h_cols = list(history_rows[0].keys()) if history_rows else ["listing_id", "item_name", "observed_at", "price_amount", "price_currency", "price_exalt", "source", "drop_from_prev_pct"]

    _write_csv(out_dir / "listings.csv", l_cols, listing_rows)
    _write_csv(out_dir / "mods_long.csv", m_cols, mod_rows)
    _write_csv(out_dir / "live_events.csv", e_cols, event_rows)
    _write_csv(out_dir / "price_history.csv", h_cols, history_rows)

    return {
        "listings": len(listing_rows),
        "mods_long": len(mod_rows),
        "live_events": len(event_rows),
        "price_history": len(history_rows),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Export anonymized read-only CSVs for R / MATLAB offline studies.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="Path to SQLite database (opened read-only).")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR, help="Output directory for exported CSVs.")
    args = parser.parse_args()
    counts = export_lab_snapshot(db_path=args.db, out_dir=args.out)
    print(json.dumps({"out_dir": str(args.out.resolve()), "counts": counts}, indent=2))


if __name__ == "__main__":
    main()
