"""Read-only CLI command: model (bundle diagnostics, empirical buckets, and probes)."""

from __future__ import annotations

import argparse
import pickle
from datetime import datetime, timezone
from typing import Any

import numpy as np

from app.cli.formatters import emit, fmt_bytes, fmt_ex, fmt_num, fmt_pct, render_table
from app.cli.store import (
    CliContext,
    latest_snapshot,
    load_active_pool_rows,
    load_stat_labels_ro,
    make_stat_lookup,
    open_ro_conn,
    resolve_model_artifact,
    resolve_watchlist,
)
from app.features.corruption import classify_corrupted_rolls
from app.ml.pareto_parse import make_bucket_key
from app.ml.quantile_model import predict_model_details
from app.schemas import ExtractedItem


def _run_probes(
    bundle: dict[str, Any],
    all_bkeys: list[str],
    emp_reps: dict[str, dict[str, Any]],
    stat_lookup: Any,
) -> list[dict[str, Any]]:
    probes: list[dict[str, Any]] = []
    for bk in all_bkeys[:6]:
        rep = emp_reps.get(bk)
        if not rep:
            continue
        try:
            cand = ExtractedItem.model_validate(rep)
        except Exception:
            continue
        q20, q50, sig = predict_model_details(bundle, cand)
        probes.append({
            "bucket_key": bk, "kind": "representative", "value": None,
            "p20_exalt": round(q20, 2), "p50_exalt": round(q50, 2), "sigma": round(sig, 3),
        })
    drivers = bundle.get("top_drivers") or []
    top_drv = next((str(d.get("target") or "") for d in drivers if isinstance(d, dict) and "." in str(d.get("target") or "")), None)
    if top_drv and all_bkeys:
        base_rep = next((emp_reps[k] for k in all_bkeys if k in emp_reps and top_drv in (emp_reps[k].get("mod_bounds") or {})), None)
        if base_rep:
            lo, hi = base_rep["mod_bounds"][top_drv]
            mid = (float(lo) + float(hi)) / 2.0
            for label, val in (("lo", float(lo)), ("mid", mid), ("hi", float(hi)), ("vaal_over", float(hi) * 1.2)):
                try:
                    mod_copy = dict(base_rep)
                    mvals = dict(base_rep.get("mod_values") or {})
                    mvals[top_drv] = val
                    mod_copy["mod_values"] = mvals
                    if label == "vaal_over":
                        mod_copy["corrupted"] = True
                    cand = ExtractedItem.model_validate(mod_copy)
                    q20, q50, sig = predict_model_details(bundle, cand)
                    probes.append({
                        "bucket_key": f"sweep:{stat_lookup(top_drv) or top_drv}",
                        "kind": label, "value": round(val, 2),
                        "p20_exalt": round(q20, 2), "p50_exalt": round(q50, 2), "sigma": round(sig, 3),
                    })
                except Exception:
                    pass
    return probes


