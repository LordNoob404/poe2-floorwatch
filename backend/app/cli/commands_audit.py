"""Read-only anomaly hunter CLI command scanning models, feeds, parsers, outliers, and FX/logs."""

from __future__ import annotations

import argparse
import pickle
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

from app.cli.formatters import age_hours_since, emit, fmt_num, render_table, short_id
from app.cli.store import (
    CliContext,
    fetch_live_api,
    latest_snapshot,
    load_active_pool_rows,
    load_stat_labels_ro,
    make_stat_lookup,
    open_ro_conn,
    parse_json_obj,
    resolve_model_artifact,
    table_exists,
)
from app.features.corruption import is_shared_item_group
from app.features.extractor import PoE2FeatureExtractor
from app.logging_bus import scrub_sensitive_text

_CORE_FX = ("divine", "chaos", "exalted", "regal", "alch")


def _add(
    findings: list[dict[str, Any]],
    severity: str,
    category: str,
    summary: str,
    *,
    search_id: str | None = None,
    listing_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    findings.append({
        "severity": severity,
        "category": category,
        "summary": scrub_sensitive_text(summary),
        "search_id": search_id,
        "listing_id": listing_id,
        "details": details or {},
    })


def _check_models(conn: Any, ctx: CliContext, item_filter: str | None, findings: list[dict[str, Any]]) -> dict[str, str]:
    snap_modes: dict[str, str] = {}
    if not table_exists(conn, "watchlists"):
        return snap_modes
    for wr in conn.execute("SELECT * FROM watchlists ORDER BY listing_count DESC").fetchall():
        sid = str(wr["search_id"])
        name = str(wr["item_name"] or wr["label"] or sid)
        if item_filter and item_filter.lower() not in name.lower():
            continue
        snap = latest_snapshot(conn, sid)
        if snap is None:
            continue
        mode = str(snap["mode"] or "")
        snap_modes[sid] = mode
        schema = parse_json_obj(snap["feature_schema_json"], {}) or {}
        extra = schema.get("diagnostics_extra", {}) if isinstance(schema, dict) else {}
        _, pkl_path = resolve_model_artifact(conn, wr, ctx.models_dir)
        if mode == "dual":
            if pkl_path is None:
                _add(findings, "high", "model_artifact", f"{name}: snapshot is 'dual' but .pkl artifact is missing", search_id=sid)
            else:
                try:
                    with pkl_path.open("rb") as fh:
                        bundle = pickle.load(fh)
                    if not isinstance(bundle, dict):
                        _add(findings, "high", "model_artifact", f"{name}: .pkl artifact is not a valid dict bundle", search_id=sid)
                except Exception as exc:
                    _add(findings, "high", "model_artifact", f"{name}: failed to load .pkl ({type(exc).__name__})", search_id=sid, details={"error": str(exc)})
        if extra.get("use_gbdt") is False:
            _add(findings, "medium", "model_quality", f"{name}: GBDT disabled (cv_skill={fmt_num(extra.get('cv_skill_score'), 3)})", search_id=sid, details={"cv_skill_score": extra.get("cv_skill_score")})
        oof_sig = extra.get("oof_sigma")
        if isinstance(oof_sig, (int, float)) and float(oof_sig) > 1.2:
            _add(findings, "medium", "model_quality", f"{name}: high OOF sigma ({float(oof_sig):.2f})", search_id=sid, details={"oof_sigma": float(oof_sig)})
        ig = wr["item_group"]
        if is_shared_item_group(ig):
            pool_cnt = int(conn.execute("SELECT COUNT(DISTINCT listing_id) FROM listings WHERE LOWER(league)=LOWER(?) AND item_group=? AND gone_at IS NULL", (wr["league"], ig)).fetchone()[0])
        else:
            pool_cnt = int(conn.execute("SELECT COUNT(*) FROM listings WHERE search_id=? AND gone_at IS NULL", (sid,)).fetchone()[0])
        scnt = int(snap["sample_count"] or 0)
        if scnt > 0 and pool_cnt > scnt * 1.3 and (pool_cnt - scnt) >= 10:
            _add(findings, "low", "model_stale", f"{name}: active pool grew from {scnt} to {pool_cnt} (+{int((pool_cnt / scnt - 1) * 100)}%)", search_id=sid)
    return snap_modes


def _check_feed(conn: Any, hours: float, item_filter: str | None, snap_modes: dict[str, str], findings: list[dict[str, Any]]) -> None:
    if not table_exists(conn, "live_events"):
        return
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    for r in conn.execute("SELECT * FROM live_events WHERE received_at >= ? ORDER BY id DESC", (cutoff,)).fetchall():
        sid = str(r["search_id"])
        name = str(r["item_name"] or "")
        lid = str(r["listing_id"])
        if item_filter and item_filter.lower() not in name.lower():
            continue
        exp = parse_json_obj(r["explanation_json"], {}) or {}
        mode = str(exp.get("mode") or "")
        pf = r["pareto_floor_exalt"]
        mf = r["model_floor_exalt"]
        mp50 = exp.get("model_median_exalt")
        eff = r["effective_floor_exalt"]
        disc = r["discount_pct"]
        tier = int(r["tier"] or 0)
        comps = exp.get("comparable_ids") or []
        comp_cnt = len(comps) if isinstance(comps, list) else 0
        soft = bool(exp.get("pareto_soft"))

        if mode == "pareto_only" and snap_modes.get(sid) == "dual" and exp.get("identified", True) is not False:
            _add(findings, "high", "feed_mode_mismatch", f"{name}: event scored pareto_only despite dual model snapshot", search_id=sid, listing_id=lid)
        if isinstance(pf, (int, float)) and isinstance(mf, (int, float)) and pf > 0 and mf > 0:
            ratio = float(pf) / float(mf)
            if ratio >= 5.0 or ratio <= 0.2:
                _add(findings, "high", "floor_divergence", f"{name}: pareto ({pf:.1f}) vs model ({mf:.1f}) diverge {ratio:.2f}x", search_id=sid, listing_id=lid, details={"ratio": round(ratio, 3), "pareto": pf, "model": mf})
        if (tier >= 2 and soft and comp_cnt <= 2) or (isinstance(disc, (int, float)) and disc >= 0.85 and comp_cnt <= 2):
            _add(findings, "high", "weak_high_tier", f"{name}: T{tier} ({fmt_num((disc or 0) * 100, 1)}% disc) with {comp_cnt} comps (soft={soft})", search_id=sid, listing_id=lid)
        if (isinstance(mp50, (int, float)) and isinstance(mf, (int, float)) and mp50 < mf - 1e-6) or (eff is not None and float(eff) <= 0.0):
            _add(findings, "high", "floor_inversion", f"{name}: inverted/non-positive floor (p20={mf}, p50={mp50}, eff={eff})", search_id=sid, listing_id=lid)


def _check_parser_drift(conn: Any, sample_limit: int, scan_all: bool, item_filter: str | None, findings: list[dict[str, Any]]) -> int:
    if not table_exists(conn, "listings"):
        return 0
    lookup = make_stat_lookup(load_stat_labels_ro(conn))
    extractor = PoE2FeatureExtractor(stat_label_lookup=lookup)
    clauses = ["gone_at IS NULL", "raw_json IS NOT NULL"]
    params: list[Any] = []
    if item_filter:
        clauses.append("LOWER(item_name) LIKE ?")
        params.append(f"%{item_filter.lower()}%")
    sql = f"SELECT search_id, listing_id, item_name, features_json, raw_json FROM listings WHERE {' AND '.join(clauses)} ORDER BY last_seen_at DESC"
    if not scan_all:
        sql += " LIMIT ?"
        params.append(max(1, int(sample_limit)))
    rows = conn.execute(sql, params).fetchall()
    mismatches: list[dict[str, Any]] = []
    for r in rows:
        raw = parse_json_obj(r["raw_json"])
        if not isinstance(raw, dict) or not isinstance(raw.get("item"), dict):
            continue
        stored = parse_json_obj(r["features_json"], {}) or {}
        sv = stored.get("mod_values") if isinstance(stored.get("mod_values"), dict) else {}
        ext = extractor.extract(raw)
        rv = ext.mod_values or {}
        diffs = [
            h for h in set(sv.keys()) | set(rv.keys())
            if (h not in sv) or (h not in rv) or abs(float(sv[h]) - float(rv[h])) > 1e-6
        ]
        if diffs:
            mismatches.append({"search_id": str(r["search_id"]), "listing_id": str(r["listing_id"]), "item_name": r["item_name"], "hashes": diffs[:4]})
    if mismatches:
        sev = "high" if len(mismatches) >= 5 else "medium"
        sample = mismatches[0]
        _add(
            findings, sev, "parser_drift",
            f"{len(mismatches)}/{len(rows)} active listings differ between stored and reparsed mods (e.g. {sample['item_name']} {short_id(sample['listing_id'])})",
            search_id=sample["search_id"], listing_id=sample["listing_id"],
            details={"mismatch_count": len(mismatches), "scanned": len(rows), "samples": mismatches[:5]},
        )
    return len(rows)


def _check_outliers(conn: Any, ctx: CliContext, item_filter: str | None, findings: list[dict[str, Any]]) -> None:
    if not table_exists(conn, "watchlists") or not table_exists(conn, "listings"):
        return
    seen_pools: set[tuple[str, str]] = set()
    for wr in conn.execute("SELECT * FROM watchlists ORDER BY listing_count DESC").fetchall():
        sid = str(wr["search_id"])
        name = str(wr["item_name"] or wr["label"] or sid)
        if item_filter and item_filter.lower() not in name.lower():
            continue
        tot_r = conn.execute(
            "SELECT COUNT(*) AS tot, SUM(CASE WHEN fx_status = 'quarantined' THEN 1 ELSE 0 END) AS q FROM listings WHERE search_id = ?",
            (sid,),
        ).fetchone()
        tot = int(tot_r["tot"] or 0)
        qcnt = int(tot_r["q"] or 0)
        if tot >= 5 and qcnt / tot > 0.20:
            _add(findings, "medium", "fx_quarantine", f"{name}: {qcnt}/{tot} ({qcnt / tot * 100:.0f}%) listings quarantined", search_id=sid)
        pkey = (str(wr["league"]).lower(), str(wr["item_group"] or sid))
        if pkey in seen_pools:
            continue
        seen_pools.add(pkey)
        _, pkl_path = resolve_model_artifact(conn, wr, ctx.models_dir)
        if pkl_path is None:
            continue
        try:
            with pkl_path.open("rb") as fh:
                bundle = pickle.load(fh)
        except Exception:
            continue
        buckets = {b["bucket_key"]: b for b in (bundle.get("buckets") or []) if isinstance(b, dict)}
        if not buckets:
            continue
        pool = load_active_pool_rows(conn, wr)
        for row in pool:
            px = row.get("price_exalt")
            if row.get("fx_status") != "ok" or px is None:
                continue
            f = row.get("features") or {}
            bk = f"skill{int(f.get('granted_skill_level') or 0)}|sock{int(f.get('socket_count') or 0)}|corr{int(bool(f.get('corrupted')))}|enc:{(f.get('enchant_hashes') or ['none'])[0]}"
            b = buckets.get(bk)
            if not b:
                continue
            p20, p50 = b.get("p20_exalt"), b.get("p50_exalt")
            if isinstance(p20, (int, float)) and p20 > 0 and float(px) < 0.15 * float(p20):
                _add(findings, "medium", "price_outlier_low", f"{name}: active {short_id(row['listing_id'])} at {float(px):.1f} ex < 15% of bucket P20 ({p20:.1f} ex)", search_id=sid, listing_id=str(row["listing_id"]))
            elif isinstance(p50, (int, float)) and p50 > 0 and float(px) > 10.0 * float(p50):
                _add(findings, "low", "price_outlier_high", f"{name}: active {short_id(row['listing_id'])} at {float(px):.1f} ex > 10x bucket P50 ({p50:.1f} ex)", search_id=sid, listing_id=str(row["listing_id"]))


def _check_system(conn: Any, hours: float, findings: list[dict[str, Any]]) -> None:
    if table_exists(conn, "fx_rates"):
        lg_row = conn.execute("SELECT league, MAX(fetched_at) AS ts FROM fx_rates GROUP BY league ORDER BY ts DESC LIMIT 1").fetchone()
        if lg_row:
            lg, ts = str(lg_row["league"]), str(lg_row["ts"])
            age_h = age_hours_since(ts)
            if age_h is None or age_h > 6.0:
                _add(findings, "medium", "fx_stale", f"FX rates for '{lg}' are stale ({fmt_num(age_h, 1)}h old)")
            present = {str(r["currency_slug"]) for r in conn.execute("SELECT currency_slug FROM fx_rates WHERE league = ?", (lg,)).fetchall()}
            missing = [s for s in _CORE_FX if s not in present]
            if missing:
                _add(findings, "medium", "fx_missing", f"FX rates for '{lg}' missing core slugs: {', '.join(missing)}")
    if table_exists(conn, "app_logs"):
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        err_rows = conn.execute("SELECT scope, message FROM app_logs WHERE level = 'error' AND ts >= ?", (cutoff,)).fetchall()
        grouped: Counter[tuple[str, str]] = Counter()
        for r in err_rows:
            msg = scrub_sensitive_text(str(r["message"] or ""))[:60]
            grouped[(str(r["scope"] or "general"), msg)] += 1
        for (scope, msg), cnt in grouped.most_common(10):
            _add(findings, "medium", "app_log_error", f"[{scope}] x{cnt}: {msg}")


def cmd_anomalies(ctx: CliContext, args: argparse.Namespace) -> int:
    findings: list[dict[str, Any]] = []
    conn = open_ro_conn(ctx.db_path)
    try:
        snap_modes = _check_models(conn, ctx, args.item, findings)
        _check_feed(conn, float(args.hours), args.item, snap_modes, findings)
        scanned_listings = _check_parser_drift(conn, int(args.sample_listings), bool(args.all_listings), args.item, findings)
        _check_outliers(conn, ctx, args.item, findings)
        _check_system(conn, float(args.hours), findings)
    finally:
        conn.close()

    order = {"high": 0, "medium": 1, "low": 2}
    findings.sort(key=lambda f: (order.get(f["severity"], 9), f["category"], f["summary"]))
    by_sev = dict(Counter(f["severity"] for f in findings))
    by_cat = dict(Counter(f["category"] for f in findings))
    payload = {
        "hours": float(args.hours),
        "scanned_listings": scanned_listings,
        "total_findings": len(findings),
        "counts_by_severity": {"high": by_sev.get("high", 0), "medium": by_sev.get("medium", 0), "low": by_sev.get("low", 0)},
        "counts_by_category": by_cat,
        "findings": findings,
    }

    def _render(d: dict[str, Any]) -> str:
        s = d["counts_by_severity"]
        header = (
            f"Anomalies (window={d['hours']:g}h, parser_scanned={d['scanned_listings']}): "
            f"total={d['total_findings']} (high={s['high']}, medium={s['medium']}, low={s['low']})"
        )
        if not d["findings"]:
            return header + "\nNo anomalies detected."
        tbl = render_table(
            ["sev", "category", "listing", "summary"],
            [[f["severity"].upper(), f["category"], short_id(f["listing_id"], 10) or "-", f["summary"]] for f in d["findings"]],
            max_width=64,
        )
        return header + "\n\n" + tbl

    emit(payload, _render, ctx.json_mode, compact=ctx.compact)
    if args.fail_on_high and payload["counts_by_severity"]["high"] > 0:
        return 2
    return 0


def _suggested_actions(api_ok: bool, findings: list[dict[str, Any]]) -> list[str]:
    actions: list[str] = []
    if not api_ok:
        actions.append(".\\start_floorwatch.ps1 -NoBrowser")
    seen: set[str] = set()
    for f in findings:
        if len(actions) >= 6:
            break
        cat, lid, sid = f["category"], f.get("listing_id"), f.get("search_id")
        cmd: str | None = None
        if cat in ("feed_mode_mismatch", "floor_divergence", "weak_high_tier", "floor_inversion") and lid:
            cmd = f".\\floorwatch.ps1 inspect {short_id(lid, 12)} --rescore"
        elif cat == "parser_drift":
            cmd = ".\\floorwatch.ps1 anomalies --all-listings"
        elif cat in ("model_artifact", "model_quality", "model_stale") and sid:
            cmd = f".\\floorwatch.ps1 model {short_id(sid, 12)} --probe"
        elif cat == "app_log_error":
            cmd = ".\\floorwatch.ps1 logs --level error --limit 25"
        elif cat in ("fx_stale", "fx_missing"):
            cmd = ".\\floorwatch.ps1 status"
        if cmd and cmd not in seen:
            seen.add(cmd)
            actions.append(cmd)
    return actions


def cmd_doctor(ctx: CliContext, args: argparse.Namespace) -> int:
    health = fetch_live_api(ctx.api_url, "/api/health", timeout=2.0)
    api_ok = bool(health["reachable"] and health["status_code"] == 200)
    findings: list[dict[str, Any]] = []
    conn = open_ro_conn(ctx.db_path)
    try:
        snap_modes = _check_models(conn, ctx, None, findings)
        _check_feed(conn, float(args.hours), None, snap_modes, findings)
        scanned = _check_parser_drift(conn, int(args.sample_listings), False, None, findings)
        _check_outliers(conn, ctx, None, findings)
        _check_system(conn, float(args.hours), findings)
    finally:
        conn.close()

    order = {"high": 0, "medium": 1, "low": 2}
    findings.sort(key=lambda f: (order.get(f["severity"], 9), f["category"], f["summary"]))
    by_sev = dict(Counter(f["severity"] for f in findings))
    high, med, low = by_sev.get("high", 0), by_sev.get("medium", 0), by_sev.get("low", 0)
    verdict = "critical" if high > 0 else ("degraded" if (not api_ok or med > 0) else "healthy")
    actions = _suggested_actions(api_ok, findings)
    payload = {
        "verdict": verdict,
        "api_reachable": api_ok,
        "api_status_code": health["status_code"],
        "api_health": health["data"] if api_ok else None,
        "api_error": health["error"],
        "scanned_listings": scanned,
        "counts_by_severity": {"high": high, "medium": med, "low": low},
        "top_findings": findings[:10],
        "next_steps": actions,
    }

    def _render(d: dict[str, Any]) -> str:
        s = d["counts_by_severity"]
        api_txt = f"UP ({d['api_status_code']})" if d["api_reachable"] else f"DOWN ({d['api_error'] or d['api_status_code']})"
        lines = [
            f"Doctor Verdict: {d['verdict'].upper()} | API: {api_txt} | findings: high={s['high']} medium={s['medium']} low={s['low']}",
        ]
        if d["top_findings"]:
            lines.extend([
                "", "Top Findings:",
                render_table(
                    ["sev", "category", "listing", "summary"],
                    [[f["severity"].upper(), f["category"], short_id(f["listing_id"], 10) or "-", f["summary"]] for f in d["top_findings"]],
                    max_width=64,
                ),
            ])
        if d["next_steps"]:
            lines.append("")
            lines.append("Recommended Next Steps:")
            lines.extend(f"  {cmd}" for cmd in d["next_steps"])
        return "\n".join(lines)

    emit(payload, _render, ctx.json_mode, compact=ctx.compact)
    if high > 0:
        return 2
    if not api_ok or med > 0:
        return 1
    return 0
