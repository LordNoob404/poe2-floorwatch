"""Read-only CLI command: inspect (single-listing X-ray + dry-run rescore)."""

from __future__ import annotations

import argparse
from typing import Any

from app.cli.formatters import emit, fmt_age, fmt_ex, fmt_num, fmt_pct, render_table, short_id
from app.cli.store import (
    CliContext,
    load_active_pool_rows,
    load_stat_labels_ro,
    load_watchlist_config,
    make_stat_lookup,
    open_ro_conn,
    parse_json_obj,
    resolve_model_artifact,
    scrub_trade_payload,
    table_columns,
    table_exists,
)
from app.features.extractor import PoE2FeatureExtractor
from app.logging_bus import scrub_sensitive_text
from app.ml.scorer import FloorScorer
from app.schemas import ExtractedItem


def _find_listing_rows(conn: Any, prefix: str) -> tuple[str, list[Any]]:
    q = str(prefix or "").strip()
    if not q:
        raise ValueError("Listing ID or prefix is required.")
    if table_exists(conn, "listings"):
        exact = conn.execute("SELECT * FROM listings WHERE listing_id = ? ORDER BY last_seen_at DESC", (q,)).fetchall()
        if exact:
            return ("listings", exact)
        pref = conn.execute("SELECT * FROM listings WHERE listing_id LIKE ? ORDER BY last_seen_at DESC LIMIT 20", (f"{q}%",)).fetchall()
        if pref:
            distinct_ids = list(dict.fromkeys(str(r["listing_id"]) for r in pref))
            if len(distinct_ids) > 1:
                raise ValueError(f"Ambiguous listing prefix '{q}' matches: {', '.join(short_id(i, 16) for i in distinct_ids[:8])}")
            return ("listings", [r for r in pref if str(r["listing_id"]) == distinct_ids[0]])
    if table_exists(conn, "live_events"):
        ev_rows = conn.execute("SELECT * FROM live_events WHERE listing_id LIKE ? ORDER BY id DESC LIMIT 20", (f"{q}%",)).fetchall()
        if ev_rows:
            distinct_ids = list(dict.fromkeys(str(r["listing_id"]) for r in ev_rows))
            if len(distinct_ids) > 1:
                raise ValueError(f"Ambiguous event prefix '{q}' matches: {', '.join(short_id(i, 16) for i in distinct_ids[:8])}")
            return ("live_events", [r for r in ev_rows if str(r["listing_id"]) == distinct_ids[0]])
    raise ValueError(f"No listing or event found matching '{q}'.")


def _compare_mods(stored_feats: dict[str, Any], reparsed: ExtractedItem | None, lookup: Any) -> list[dict[str, Any]]:
    sv_map = stored_feats.get("mod_values") if isinstance(stored_feats.get("mod_values"), dict) else {}
    sl_map = stored_feats.get("mod_labels") if isinstance(stored_feats.get("mod_labels"), dict) else {}
    sb_map = stored_feats.get("mod_bounds") if isinstance(stored_feats.get("mod_bounds"), dict) else {}
    rv_map = reparsed.mod_values if reparsed is not None else {}
    rl_map = reparsed.mod_labels if reparsed is not None else {}
    rb_map = reparsed.mod_bounds if reparsed is not None else {}

    out: list[dict[str, Any]] = []
    for h in dict.fromkeys([*sv_map.keys(), *rv_map.keys()]):
        sv, rv = sv_map.get(h), rv_map.get(h)
        mismatch = False
        if reparsed is not None:
            mismatch = ((sv is None) != (rv is None)) or (sv is not None and rv is not None and abs(float(sv) - float(rv)) > 1e-6)
        out.append({
            "stat_hash": h, "label": rl_map.get(h) or sl_map.get(h) or h,
            "ggg_template": lookup(h), "stored_val": sv, "reparsed_val": rv,
            "bounds": rb_map.get(h) or sb_map.get(h), "mismatch": mismatch,
        })
    return out


