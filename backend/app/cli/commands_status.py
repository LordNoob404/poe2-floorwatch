"""Read-only CLI commands: status and feed."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from typing import Any

from app.cli.formatters import emit, fmt_age, fmt_bytes, fmt_ex, fmt_num, fmt_pct, render_table, short_id
from app.cli.store import (
    CliContext,
    fetch_live_api,
    latest_snapshot,
    open_ro_conn,
    parse_json_obj,
    resolve_model_artifact,
    table_exists,
)
from app.features.corruption import is_shared_item_group
from app.logging_bus import scrub_sensitive_text


def _cutoff_iso(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


def _format_raw_price(amount: Any, currency: Any) -> str:
    if amount is None or not currency:
        return "-"
    try:
        f = float(amount)
    except (TypeError, ValueError):
        return f"{amount} {currency}"
    return f"{int(f)} {currency}" if f.is_integer() else f"{f:g} {currency}"


def _collect_counts(conn: Any) -> dict[str, Any]:
    counts: dict[str, Any] = {}
    for tbl in (
        "watchlists", "listings", "live_events", "model_snapshots",
        "app_logs", "market_priors", "watchlist_suggestions", "static_trade_cache",
    ):
        counts[tbl] = int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]) if table_exists(conn, tbl) else 0
    if table_exists(conn, "listings"):
        lr = conn.execute(
            "SELECT SUM(CASE WHEN gone_at IS NULL THEN 1 ELSE 0 END) AS active, "
            "SUM(CASE WHEN gone_at IS NOT NULL THEN 1 ELSE 0 END) AS gone, "
            "SUM(CASE WHEN estimated_sold = 1 THEN 1 ELSE 0 END) AS sold, "
            "SUM(CASE WHEN fx_status != 'ok' THEN 1 ELSE 0 END) AS non_ok FROM listings"
        ).fetchone()
        counts.update({
            "listings_active": int(lr["active"] or 0),
            "listings_gone": int(lr["gone"] or 0),
            "listings_sold": int(lr["sold"] or 0),
            "listings_non_ok": int(lr["non_ok"] or 0),
        })
    cut24 = _cutoff_iso(24.0)
    if table_exists(conn, "live_events"):
        er = conn.execute(
            "SELECT SUM(CASE WHEN received_at >= ? THEN 1 ELSE 0 END) AS h24, "
            "SUM(CASE WHEN tier = 1 THEN 1 ELSE 0 END) AS t1, "
            "SUM(CASE WHEN tier = 2 THEN 1 ELSE 0 END) AS t2, "
            "SUM(CASE WHEN tier = 3 THEN 1 ELSE 0 END) AS t3 FROM live_events",
            (cut24,),
        ).fetchone()
        counts["events_24h"] = int(er["h24"] or 0)
        counts["events_by_tier"] = {"t1": int(er["t1"] or 0), "t2": int(er["t2"] or 0), "t3": int(er["t3"] or 0)}
    if table_exists(conn, "app_logs"):
        alr = conn.execute(
            "SELECT SUM(CASE WHEN level = 'error' AND ts >= ? THEN 1 ELSE 0 END) AS errs, "
            "SUM(CASE WHEN level = 'warn' AND ts >= ? THEN 1 ELSE 0 END) AS warns FROM app_logs",
            (cut24, cut24),
        ).fetchone()
        counts["errors_24h"] = int(alr["errs"] or 0)
        counts["warns_24h"] = int(alr["warns"] or 0)
    return counts


def _collect_fx(conn: Any) -> dict[str, Any]:
    if not table_exists(conn, "fx_rates"):
        return {"league": None, "fetched_at": None, "stale": True, "core_rates": {}, "currency_count": 0}
    lg_row = conn.execute("SELECT league, MAX(fetched_at) AS ts FROM fx_rates GROUP BY league ORDER BY ts DESC LIMIT 1").fetchone()
    if not lg_row:
        return {"league": None, "fetched_at": None, "stale": True, "core_rates": {}, "currency_count": 0}
    lg, ts = str(lg_row["league"]), str(lg_row["ts"])
    rates = {str(r["currency_slug"]): float(r["exalt_value"]) for r in conn.execute("SELECT currency_slug, exalt_value FROM fx_rates WHERE league = ?", (lg,)).fetchall()}
    age_h: float | None = None
    try:
        age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(ts.replace("Z", "+00:00"))).total_seconds() / 3600.0
    except ValueError:
        pass
    return {
        "league": lg, "fetched_at": ts,
        "age_hours": round(age_h, 2) if age_h is not None else None,
        "stale": bool(age_h is None or age_h > 4.0),
        "core_rates": {k: rates.get(k) for k in ("divine", "chaos", "regal", "alch", "exalted")},
        "currency_count": len(rates),
    }


def _collect_watchlists(conn: Any, ctx: CliContext) -> list[dict[str, Any]]:
    if not table_exists(conn, "watchlists"):
        return []
    out: list[dict[str, Any]] = []
    for wr in conn.execute("SELECT * FROM watchlists ORDER BY listing_count DESC, created_at DESC").fetchall():
        sid, ig, lg = str(wr["search_id"]), wr["item_group"], str(wr["league"])
        if is_shared_item_group(ig):
            pool_active = int(conn.execute("SELECT COUNT(DISTINCT listing_id) FROM listings WHERE LOWER(league)=LOWER(?) AND item_group=? AND gone_at IS NULL", (lg, ig)).fetchone()[0])
        else:
            pool_active = int(conn.execute("SELECT COUNT(*) FROM listings WHERE search_id=? AND gone_at IS NULL", (sid,)).fetchone()[0])
        snap = latest_snapshot(conn, sid)
        schema = parse_json_obj(snap["feature_schema_json"], {}) if snap else {}
        extra = schema.get("diagnostics_extra", {}) if isinstance(schema, dict) else {}
        mkey, pkl_path = resolve_model_artifact(conn, wr, ctx.models_dir)
        out.append({
            "search_id": sid, "label": wr["label"], "item_name": wr["item_name"] or wr["label"],
            "item_group": ig, "league": lg, "listing_count": int(wr["listing_count"] or 0),
            "pool_active": pool_active, "model_key": mkey,
            "snap_mode": snap["mode"] if snap else None,
            "snap_samples": int(snap["sample_count"]) if snap else None,
            "trained_at": snap["trained_at"] if snap else None,
            "cv_skill_score": extra.get("cv_skill_score"),
            "cv_mdape": snap["cv_mdape"] if snap else None,
            "oof_sigma": extra.get("oof_sigma"), "use_gbdt": extra.get("use_gbdt"),
            "pkl_ok": pkl_path is not None, "pkl_name": pkl_path.name if pkl_path else None,
        })
    return out


def cmd_status(ctx: CliContext, _args: argparse.Namespace) -> int:
    health = fetch_live_api(ctx.api_url, "/api/health", timeout=2.0)
    db_size = ctx.db_path.stat().st_size if ctx.db_path.is_file() else None
    backups_dir = ctx.db_path.parent / "backups"
    backup_files = sorted(backups_dir.glob("*.db"), key=lambda p: p.stat().st_mtime, reverse=True) if backups_dir.is_dir() else []
    pkl_files = sorted(ctx.models_dir.glob("*.pkl")) if ctx.models_dir.is_dir() else []
    conn = open_ro_conn(ctx.db_path)
    try:
        payload = {
            "api": {"reachable": health["reachable"], "status_code": health["status_code"], "health": health["data"], "error": health["error"]},
            "db": {"path": str(ctx.db_path), "size_bytes": db_size, "counts": _collect_counts(conn)},
            "models_dir": {"path": str(ctx.models_dir), "pkl_count": len(pkl_files), "files": [p.name for p in pkl_files]},
            "backups": {"count": len(backup_files), "latest": backup_files[0].name if backup_files else None},
            "fx": _collect_fx(conn),
            "watchlists": _collect_watchlists(conn, ctx),
        }
    finally:
        conn.close()

    def _render(d: dict[str, Any]) -> str:
        api = d["api"]
        api_line = (
            f"API: UP ({api['status_code']}) {api['health']}"
            if api["reachable"] and api["status_code"] == 200
            else f"API: DOWN ({api['error'] or api['status_code']})"
        )
        c, fx = d["db"]["counts"], d["fx"]
        cr = fx.get("core_rates") or {}
        et = c.get("events_by_tier") or {}
        lines = [
            api_line,
            f"DB: {d['db']['path']} ({fmt_bytes(d['db']['size_bytes'])}) | backups={d['backups']['count']} (latest={d['backups']['latest'] or '-'}) | models={d['models_dir']['pkl_count']} .pkl",
            (
                f"Rows: watchlists={c['watchlists']} listings={c['listings']} "
                f"(active={c.get('listings_active', 0)} gone={c.get('listings_gone', 0)} sold={c.get('listings_sold', 0)}) "
                f"events={c['live_events']} (24h={c.get('events_24h', 0)}, T1/T2/T3={et.get('t1', 0)}/{et.get('t2', 0)}/{et.get('t3', 0)}) "
                f"logs_24h=err:{c.get('errors_24h', 0)}/warn:{c.get('warns_24h', 0)}"
            ),
            (
                f"FX [{fx['league']}] age={fmt_age(fx['fetched_at'])} stale={fx['stale']} | "
                f"div={fmt_num(cr.get('divine'), 1)} chaos={fmt_num(cr.get('chaos'), 2)} "
                f"regal={fmt_num(cr.get('regal'), 2)} alch={fmt_num(cr.get('alch'), 2)}"
            ),
            "", "Watchlists:",
            render_table(
                ["search_id", "item", "league", "pool", "mode", "gbdt", "skill", "mdape", "sigma", "pkl"],
                [
                    [
                        short_id(w["search_id"], 14), w["item_name"], w["league"], w["pool_active"],
                        w["snap_mode"] or "-", "yes" if w["use_gbdt"] else ("no" if w["use_gbdt"] is False else "-"),
                        fmt_num(w["cv_skill_score"], 3), fmt_pct(w["cv_mdape"]),
                        fmt_num(w["oof_sigma"], 2), "ok" if w["pkl_ok"] else "MISS",
                    ]
                    for w in d["watchlists"]
                ],
                max_width=28,
            ),
        ]
        return "\n".join(lines)

    emit(payload, _render, ctx.json_mode, compact=ctx.compact)
    return 0


def cmd_feed(ctx: CliContext, args: argparse.Namespace) -> int:
    if args.live_api:
        params = f"?min_tier={args.min_tier}&limit={args.limit}" + (f"&search_id={args.search_id}" if args.search_id else "")
        res = fetch_live_api(ctx.api_url, f"/api/events{params}", timeout=4.0)
        if not res["reachable"] or res["status_code"] != 200:
            raise ValueError(f"Live API unreachable or failed: {res['error'] or res['status_code']}")
        events: list[dict[str, Any]] = []
        for ev in (res["data"] if isinstance(res["data"], list) else []):
            if not isinstance(ev, dict):
                continue
            if args.item and args.item.lower() not in str(ev.get("item_name") or "").lower():
                continue
            if args.mode and ev.get("mode") != args.mode:
                continue
            comps = ev.get("comparable_ids") or []
            ev_copy = dict(ev)
            ev_copy["comp_count"] = len(comps) if isinstance(comps, list) else 0
            ev_copy["account_name"] = scrub_sensitive_text(str(ev.get("account_name") or "")) or None
            events.append(ev_copy)
    else:
        conn = open_ro_conn(ctx.db_path)
        try:
            events = []
            if table_exists(conn, "live_events"):
                clauses, params_sql = ["tier >= ?"], [int(args.min_tier)]
                if args.search_id:
                    clauses.append("search_id LIKE ?")
                    params_sql.append(f"{args.search_id}%")
                if args.item:
                    clauses.append("LOWER(item_name) LIKE ?")
                    params_sql.append(f"%{args.item.lower()}%")
                if args.hours is not None:
                    clauses.append("received_at >= ?")
                    params_sql.append(_cutoff_iso(float(args.hours)))
                params_sql.append(max(int(args.limit) * 5, int(args.limit)) if args.mode else int(args.limit))
                sql = f"SELECT * FROM live_events WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?"
                for r in conn.execute(sql, params_sql).fetchall():
                    exp = parse_json_obj(r["explanation_json"], {}) or {}
                    mode = exp.get("mode") if isinstance(exp, dict) else None
                    if args.mode and mode != args.mode:
                        continue
                    comps = exp.get("comparable_ids") if isinstance(exp, dict) else []
                    events.append({
                        "id": int(r["id"]), "received_at": r["received_at"], "search_id": r["search_id"],
                        "listing_id": r["listing_id"], "item_name": r["item_name"], "tier": int(r["tier"]),
                        "alert_dispatched": bool(r["alert_dispatched"]),
                        "listed_raw": exp.get("listed_raw") or _format_raw_price(r["price_amount"], r["price_currency"]),
                        "listed_exalt": r["listed_exalt"], "pareto_floor_exalt": r["pareto_floor_exalt"],
                        "model_floor_exalt": r["model_floor_exalt"], "effective_floor_exalt": r["effective_floor_exalt"],
                        "discount_pct": r["discount_pct"], "abs_savings_exalt": r["abs_savings_exalt"],
                        "roll_top_pct": r["roll_top_pct"], "deal_score": exp.get("deal_score"),
                        "mode": mode, "bucket_key": exp.get("bucket_key"),
                        "comp_count": len(comps) if isinstance(comps, list) else 0,
                        "pareto_soft": bool(exp.get("pareto_soft")),
                        "new_market_high_roll": bool(exp.get("new_market_high_roll")),
                        "corrupted": bool(exp.get("corrupted")),
                    })
                    if len(events) >= int(args.limit):
                        break
        finally:
            conn.close()

    def _render(items: list[dict[str, Any]]) -> str:
        rows = [
            [
                fmt_age(e.get("received_at")), short_id(e.get("listing_id"), 10), e.get("item_name"),
                f"T{e.get('tier', 0)}", e.get("listed_raw") or fmt_ex(e.get("listed_exalt")),
                fmt_ex(e.get("pareto_floor_exalt")), fmt_ex(e.get("model_floor_exalt")),
                fmt_ex(e.get("effective_floor_exalt")), fmt_pct(e.get("discount_pct")),
                fmt_num(e.get("deal_score"), 0), fmt_pct(e.get("roll_top_pct"), already_pct=True),
                e.get("mode") or "-", e.get("comp_count", 0),
                ",".join(f for f, on in (("SOFT", e.get("pareto_soft")), ("HI", e.get("new_market_high_roll")), ("CORR", e.get("corrupted")), ("ALERT", e.get("alert_dispatched"))) if on) or "-",
            ]
            for e in items
        ]
        return render_table(["age", "id", "item", "T", "price", "pareto", "model", "eff", "disc", "score", "top%", "mode", "c", "flags"], rows, max_width=24)

    emit(events, _render, ctx.json_mode, compact=ctx.compact)
    return 0
