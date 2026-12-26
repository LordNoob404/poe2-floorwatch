"""Read-only CLI command: diff (bulk dry-run rescore comparator for a watchlist)."""

from __future__ import annotations

import argparse
from typing import Any

from app.cli.formatters import emit, fmt_ex, fmt_num, render_table, short_id
from app.cli.store import (
    CliContext,
    load_active_pool_rows,
    load_stat_labels_ro,
    load_watchlist_config,
    make_stat_lookup,
    open_ro_conn,
    parse_json_obj,
    resolve_model_artifact,
    resolve_watchlist,
    table_exists,
)
from app.features.corruption import is_shared_item_group
from app.features.extractor import PoE2FeatureExtractor
from app.ml.scorer import FloorScorer
from app.schemas import ExtractedItem


def _float_differs(old_val: Any, new_val: Any, rel_tol: float = 0.02, abs_tol: float = 0.5) -> bool:
    if old_val is None and new_val is None:
        return False
    if old_val is None or new_val is None:
        return True
    try:
        ov, nv = float(old_val), float(new_val)
    except (TypeError, ValueError):
        return True
    return abs(ov - nv) > max(abs_tol, rel_tol * max(abs(ov), abs(nv)))


def cmd_diff(ctx: CliContext, args: argparse.Namespace) -> int:
    conn = open_ro_conn(ctx.db_path)
    try:
        wl_row = resolve_watchlist(conn, args.selector)
        if wl_row is None:
            raise ValueError(f"No watchlist found matching '{args.selector}'.")
        sid = str(wl_row["search_id"])
        league = str(wl_row["league"])
        ig = wl_row["item_group"]
        cfg = load_watchlist_config(wl_row)
        mkey, pkl_path = resolve_model_artifact(conn, wl_row, ctx.models_dir)
        pool = load_active_pool_rows(conn, wl_row)
        stat_lookup = make_stat_lookup(load_stat_labels_ro(conn))
        extractor = PoE2FeatureExtractor(stat_label_lookup=stat_lookup)
        scorer = FloorScorer(models_dir=ctx.models_dir)

        events: list[Any] = []
        if table_exists(conn, "live_events"):
            if is_shared_item_group(ig):
                events = conn.execute(
                    """
                    SELECT le.* FROM live_events le
                    INNER JOIN watchlists w ON w.search_id = le.search_id
                    WHERE LOWER(w.league) = LOWER(?) AND w.item_group = ? AND le.tier >= ?
                    ORDER BY le.id DESC LIMIT ?
                    """,
                    (league, ig, int(args.min_tier), int(args.limit)),
                ).fetchall()
            else:
                events = conn.execute(
                    "SELECT * FROM live_events WHERE search_id = ? AND tier >= ? ORDER BY id DESC LIMIT ?",
                    (sid, int(args.min_tier), int(args.limit)),
                ).fetchall()

        results: list[dict[str, Any]] = []
        tier_up = tier_down = mode_fixed = changed_cnt = skipped = 0
        for ev in events:
            lid = str(ev["listing_id"])
            ev_sid = str(ev["search_id"])
            lr = None
            if table_exists(conn, "listings"):
                lr = conn.execute(
                    "SELECT * FROM listings WHERE search_id = ? AND listing_id = ? LIMIT 1",
                    (ev_sid, lid),
                ).fetchone()
                if lr is None:
                    lr = conn.execute(
                        "SELECT * FROM listings WHERE listing_id = ? ORDER BY last_seen_at DESC LIMIT 1",
                        (lid,),
                    ).fetchone()
            if lr is None:
                skipped += 1
                continue

            raw = parse_json_obj(lr["raw_json"], None)
            stored_feats = parse_json_obj(lr["features_json"], {}) or {}
            candidate: ExtractedItem | None = None
            if isinstance(raw, dict) and isinstance(raw.get("item"), dict):
                candidate = extractor.extract(raw)
            elif stored_feats:
                try:
                    candidate = ExtractedItem.model_validate(stored_feats)
                except Exception:
                    candidate = None
            if candidate is None:
                skipped += 1
                continue

            amt, cur = lr["price_amount"], lr["price_currency"]
            lraw = f"{amt:g} {cur}" if amt is not None and cur else "unpriced"
            px = float(lr["price_exalt"]) if lr["price_exalt"] is not None else None
            hit = scorer.score(
                search_id=ev_sid,
                extracted=candidate,
                listed_exalt=px,
                listed_raw=lraw,
                fx_status=str(lr["fx_status"]),
                config=cfg,
                active_listings=pool,
                instant_buyout_only=bool(wl_row["instant_buyout_only"]),
                model_key=mkey,
                league=league,
            )

            exp = parse_json_obj(ev["explanation_json"], {}) or {}
            old_tier = int(ev["tier"] or 0)
            old_mode = str(exp.get("mode") or "")
            old_eff = ev["effective_floor_exalt"]
            old_pareto = ev["pareto_floor_exalt"]
            old_model = ev["model_floor_exalt"]
            changed = (
                old_tier != hit.tier
                or old_mode != hit.mode
                or _float_differs(old_eff, hit.effective_floor_exalt)
                or _float_differs(old_pareto, hit.pareto_floor_exalt)
                or _float_differs(old_model, hit.model_floor_exalt)
            )
            if changed:
                changed_cnt += 1
            if hit.tier > old_tier:
                tier_up += 1
            elif hit.tier < old_tier:
                tier_down += 1
            if old_mode == "pareto_only" and hit.mode == "dual":
                mode_fixed += 1

            if args.only_changed and not changed:
                continue
            results.append({
                "listing_id": lid,
                "item_name": ev["item_name"],
                "listed_exalt": hit.listed_exalt,
                "old_tier": old_tier,
                "new_tier": hit.tier,
                "old_mode": old_mode,
                "new_mode": hit.mode,
                "old_pareto": old_pareto,
                "new_pareto": hit.pareto_floor_exalt,
                "old_model": old_model,
                "new_model": hit.model_floor_exalt,
                "old_eff": old_eff,
                "new_eff": hit.effective_floor_exalt,
                "new_score": hit.deal_score,
                "changed": changed,
            })
    finally:
        conn.close()

    payload = {
        "watchlist": {"search_id": sid, "item_name": wl_row["item_name"] or wl_row["label"], "league": league, "pool_size": len(pool), "model_key": mkey, "pkl_exists": pkl_path is not None},
        "summary": {
            "total_events": len(events),
            "compared": len(events) - skipped,
            "skipped": skipped,
            "changed": changed_cnt,
            "tier_upgraded": tier_up,
            "tier_downgraded": tier_down,
            "mode_fixed": mode_fixed,
        },
        "rows": results,
    }

    def _render(d: dict[str, Any]) -> str:
        w, s = d["watchlist"], d["summary"]
        head = (
            f"Diff: {w['item_name']} [{w['league']}] (pool={w['pool_size']}, pkl={'ok' if w['pkl_exists'] else 'MISS'})\n"
            f"Summary: compared={s['compared']}/{s['total_events']} skipped={s['skipped']} "
            f"changed={s['changed']} tier_up={s['tier_upgraded']} tier_down={s['tier_downgraded']} mode_fixed={s['mode_fixed']}"
        )
        if not d["rows"]:
            return head + "\nNo matching rows."
        tbl = render_table(
            ["id", "price", "tier", "mode", "pareto", "model", "eff", "score", "chg"],
            [
                [
                    short_id(r["listing_id"], 10),
                    fmt_ex(r["listed_exalt"]),
                    f"T{r['old_tier']}->T{r['new_tier']}",
                    f"{r['old_mode'] or '-'}->{r['new_mode']}",
                    f"{fmt_ex(r['old_pareto'])}->{fmt_ex(r['new_pareto'])}",
                    f"{fmt_ex(r['old_model'])}->{fmt_ex(r['new_model'])}",
                    f"{fmt_ex(r['old_eff'])}->{fmt_ex(r['new_eff'])}",
                    fmt_num(r["new_score"], 0),
                    "YES" if r["changed"] else "-",
                ]
                for r in d["rows"]
            ],
            max_width=32,
        )
        return head + "\n\n" + tbl

    emit(payload, _render, ctx.json_mode, compact=ctx.compact)
    return 0