def cmd_inspect(ctx: CliContext, args: argparse.Namespace) -> int:
    conn = open_ro_conn(ctx.db_path)
    try:
        source_tbl, rows = _find_listing_rows(conn, args.listing_id)
        stat_lookup = make_stat_lookup(load_stat_labels_ro(conn))
        primary = rows[0]
        lid, sid = str(primary["listing_id"]), str(primary["search_id"])
        wl_row = conn.execute("SELECT * FROM watchlists WHERE search_id = ? LIMIT 1", (sid,)).fetchone()

        stored_feats: dict[str, Any] = {}
        raw_obj: dict[str, Any] | None = None
        reparsed: ExtractedItem | None = None
        rescore_data: dict[str, Any] | None = None
        comparable_rows: list[dict[str, Any]] = []

        if source_tbl == "listings":
            lcols = table_columns(conn, "listings")
            stored_feats = parse_json_obj(primary["features_json"], {}) or {}
            raw_obj = parse_json_obj(primary["raw_json"], None)
            if isinstance(raw_obj, dict) and isinstance(raw_obj.get("item"), dict):
                reparsed = PoE2FeatureExtractor(stat_label_lookup=stat_lookup).extract(raw_obj)
            meta: dict[str, Any] = {
                "source_table": "listings", "listing_id": lid, "search_id": sid,
                "item_name": primary["item_name"] or stored_feats.get("item_name"), "league": primary["league"],
                "price_amount": primary["price_amount"], "price_currency": primary["price_currency"],
                "price_exalt": primary["price_exalt"],
                "net_price_exalt": primary["net_price_exalt"] if "net_price_exalt" in lcols else stored_feats.get("net_price_exalt"),
                "socketed_value_exalt": primary["socketed_value_exalt"] if "socketed_value_exalt" in lcols else stored_feats.get("socketed_value_exalt"),
                "fx_status": primary["fx_status"], "has_buyout_fee": bool(primary["has_buyout_fee"]),
                "indexed_at": primary["indexed_at"], "age": fmt_age(primary["indexed_at"]),
                "lifecycle_status": primary["lifecycle_status"] if "lifecycle_status" in lcols else ("gone" if primary["gone_at"] else "active"),
                "estimated_sold": bool(primary["estimated_sold"]), "corrupted": bool(stored_feats.get("corrupted", False)),
                "socket_count": int(stored_feats.get("socket_count") or 0),
                "empty_socket_count": int(stored_feats.get("empty_socket_count") or 0),
                "filled_socket_count": int(stored_feats.get("filled_socket_count") or 0),
                "socketed_rune_names": stored_feats.get("socketed_rune_names") or [],
                "ilvl": int(stored_feats.get("ilvl") or 0), "quality": int(stored_feats.get("quality") or 0),
                "granted_skill_level": int(stored_feats.get("granted_skill_level") or 0),
                "account_name": scrub_sensitive_text(str(stored_feats.get("account_name") or "")) or None,
                "enchant_hashes": stored_feats.get("enchant_hashes") or [], "watchlist_matches": len(rows),
            }
        else:
            exp = parse_json_obj(primary["explanation_json"], {}) or {}
            meta = {
                "source_table": "live_events", "listing_id": lid, "search_id": sid,
                "item_name": primary["item_name"], "league": wl_row["league"] if wl_row else None,
                "price_amount": primary["price_amount"], "price_currency": primary["price_currency"],
                "price_exalt": primary["listed_exalt"], "fx_status": exp.get("fx_status"),
                "indexed_at": exp.get("indexed_at"), "age": fmt_age(exp.get("indexed_at")),
                "corrupted": bool(exp.get("corrupted", False)), "socket_count": int(exp.get("socket_count") or 0),
                "account_name": scrub_sensitive_text(str(exp.get("account_name") or "")) or None,
            }

        events_hist: list[dict[str, Any]] = []
        if table_exists(conn, "live_events"):
            for er in conn.execute("SELECT * FROM live_events WHERE listing_id = ? ORDER BY id DESC LIMIT 10", (lid,)).fetchall():
                exp = parse_json_obj(er["explanation_json"], {}) or {}
                comps = exp.get("comparable_ids") or []
                events_hist.append({
                    "id": int(er["id"]), "received_at": er["received_at"], "search_id": er["search_id"],
                    "tier": int(er["tier"]), "alert_dispatched": bool(er["alert_dispatched"]),
                    "listed_exalt": er["listed_exalt"], "pareto_floor_exalt": er["pareto_floor_exalt"],
                    "model_floor_exalt": er["model_floor_exalt"], "model_median_exalt": exp.get("model_median_exalt"),
                    "effective_floor_exalt": er["effective_floor_exalt"], "discount_pct": er["discount_pct"],
                    "roll_top_pct": er["roll_top_pct"], "deal_score": exp.get("deal_score"),
                    "snr_sigma": exp.get("snr_sigma"), "bucket_sigma": exp.get("bucket_sigma"),
                    "mode": exp.get("mode"), "bucket_key": exp.get("bucket_key"),
                    "pareto_soft": bool(exp.get("pareto_soft")), "comp_count": len(comps) if isinstance(comps, list) else 0,
                    "comparable_ids": list(comps) if isinstance(comps, list) else [],
                })

        mod_audit = _compare_mods(stored_feats, reparsed, stat_lookup) if source_tbl == "listings" else []
        if args.rescore and source_tbl == "listings" and wl_row is not None:
            candidate = reparsed
            if candidate is None and stored_feats:
                try:
                    candidate = ExtractedItem.model_validate(stored_feats)
                except Exception:
                    candidate = None
            if candidate is not None:
                cfg = load_watchlist_config(wl_row)
                mkey, _ = resolve_model_artifact(conn, wl_row, ctx.models_dir)
                pool = load_active_pool_rows(conn, wl_row)
                amt, cur = primary["price_amount"], primary["price_currency"]
                lraw = f"{amt:g} {cur}" if amt is not None and cur else "unpriced"
                hit = FloorScorer(models_dir=ctx.models_dir).score(
                    search_id=sid, extracted=candidate,
                    listed_exalt=float(primary["price_exalt"]) if primary["price_exalt"] is not None else None,
                    listed_raw=lraw, fx_status=str(primary["fx_status"]), config=cfg,
                    active_listings=pool, instant_buyout_only=bool(wl_row["instant_buyout_only"]),
                    model_key=mkey, league=str(wl_row["league"]),
                )
                rescore_data = {
                    "model_key": mkey, "pool_size": len(pool), "mode": hit.mode, "bucket_key": hit.bucket_key,
                    "tier": hit.tier, "deal_score": hit.deal_score, "listed_exalt": hit.listed_exalt,
                    "pareto_floor_exalt": hit.pareto_floor_exalt, "model_floor_exalt": hit.model_floor_exalt,
                    "model_median_exalt": hit.model_median_exalt, "effective_floor_exalt": hit.effective_floor_exalt,
                    "discount_pct": hit.discount_pct, "abs_savings_exalt": hit.abs_savings_exalt,
                    "roll_top_pct": hit.roll_top_pct, "snr_sigma": hit.snr_sigma, "bucket_sigma": hit.bucket_sigma,
                    "pareto_soft": hit.pareto_soft, "pareto_outlier_trimmed": hit.pareto_outlier_trimmed,
                    "new_market_high_roll": hit.new_market_high_roll, "comp_count": len(hit.comparable_ids),
                    "comparable_ids": list(hit.comparable_ids[:15]),
                }
                pool_by_id = {str(r["listing_id"]): r for r in pool}
                for cid in hit.comparable_ids[:8]:
                    cr = pool_by_id.get(cid)
                    if cr:
                        cf = cr.get("features") or {}
                        comparable_rows.append({
                            "listing_id": cid, "price_exalt": cr.get("price_exalt"),
                            "age": fmt_age(cr.get("indexed_at")), "corrupted": bool(cf.get("corrupted")),
                            "socket_count": int(cf.get("socket_count") or 0),
                            "mods": {h: (cf.get("mod_values") or {}).get(h) for h in list((cf.get("mod_values") or {}).keys())[:4]},
                        })
    finally:
        conn.close()

    payload: dict[str, Any] = {
        "meta": meta, "mod_audit": mod_audit,
        "mod_mismatches": sum(1 for m in mod_audit if m["mismatch"]),
        "events_history": events_hist,
    }
    if rescore_data is not None:
        payload["rescore"], payload["comparables"] = rescore_data, comparable_rows
    if args.raw and raw_obj is not None:
        payload["raw_scrubbed"] = scrub_trade_payload(raw_obj)

    def _render(d: dict[str, Any]) -> str:
        m = d["meta"]
        lines = [
            f"Listing {m['listing_id']} ({m['source_table']}) — {m['item_name'] or '-'} [{m.get('league') or '-'}]",
            f"  search_id={m['search_id']} price={m.get('price_amount')} {m.get('price_currency')} ({fmt_ex(m.get('price_exalt'))}, net={fmt_ex(m.get('net_price_exalt'))}) fx={m.get('fx_status')} age={m.get('age')} life={m.get('lifecycle_status', '-')}",
            f"  corr={m.get('corrupted')} sock={m.get('socket_count')} ({m.get('empty_socket_count', 0)}e/{m.get('filled_socket_count', 0)}f) ilvl={m.get('ilvl', '-')} q={m.get('quality', '-')} skill={m.get('granted_skill_level', '-')} acct={m.get('account_name') or '-'}",
        ]
        if d["mod_audit"]:
            lines.extend(["", f"Mod Audit (mismatches={d['mod_mismatches']}):", render_table(["hash", "label", "stored", "reparsed", "bounds", "ok"], [[ma["stat_hash"], ma["label"], fmt_num(ma["stored_val"], 2), fmt_num(ma["reparsed_val"], 2), str(ma["bounds"] or "-"), "DIFF" if ma["mismatch"] else "ok"] for ma in d["mod_audit"]], max_width=36)])
        if d["events_history"]:
            lines.extend(["", "Stored Live Events:", render_table(["age", "T", "mode", "pareto", "model", "eff", "disc", "score", "snr", "c", "soft"], [[fmt_age(e["received_at"]), f"T{e['tier']}", e["mode"] or "-", fmt_ex(e["pareto_floor_exalt"]), fmt_ex(e["model_floor_exalt"]), fmt_ex(e["effective_floor_exalt"]), fmt_pct(e["discount_pct"]), fmt_num(e["deal_score"], 0), fmt_num(e["snr_sigma"], 2), e["comp_count"], "yes" if e["pareto_soft"] else "no"] for e in d["events_history"]], max_width=24)])
        if "rescore" in d:
            rs, prev = d["rescore"], (d["events_history"][0] if d["events_history"] else {})
            lines.extend(["", f"Dry-Run Rescore (pool={rs['pool_size']}, key={short_id(rs['model_key'], 24)}):", render_table(["metric", "stored_latest", "current_rescore"], [["tier", f"T{prev['tier']}" if prev else "-", f"T{rs['tier']}"], ["mode", prev.get("mode") or "-", rs["mode"]], ["bucket", prev.get("bucket_key") or "-", rs["bucket_key"]], ["pareto_floor", fmt_ex(prev.get("pareto_floor_exalt")), fmt_ex(rs["pareto_floor_exalt"])], ["model_p20", fmt_ex(prev.get("model_floor_exalt")), fmt_ex(rs["model_floor_exalt"])], ["model_p50", fmt_ex(prev.get("model_median_exalt")), fmt_ex(rs["model_median_exalt"])], ["effective_floor", fmt_ex(prev.get("effective_floor_exalt")), fmt_ex(rs["effective_floor_exalt"])], ["discount", fmt_pct(prev.get("discount_pct")), fmt_pct(rs["discount_pct"])], ["deal_score", fmt_num(prev.get("deal_score"), 1), fmt_num(rs["deal_score"], 1)], ["snr / bkt_sig", f"{fmt_num(prev.get('snr_sigma'), 2)} / {fmt_num(prev.get('bucket_sigma'), 2)}", f"{fmt_num(rs['snr_sigma'], 2)} / {fmt_num(rs['bucket_sigma'], 2)}"], ["comps / soft", f"{prev.get('comp_count', '-')} / {prev.get('pareto_soft', '-')}", f"{rs['comp_count']} / {rs['pareto_soft']}"]], max_width=40)])
            if d.get("comparables"):
                lines.extend(["", "Top Comparables:", render_table(["id", "price", "age", "corr", "sock", "mods"], [[short_id(c["listing_id"], 12), fmt_ex(c["price_exalt"]), c["age"], "yes" if c["corrupted"] else "no", c["socket_count"], str(c["mods"])] for c in d["comparables"]], max_width=46)])
        return "\n".join(lines)

    emit(payload, _render, ctx.json_mode, compact=ctx.compact)
    return 0
