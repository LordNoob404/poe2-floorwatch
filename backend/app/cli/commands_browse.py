"""Read-only CLI commands: listings and logs."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from typing import Any

from app.cli.formatters import emit, fmt_age, fmt_ex, render_table, short_id
from app.cli.store import CliContext, open_ro_conn, parse_json_obj, scrub_trade_payload, table_columns, table_exists
from app.logging_bus import scrub_meta, scrub_sensitive_text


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


def _compact_mods(feats: dict[str, Any], limit: int = 3) -> str:
    mvals = feats.get("mod_values")
    mlabs = feats.get("mod_labels")
    if not isinstance(mvals, dict) or not mvals:
        return "-"
    parts: list[str] = []
    for h, v in list(mvals.items())[:limit]:
        lab = str(mlabs.get(h) if isinstance(mlabs, dict) else h)
        if len(lab) > 22:
            lab = lab[:21] + "…"
        try:
            fv = float(v)
            vs = str(int(fv)) if fv.is_integer() else f"{fv:g}"
        except (TypeError, ValueError):
            vs = str(v)
        parts.append(f"{vs} {lab}")
    return "; ".join(parts)


def cmd_listings(ctx: CliContext, args: argparse.Namespace) -> int:
    conn = open_ro_conn(ctx.db_path)
    try:
        rows_out: list[dict[str, Any]] = []
        if table_exists(conn, "listings"):
            lcols = table_columns(conn, "listings")
            clauses: list[str] = []
            params_sql: list[Any] = []
            if args.active_only:
                clauses.append("gone_at IS NULL")
            if args.search_id:
                clauses.append("search_id LIKE ?")
                params_sql.append(f"{args.search_id}%")
            if args.item:
                clauses.append("LOWER(item_name) LIKE ?")
                params_sql.append(f"%{args.item.lower()}%")
            if args.status and "lifecycle_status" in lcols:
                clauses.append("lifecycle_status = ?")
                params_sql.append(args.status)
            order_col = {
                "price": "COALESCE(price_exalt, 1e18) ASC",
                "net": "COALESCE(net_price_exalt, price_exalt, 1e18) ASC" if "net_price_exalt" in lcols else "COALESCE(price_exalt, 1e18) ASC",
                "indexed": "COALESCE(indexed_at, '') DESC",
            }[args.sort]
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            params_sql.append(max(int(args.limit) * 4, int(args.limit)))
            for r in conn.execute(f"SELECT * FROM listings {where} ORDER BY {order_col} LIMIT ?", params_sql).fetchall():
                feats = parse_json_obj(r["features_json"], {}) or {}
                corr = bool(feats.get("corrupted", False))
                sock = int(feats.get("socket_count") or 0)
                if args.corrupted == "true" and not corr:
                    continue
                if args.corrupted == "false" and corr:
                    continue
                if args.sockets is not None and sock != int(args.sockets):
                    continue
                rows_out.append({
                    "listing_id": r["listing_id"], "search_id": r["search_id"], "item_name": r["item_name"],
                    "price_raw": _format_raw_price(r["price_amount"], r["price_currency"]),
                    "price_exalt": r["price_exalt"],
                    "net_price_exalt": r["net_price_exalt"] if "net_price_exalt" in lcols else None,
                    "fx_status": r["fx_status"], "socket_count": sock,
                    "empty_socket_count": int(feats.get("empty_socket_count") or 0),
                    "filled_socket_count": int(feats.get("filled_socket_count") or 0),
                    "corrupted": corr, "indexed_at": r["indexed_at"],
                    "lifecycle_status": r["lifecycle_status"] if "lifecycle_status" in lcols else ("gone" if r["gone_at"] else "active"),
                    "mods_preview": _compact_mods(feats),
                })
                if len(rows_out) >= int(args.limit):
                    break
    finally:
        conn.close()

    def _render(items: list[dict[str, Any]]) -> str:
        return render_table(
            ["id", "item", "price", "exalt", "net", "sock", "corr", "age", "life", "fx", "mods"],
            [
                [
                    short_id(r["listing_id"], 12), r["item_name"], r["price_raw"],
                    fmt_ex(r["price_exalt"]), fmt_ex(r["net_price_exalt"]),
                    f"{r['socket_count']}({r['empty_socket_count']}e/{r['filled_socket_count']}f)",
                    "yes" if r["corrupted"] else "no", fmt_age(r["indexed_at"]),
                    r["lifecycle_status"], r["fx_status"], r["mods_preview"],
                ]
                for r in items
            ],
            max_width=40,
        )

    emit(rows_out, _render, ctx.json_mode, compact=ctx.compact)
    return 0


def cmd_logs(ctx: CliContext, args: argparse.Namespace) -> int:
    conn = open_ro_conn(ctx.db_path)
    try:
        entries: list[dict[str, Any]] = []
        if table_exists(conn, "app_logs"):
            clauses: list[str] = []
            params_sql: list[Any] = []
            if args.level:
                clauses.append("LOWER(level) = ?")
                params_sql.append(args.level.lower())
            if args.scope:
                clauses.append("LOWER(scope) = ?")
                params_sql.append(args.scope.lower())
            if args.search_id:
                clauses.append("search_id LIKE ?")
                params_sql.append(f"{args.search_id}%")
            if args.hours is not None:
                clauses.append("ts >= ?")
                params_sql.append(_cutoff_iso(float(args.hours)))
            if args.q:
                clauses.append("(LOWER(message) LIKE ? OR LOWER(COALESCE(meta_json,'')) LIKE ?)")
                like = f"%{args.q.lower()}%"
                params_sql.extend([like, like])
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            params_sql.append(int(args.limit))
            for r in conn.execute(f"SELECT ts, level, scope, search_id, message, meta_json FROM app_logs {where} ORDER BY id DESC LIMIT ?", params_sql).fetchall():
                entries.append({
                    "ts": r["ts"], "level": r["level"],
                    "scope": scrub_sensitive_text(str(r["scope"] or "")),
                    "search_id": scrub_sensitive_text(str(r["search_id"])) if r["search_id"] else None,
                    "message": scrub_sensitive_text(str(r["message"] or "")),
                    "meta": scrub_meta(scrub_trade_payload(parse_json_obj(r["meta_json"], {}))),
                })
    finally:
        conn.close()

    def _render(items: list[dict[str, Any]]) -> str:
        return render_table(
            ["age", "level", "scope", "search_id", "message"],
            [[fmt_age(e["ts"]), e["level"], e["scope"], short_id(e["search_id"], 10) or "-", e["message"]] for e in items],
            max_width=72,
        )

    emit(entries, _render, ctx.json_mode, compact=ctx.compact)
    return 0