def cmd_model(ctx: CliContext, args: argparse.Namespace) -> int:
    conn = open_ro_conn(ctx.db_path)
    try:
        wl_row = resolve_watchlist(conn, args.selector)
        if wl_row is None:
            raise ValueError(f"No watchlist found matching '{args.selector}'.")
        sid = str(wl_row["search_id"])
        snap = latest_snapshot(conn, sid)
        mkey, pkl_path = resolve_model_artifact(conn, wl_row, ctx.models_dir)
        pool = load_active_pool_rows(conn, wl_row)
        stat_lookup = make_stat_lookup(load_stat_labels_ro(conn))
        bundle: dict[str, Any] | None = None
        pkl_error: str | None = None
        if pkl_path is not None:
            try:
                with pkl_path.open("rb") as fh:
                    loaded = pickle.load(fh)
                if isinstance(loaded, dict):
                    bundle = loaded
            except Exception as exc:
                pkl_error = f"{type(exc).__name__}: {exc}"
    finally:
        conn.close()

    emp_prices: dict[str, list[float]] = {}
    emp_reps: dict[str, dict[str, Any]] = {}
    for r in pool:
        if r.get("fx_status") != "ok" or r.get("price_exalt") is None:
            continue
        f = r.get("features") or {}
        _, _, vr = classify_corrupted_rolls(
            bool(f.get("corrupted", False)), f.get("mod_values"), f.get("mod_bounds"),
            f.get("explicit_stat_hashes"), bundle.get("polarity_overrides") if bundle else None,
        )
        bk = make_bucket_key(
            int(f.get("granted_skill_level") or 0), int(f.get("socket_count") or 0),
            bool(f.get("corrupted", False)), list(f.get("enchant_hashes") or []),
        )
        if bool(f.get("corrupted", False)):
            bk = f"{bk}|vaal:{vr}"
        emp_prices.setdefault(bk, []).append(float(r["price_exalt"]))
        emp_reps.setdefault(bk, f)

    bundle_buckets = {b["bucket_key"]: b for b in (bundle.get("buckets") or []) if isinstance(b, dict)} if bundle else {}
    all_bkeys = sorted(set(emp_prices.keys()) | set(bundle_buckets.keys()), key=lambda k: (-len(emp_prices.get(k, [])), k))
    bucket_rows = [
        {
            "bucket_key": bk, "n_active": int(ps.size),
            "emp_min": float(np.min(ps)) if ps.size else None,
            "emp_p20": float(np.quantile(ps, 0.20)) if ps.size else None,
            "emp_p50": float(np.quantile(ps, 0.50)) if ps.size else None,
            "emp_max": float(np.max(ps)) if ps.size else None,
            "mdl_p20": bb.get("p20_exalt"), "mdl_p50": bb.get("p50_exalt"), "mdl_sigma": bb.get("oof_sigma"),
        }
        for bk in all_bkeys[:16]
        for ps, bb in ((np.asarray(emp_prices.get(bk, []), dtype=np.float64), bundle_buckets.get(bk) or {}),)
    ]

    st = pkl_path.stat() if pkl_path is not None and pkl_path.is_file() else None
    payload: dict[str, Any] = {
        "watchlist": {"search_id": sid, "item_name": wl_row["item_name"] or wl_row["label"], "league": wl_row["league"], "pool_active": len(pool), "model_key": mkey},
        "artifact": {
            "path": str(pkl_path) if pkl_path else None, "exists": pkl_path is not None,
            "size_bytes": st.st_size if st else None,
            "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat() if st else None,
            "error": pkl_error,
        },
        "snapshot": dict(snap) if snap else None,
        "diagnostics": (
            {
                "sample_count": bundle.get("sample_count"), "use_gbdt": bundle.get("use_gbdt"),
                "cv_skill_score": bundle.get("cv_skill_score"), "cv_mdape": bundle.get("cv_mdape"),
                "cv_pinball_loss": bundle.get("cv_pinball_loss"), "cv_coverage": bundle.get("cv_coverage"),
                "oof_sigma": bundle.get("oof_sigma"), "cal_shift_log": bundle.get("cal_shift_log"),
                "cqr_z": bundle.get("cqr_z"), "use_net_rune_price": bundle.get("use_net_rune_price"),
                "trained_at": bundle.get("trained_at"),
                "top_drivers": bundle.get("top_drivers") or [],
                "drawback_mod_hashes": bundle.get("drawback_mod_hashes") or [],
                "mod_weights": bundle.get("mod_weights") or {},
            } if bundle else None
        ),
        "buckets": bucket_rows,
    }
    if args.probe and bundle is not None:
        payload["probes"] = _run_probes(bundle, all_bkeys, emp_reps, stat_lookup)

    def _render(d: dict[str, Any]) -> str:
        w, art, diag = d["watchlist"], d["artifact"], d["diagnostics"]
        lines = [
            f"Model: {w['item_name']} [{w['league']}] (search_id={w['search_id']}, pool_active={w['pool_active']})",
            f"Artifact: {art['path'] or 'MISSING'} ({fmt_bytes(art['size_bytes'])}, err={art['error'] or 'none'})",
        ]
        if diag:
            lines.append(
                f"Stats: n={diag['sample_count']} use_gbdt={diag['use_gbdt']} skill={fmt_num(diag['cv_skill_score'], 3)} "
                f"mdape={fmt_pct(diag['cv_mdape'])} pinball={fmt_num(diag['cv_pinball_loss'], 3)} "
                f"cov={fmt_pct(diag['cv_coverage'])} oof_sigma={fmt_num(diag['oof_sigma'], 3)} "
                f"cqr_z={fmt_num(diag['cqr_z'], 3)} net_rune={diag['use_net_rune_price']}"
            )
            if diag["top_drivers"]:
                lines.append("Top drivers: " + ", ".join(f"{x.get('label') or x.get('target')} ({fmt_num(x.get('weight'), 2)})" for x in diag["top_drivers"][:5]))
        lines.extend([
            "", "Buckets (empirical active vs model baseline):",
            render_table(
                ["bucket", "n", "emp_min", "emp_p20", "emp_p50", "emp_max", "mdl_p20", "mdl_p50", "sigma"],
                [
                    [b["bucket_key"], b["n_active"], fmt_ex(b["emp_min"]), fmt_ex(b["emp_p20"]), fmt_ex(b["emp_p50"]),
                     fmt_ex(b["emp_max"]), fmt_ex(b["mdl_p20"]), fmt_ex(b["mdl_p50"]), fmt_num(b["mdl_sigma"], 2)]
                    for b in d["buckets"]
                ],
                max_width=40,
            ),
        ])
        if d.get("probes"):
            lines.extend([
                "", "Model Probes:",
                render_table(
                    ["bucket/sweep", "kind", "val", "p20", "p50", "sigma"],
                    [[p["bucket_key"], p["kind"], fmt_num(p["value"], 1), fmt_ex(p["p20_exalt"]), fmt_ex(p["p50_exalt"]), fmt_num(p["sigma"], 3)] for p in d["probes"]],
                    max_width=40,
                ),
            ])
        return "\n".join(lines)

    emit(payload, _render, ctx.json_mode, compact=ctx.compact)
    return 0
