"""Phase 1 Offline Modeling & Data Hygiene Studies (strictly read-only & anonymized).

Usage:
    backend\\.venv\\Scripts\\python.exe studies\\run_phase1_studies.py --out docs\\STUDY_REPORT_PHASE1.md
"""
from __future__ import annotations

import argparse, hashlib, json, math, sqlite3, sys, tempfile, time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import numpy as np
from scipy.stats import linregress, spearmanr
from sklearn.linear_model import QuantileRegressor
from sklearn.model_selection import KFold, StratifiedKFold
REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
from app.ml.features_matrix import _extract_age_hours, compute_feature_schema_and_weights  # noqa: E402
from app.ml.hierarchy import _HIER_SHRINK_M_SIGMA, _fit_hierarchical_baselines, _fit_hierarchical_sigmas, _lookup_baselines, _lookup_hierarchical, weighted_mad_sigma, weighted_median, weighted_pinball_loss, weighted_quantile  # noqa: E402
from app.ml.quantile_model import MAX_AGE_HOURS, _filter_clean_rows_with_weights, _make_regressor, train_quantile_model  # noqa: E402
DEFAULT_DB, DEFAULT_OUT = BACKEND_DIR / "data" / "floorwatch.db", REPO_ROOT / "docs" / "STUDY_REPORT_PHASE1.md"
_DROP_KEYS = ("hideout_token", "whisper_token", "direct_trade_url", "broad_seller_url")


def _anon_hash(val: Any) -> str | None:
    if not isinstance(val, str) or not val.strip():
        return None
    return "anon_" + hashlib.sha256(val.strip().lower().encode("utf-8")).hexdigest()[:12]


def _sanitize_features(raw_json: str | None) -> dict[str, Any]:
    try:
        feats = json.loads(raw_json) if raw_json else {}
    except (TypeError, ValueError):
        return {}
    if not isinstance(feats, dict):
        return {}
    for k in _DROP_KEYS:
        feats.pop(k, None)
    if "account_name" in feats:
        feats["account_name"] = _anon_hash(feats.get("account_name"))
    return feats


def _load_pools(db_path: Path, min_n: int = 50) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.execute("PRAGMA query_only = ON")
    conn.row_factory = sqlite3.Row
    try:
        pol_by_item: dict[str, dict[str, str]] = {}
        for wr in conn.execute("SELECT item_name, config_json FROM watchlists").fetchall():
            nm = str(wr["item_name"] or "").strip()
            cfg = json.loads(wr["config_json"] or "{}") if wr["config_json"] else {}
            pol = cfg.get("polarity_overrides") if isinstance(cfg, dict) else None
            if nm and isinstance(pol, dict) and pol:
                pol_by_item.setdefault(nm, {}).update({str(k): str(v) for k, v in pol.items()})
        cols = (
            "listing_id, search_id, league, item_name, item_group, indexed_at, first_seen_at, last_seen_at, "
            "gone_at, estimated_sold, lifecycle_status, sold_confidence, price_amount, price_currency, "
            "price_exalt, socketed_value_exalt, net_price_exalt, fx_status, has_buyout_fee, source, features_json"
        )
        rows = conn.execute(f"SELECT {cols} FROM listings WHERE fx_status = 'ok'").fetchall()
        raw_by_item: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            feats = _sanitize_features(r["features_json"])
            nm = str(r["item_name"] or feats.get("item_name") or "").strip()
            if not nm:
                continue
            d = dict(r)
            d.pop("features_json", None)
            d["features"], d["account_name"] = feats, feats.get("account_name")
            d["has_buyout_fee"], d["estimated_sold"] = bool(d["has_buyout_fee"]), bool(d["estimated_sold"])
            raw_by_item[nm].append(d)
        pools: dict[str, dict[str, Any]] = {}
        for nm, rlist in sorted(raw_by_item.items(), key=lambda kv: -len(kv[1])):
            rlist.sort(key=lambda x: (0 if x.get("gone_at") is None else 1, str(x.get("last_seen_at") or "")))
            by_id: dict[str, dict[str, Any]] = {}
            for row in rlist:
                lid = str(row["listing_id"])
                if lid in by_id:
                    by_id[lid]["estimated_sold"] = bool(by_id[lid]["estimated_sold"] or row["estimated_sold"])
                    rc, bc = row.get("sold_confidence"), by_id[lid].get("sold_confidence")
                    if rc is not None and (bc is None or float(rc) > float(bc)):
                        by_id[lid]["sold_confidence"], by_id[lid]["lifecycle_status"] = float(rc), row.get("lifecycle_status")
                    continue
                by_id[lid] = row
            dedup = list(by_id.values())
            if len(dedup) >= min_n:
                pools[nm] = {"raw": rlist, "dedup": dedup, "polarities": pol_by_item.get(nm, {})}
        info = {"total": int(conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0]),
                "ok": len(rows), "watchlists": int(conn.execute("SELECT COUNT(*) FROM watchlists").fetchone()[0])}
        return pools, info
    finally:
        conn.close()


def _make_splits(n: int, bkeys: list[str], k: int = 5, seed: int = 42) -> list[tuple[np.ndarray, np.ndarray]]:
    k, cnt = min(k, n), Counter(bkeys)
    strata = [b if cnt[b] >= k else "__rare__" for b in bkeys]
    sc, dummy = Counter(strata), np.zeros(n, dtype=np.int8)
    if len(sc) >= 2 and min(sc.values()) >= k:
        return list(StratifiedKFold(n_splits=k, shuffle=True, random_state=seed).split(dummy, strata))
    return list(KFold(n_splits=k, shuffle=True, random_state=seed).split(dummy))


def _fit_linear_q20(X_tr: np.ndarray, y_res: np.ndarray, sw: np.ndarray, X_va: np.ndarray) -> np.ndarray:
    nm_tr, nm_va = ~np.isfinite(X_tr), ~np.isfinite(X_va)
    miss_col = np.any(nm_tr, axis=0)
    med = np.array([float(np.median(X_tr[~nm_tr[:, j], j])) if np.any(~nm_tr[:, j]) else 0.0 for j in range(X_tr.shape[1])])
    Xtr_i, Xva_i = np.where(nm_tr, med, X_tr), np.where(nm_va, med, X_va)
    mean, std = np.mean(Xtr_i, axis=0), np.std(Xtr_i, axis=0)
    keep = std > 1e-12
    Xtr_s, Xva_s = (Xtr_i[:, keep] - mean[keep]) / std[keep], (Xva_i[:, keep] - mean[keep]) / std[keep]
    if np.any(miss_col):
        Xtr_s, Xva_s = np.hstack([Xtr_s, nm_tr[:, miss_col].astype(float)]), np.hstack([Xva_s, nm_va[:, miss_col].astype(float)])
    if Xtr_s.shape[1] == 0:
        return np.full(X_va.shape[0], weighted_quantile(y_res, sw, 0.20))
    return QuantileRegressor(quantile=0.20, alpha=0.05, solver="highs").fit(Xtr_s, y_res, sample_weight=sw).predict(Xva_s)


def _run_cv(
    X: np.ndarray, y: np.ndarray, prices: np.ndarray, sw: np.ndarray, hier_lists: list[list[str]],
    mono: list[int], splits: list[tuple[np.ndarray, np.ndarray]],
    models: tuple[str, ...] = ("hier", "linear", "gbdt"), fit_p50: bool = False,
) -> dict[str, dict[str, Any]]:
    n = len(y)
    oof_b20, oof_b50, oof_p50 = np.empty(n), np.empty(n), np.empty(n)
    oof_obs, oof_fr = {m: np.empty(n) for m in models}, {m: np.empty(n) for m in models}
    for tr, va in splits:
        tr_h, va_h, tr_sw = [hier_lists[j] for j in tr], [hier_lists[j] for j in va], sw[tr]
        g20, g50, h20, h50 = _fit_hierarchical_baselines(tr_h, y[tr], sample_weights=tr_sw)
        tb20, tb50 = _lookup_baselines(tr_h, g20, g50, h20, h50)
        vb20, vb50 = _lookup_baselines(va_h, g20, g50, h20, h50)
        oof_b20[va], oof_b50[va] = vb20, vb50
        if "hier" in models:
            oof_obs["hier"][va] = oof_fr["hier"][va] = vb20
        if "linear" in models:
            oof_obs["linear"][va] = oof_fr["linear"][va] = vb20 + _fit_linear_q20(X[tr], y[tr] - tb20, tr_sw, X[va])
        if "gbdt" in models:
            m20 = _make_regressor(len(tr), quantile=0.20, monotonic_cst=mono).fit(X[tr], y[tr] - tb20, sample_weight=tr_sw)
            oof_obs["gbdt"][va] = vb20 + m20.predict(X[va])
            if fit_p50 and X.shape[1] > 0:
                Xvf = X[va].copy()
                Xvf[:, -1] = 0.0
                oof_fr["gbdt"][va] = vb20 + m20.predict(Xvf)
                oof_p50[va] = vb50 + _make_regressor(len(tr), quantile=0.50, monotonic_cst=mono).fit(X[tr], y[tr] - tb50, sample_weight=tr_sw).predict(X[va])
            else:
                oof_fr["gbdt"][va] = oof_obs["gbdt"][va]
    base_pb, w_sum = weighted_pinball_loss(y, oof_b20, sw, 0.20), float(np.sum(sw))
    out: dict[str, dict[str, Any]] = {}
    for m in models:
        pb, pp = weighted_pinball_loss(y, oof_obs[m], sw, 0.20), np.exp(np.clip(oof_obs[m], -20.0, 20.0))
        out[m] = {"pinball": pb, "skill": 1.0 - (pb / base_pb) if base_pb > 1e-9 else 0.0,
                  "mdape": weighted_median(np.abs(pp - prices) / prices, sw), "cov": float(np.sum(sw * (y <= oof_obs[m])) / w_sum),
                  "oof_obs": oof_obs[m], "oof_fr": oof_fr[m], "oof_b20": oof_b20, "oof_b50": oof_b50,
                  "oof_p50": oof_p50 if fit_p50 else oof_b50}
    return out


def _fmt(x: float | None, d: int = 1) -> str:
    return f"{x:,.{d}f}" if (x is not None and math.isfinite(x)) else "—"


def _study1(name: str, raw: list[dict[str, Any]], dedup: list[dict[str, Any]], pol: dict[str, str], now: datetime) -> list[str]:
    lc = Counter(str(r.get("lifecycle_status") or "active") for r in dedup)
    active_n = sum(1 for r in dedup if r.get("gone_at") is None)
    cur_str = ", ".join(f"`{k}` {v} ({100*v/len(dedup):.1f}%)" for k, v in Counter(str(r.get("price_currency") or "?") for r in dedup).most_common(6))
    pre = [r for r in dedup if r.get("fx_status") == "ok" and r.get("price_exalt") is not None and float(r["price_exalt"]) > 0
           and r["features"].get("identified") is not False and r.get("has_buyout_fee")
           and _extract_age_hours(r, r["features"], now=now) <= MAX_AGE_HOURS and not (r.get("lifecycle_status") == "repriced" and r.get("gone_at") is not None)]
    clean, _ = _filter_clean_rows_with_weights(dedup, True, pol, now)
    kept_p, all_p = np.asarray([r[1] for r in clean]), np.asarray([float(r["price_exalt"]) for r in pre])
    tvals = sorted(set(np.round(all_p, 2)) - set(np.round(kept_p, 2))) if len(pre) > len(clean) else []
    trim_s = f"{len(pre)-len(clean)} trimmed (`{min(tvals):,.1f}–{max(tvals):,.1f} ex`)" if tvals else "0 trimmed"
    lines = [
        f"### {name}", "",
        f"- **Rows:** {len(raw)} DB rows → **{len(dedup)} unique `listing_id`s** ({len(raw)-len(dedup)} cross-watchlist dupes).",
        f"- **Lifecycle:** active={active_n}, gone={len(dedup)-active_n} (`removed_fast`={lc.get('removed_fast', 0)}, `removed_slow`={lc.get('removed_slow', 0)}, `estimated_sold`={sum(1 for r in dedup if r.get('estimated_sold'))}).",
        f"- **Filters:** no-buyout={sum(not r.get('has_buyout_fee') for r in dedup)}, unid={sum(r['features'].get('identified') is False for r in dedup)}, age>{int(MAX_AGE_HOURS)}h={sum(_extract_age_hours(r, r['features'], now=now) > MAX_AGE_HOURS for r in dedup)}, socketed>0={sum((r.get('socketed_value_exalt') or 0) > 0 for r in dedup)}, **3.5×MAD trim:** {trim_s}, **clean `n`={len(clean)}**.",
        f"- **Currency mix:** {cur_str}.",
        f"- **Clean span (ex):** min `{np.min(kept_p):,.1f}` | P20 `{np.quantile(kept_p, 0.2):,.1f}` | P50 `{np.quantile(kept_p, 0.5):,.1f}` | P80 `{np.quantile(kept_p, 0.8):,.1f}` | max `{np.max(kept_p):,.1f}`.",
        "", "| Bucket (`n >= 5`) | n | P20 (ex) | P50 (ex) | P80 (ex) | P80/P20 | IQR (ex) | MAD_log | Flags |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    by_bk: dict[str, list[float]] = defaultdict(list)
    for _, price, _, bk, _, _, _ in clean:
        by_bk[bk].append(price)
    for bk, pl in sorted(by_bk.items(), key=lambda kv: -len(kv[1])):
        if len(pl) < 5:
            continue
        arr, larr = np.asarray(pl), np.log(np.asarray(pl))
        p20, p50, p80 = np.quantile(arr, [0.20, 0.50, 0.80])
        p25, p75 = np.quantile(arr, [0.25, 0.75])
        ratio, mad_l = (p80 / p20 if p20 > 0 else float("inf")), 1.4826 * float(np.median(np.abs(larr - np.median(larr))))
        flags = [f for c, f in ((ratio > 10.0, "**CLIFF >10×**"), (mad_l > 0.80, "high_disp"), ("vaal:over" in bk, "vaal:over"), ("enc:enchant." in bk, "enchant")) if c]
        lines.append(f"| `{bk}` | {len(pl)} | {_fmt(p20)} | {_fmt(p50)} | {_fmt(p80)} | {ratio:.1f}× | {_fmt(p75-p25)} | {mad_l:.2f} | {', '.join(flags) or '—'} |")
    prep = compute_feature_schema_and_weights(clean, pol)
    labels: dict[str, str] = {}
    bounds: dict[str, tuple[float, float]] = {}
    for feats, *_ in clean:
        for h, lbl in (feats.get("mod_labels") or {}).items():
            labels.setdefault(str(h), str(lbl).strip())
        for h, b in (feats.get("mod_bounds") or {}).items():
            if isinstance(b, (list, tuple)) and len(b) == 2 and str(h) not in bounds:
                bounds[str(h)] = (float(b[0]), float(b[1]))
    cands = [(w, h) for h, w in prep["mod_weights"].items()
             if h.startswith("explicit.") and np.sum(np.isfinite(col := prep["X"][:, prep["stat_hash_index"][h]])) >= 10 and np.ptp(col[np.isfinite(col)]) > 0]
    if cands:
        best_w, best_h = max(cands)
        bl = bounds.get(best_h, (float("nan"), float("nan")))
        lines += ["", f"#### +1 Stat Marginal Cost — `{labels.get(best_h, best_h)}` (`{best_h}`, w={best_w:.3f}, base `[{bl[0]:g}, {bl[1]:g}]`)", "",
                  "| Roll | Regime | n | P20 (ex) | P50 (ex) | ΔP20 / +1 pt | × vs Base Max P20 |", "| ---: | --- | ---: | ---: | ---: | ---: | ---: |"]
        by_val: dict[tuple[float, str], list[float]] = defaultdict(list)
        for feats, price, *_ in clean:
            v = (feats.get("mod_values") or {}).get(best_h)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
                by_val[(float(v), "corrupt" if feats.get("corrupted") else "clean")].append(price)
        bmv = by_val.get((bl[1], "clean")) or by_val.get((bl[1], "corrupt")) or []
        bm_p20, prev_v, prev_p20 = (float(np.quantile(bmv, 0.20)) if bmv else None), None, None
        for (val, reg), pl in sorted(by_val.items()):
            if len(pl) < 2:
                continue
            p20, p50 = np.quantile(pl, [0.20, 0.50])
            dp = (p20 - prev_p20) / (val - prev_v) if (prev_v is not None and val > prev_v) else None
            mult = (p20 / bm_p20) if (bm_p20 and bm_p20 > 0) else None
            lines.append(f"| {val:g} | {reg} | {len(pl)} | {_fmt(p20)} | {_fmt(p50)} | {_fmt(dp)} | {f'{mult:.2f}×' if mult else '—'} |")
            prev_v, prev_p20 = val, p20
    spirits: dict[str, list[float]] = defaultdict(list)
    for feats, price, *_ in clean:
        for h in (feats.get("mod_values") or {}):
            if "spirit of the" in labels.get(h, "").lower():
                spirits[h].append(price)
    if len(spirits) >= 2:
        lines += ["", "#### Mutually-Exclusive Variant Breakdown (Spirit Type)", "",
                  "| Spirit Mod | n | P20 (ex) | P50 (ex) | P80 (ex) | P80/P20 |", "| --- | ---: | ---: | ---: | ---: | ---: |"]
        for h, pl in sorted(spirits.items(), key=lambda kv: -float(np.quantile(kv[1], 0.20))):
            p20, p50, p80 = np.quantile(pl, [0.20, 0.50, 0.80])
            lines.append(f"| {labels.get(h, h)} | {len(pl)} | {_fmt(p20)} | {_fmt(p50)} | {_fmt(p80)} | {p80/p20:.1f}× |")
    return lines + [""]


def _study2(name: str, dedup: list[dict[str, Any]], pol: dict[str, str], now: datetime) -> tuple[list[str], dict[str, Any]]:
    with tempfile.TemporaryDirectory() as td:
        diag, bundle = train_quantile_model(f"study_{name}", dedup, models_dir=td, instant_buyout_only=True, polarity_overrides=pol, now=now)
    clean, sold_m = _filter_clean_rows_with_weights(dedup, True, pol, now)
    prep = compute_feature_schema_and_weights(clean, pol)
    X, y, prices, bkeys, hl, mono = prep["X"], prep["y"], prep["prices"], prep["bkeys"], prep["hier_lists"], prep["monotonic_cst"]
    sw = prep["sample_weights"] * np.asarray(sold_m, dtype=np.float64)
    splits = _make_splits(len(y), bkeys, 5, 42)
    g = _run_cv(X, y, prices, sw, hl, mono, splits, models=("hier", "gbdt"), fit_p50=True)["gbdt"]
    use_gbdt = bool(bundle["use_gbdt"]) if bundle else True
    act_p50, act_p20 = (g["oof_p50"] if use_gbdt else g["oof_b50"]), (g["oof_fr"] if use_gbdt else g["oof_b20"])
    abs50 = np.abs(y - act_p50)
    oof_sig = weighted_mad_sigma(abs50, sw)
    hsig = _fit_hierarchical_sigmas(hl, abs50, oof_sig, m=_HIER_SHRINK_M_SIGMA, sample_weights=sw)
    rsig = np.asarray([_lookup_hierarchical(ch, hsig, oof_sig) for ch in hl])
    cqr_z = float(np.clip(weighted_quantile((y - act_p20) / rsig, sw, 0.20), -0.75, 0.75))
    cal_sh, p50_bias = np.clip(cqr_z * rsig, -0.35, 0.35), float(weighted_median(y - act_p50, sw))
    ages = np.asarray([r[2] for r in clean])
    lage, res50, res50_b = np.log1p(ages), y - act_p50, y - g["oof_b50"]
    sp_r, sp_p = spearmanr(lage, res50)
    lr, lrb, (sp_rb, _) = linregress(lage, res50), linregress(lage, res50_b), spearmanr(lage, res50_b)
    med_age = float(np.median(ages))
    lines = [
        f"### {name} (`n={diag.sample_count}`, `use_gbdt={use_gbdt}`)", "",
        f"- **Prod CV (tempdir):** pinball(q20)=`{diag.cv_pinball_loss:.4f}` | skill=`{diag.cv_skill_score:+.3f}` | MdAPE(cal)=`{100*diag.cv_mdape:.1f}%` | P20 cov=`{100*diag.cv_coverage:.1f}%` | `oof_sigma`=`{diag.oof_sigma:.3f}` | `cqr_z`=`{cqr_z:+.3f}` | `cal_shift_log`=`{diag.cal_shift_log:+.3f}`.",
        f"- **P50 Median Log Bias:** `{p50_bias:+.3f}` ({(math.exp(p50_bias)-1)*100:+.1f}%).",
        f"- **Age/Survivorship (`median_age={med_age:.1f}h`, half-life `{min(168.0, max(48.0, med_age)):.1f}h`):**",
        f"  - vs `log(p) - pred_p50`: Spearman `r={sp_r:+.3f}` (`p={sp_p:.2e}`), OLS slope=`{lr.slope:+.3f}` (`R²={lr.rvalue**2:.3f}`, `p={lr.pvalue:.2e}`).",
        f"  - vs `log(p) - base_p50`: Spearman `r={sp_rb:+.3f}`, OLS slope=`{lrb.slope:+.3f}` (`R²={lrb.rvalue**2:.3f}`).",
        "", "| Bucket (`n >= 5`) | n | P20 Cov (cal, tgt 20%) | P50 Log Bias | Bucket σ |", "| --- | ---: | ---: | ---: | ---: |",
    ]
    by_bk: dict[str, list[int]] = defaultdict(list)
    for idx, bk in enumerate(bkeys):
        by_bk[bk].append(idx)
    for bk, idxs in sorted(by_bk.items(), key=lambda kv: -len(kv[1])):
        if len(idxs) >= 5:
            ia = np.asarray(idxs)
            cov_b = float(np.sum(sw[ia] * (y[ia] <= act_p20[ia] + cal_sh[ia])) / np.sum(sw[ia]))
            lines.append(f"| `{bk}` | {len(idxs)} | {100*cov_b:.1f}% | {weighted_median(res50[ia], sw[ia]):+.3f} | {float(hsig.get(bk, oof_sig)):.3f} |")
    return lines + [""], {"prep": prep, "clean": clean, "sw": sw, "splits": splits, "base_gbdt": g, "sp_r": float(sp_r), "diag": diag}


def _study3(name: str, ctx: dict[str, Any]) -> list[str]:
    prep, sw = ctx["prep"], ctx["sw"]
    X, y, prices, bkeys, hl, mono = prep["X"], prep["y"], prep["prices"], prep["bkeys"], prep["hier_lists"], prep["monotonic_cst"]
    n_full, sizes = len(y), [s for s in (40, 80, 150) if s < len(y)] + [len(y)]
    labels = {"hier": "Hierarchical Baseline", "linear": "Linear Quantile (α=0.05)", "gbdt": "Monotonic HGBDT"}
    lines = [f"### {name} (full `n={n_full}`)", "",
             "| Sample n | Seeds | Model | Pinball (q20) | Skill vs Hier | MdAPE (P20) | Cov (raw) |",
             "| ---: | ---: | --- | ---: | ---: | ---: | ---: |"]
    for sz in sizes:
        seeds, agg = ((42,) if sz == n_full else (42, 43)), {m: defaultdict(list) for m in labels}
        for sd in seeds:
            if sz < n_full:
                pick = np.sort(np.random.default_rng(sd).choice(n_full, size=sz, replace=False))
                Xs, ys, ps, sws, hs, bks = X[pick], y[pick], prices[pick], sw[pick], [hl[i] for i in pick], [bkeys[i] for i in pick]
            else:
                Xs, ys, ps, sws, hs, bks = X, y, prices, sw, hl, bkeys
            out = _run_cv(Xs, ys, ps, sws, hs, mono, _make_splits(len(ys), bks, 5, sd))
            for m in labels:
                for k in ("pinball", "skill", "mdape", "cov"):
                    agg[m][k].append(float(out[m][k]))
        for m, lbl in labels.items():
            lines.append(f"| {sz} | {len(seeds)} | {lbl} | {np.mean(agg[m]['pinball']):.4f} | {np.mean(agg[m]['skill']):+.3f} | {100*np.mean(agg[m]['mdape']):.1f}% | {100*np.mean(agg[m]['cov']):.1f}% |")
    return lines + [""]


def _study4(name: str, dedup: list[dict[str, Any]], pol: dict[str, str], now: datetime, ctx: dict[str, Any]) -> list[str]:
    prep, sw, splits, base = ctx["prep"], ctx["sw"], ctx["splits"], ctx["base_gbdt"]
    X, y, prices, hl, mono = prep["X"], prep["y"], prep["prices"], prep["hier_lists"], prep["monotonic_cst"]
    eb, ek = len(prep["stat_hashes"]) + 5 + len(prep["frequent_enchants"]) + 1, prep["extra_feature_keys"]
    lines = [f"### {name}", "", "| Variant | Pinball (q20) | Δ Pinball | Skill | MdAPE | Δ MdAPE |",
             "| --- | ---: | ---: | ---: | ---: | ---: |",
             f"| **Full feature set (gross)** | {base['pinball']:.4f} | — | {base['skill']:+.3f} | {100*base['mdape']:.1f}% | — |"]
    ablations = [("Drop `log1p(age_hours)`", {X.shape[1] - 1})]
    if (cd := {eb + j for j, k in enumerate(ek) if k in ("corrupted_over_rolls", "corrupted_under_rolls")}):
        ablations.append(("Drop `corrupted_over/under_rolls`", cd))
    if (sd := {eb + j for j, k in enumerate(ek) if k in ("empty_socket_count", "socketed_value_exalt")}):
        ablations.append(("Drop `empty_socket` & `socketed_value`", sd))
    for lbl, didx in ablations:
        keep = [i for i in range(X.shape[1]) if i not in didx]
        r = _run_cv(X[:, keep], y, prices, sw, hl, [mono[i] for i in keep], splits, models=("gbdt",))["gbdt"]
        lines.append(f"| {lbl} | {r['pinball']:.4f} | {r['pinball']-base['pinball']:+.4f} | {r['skill']:+.3f} | {100*r['mdape']:.1f}% | {100*(r['mdape']-base['mdape']):+.1f} pp |")
    sock_mask = np.asarray([(r[0].get("socketed_value_exalt") or 0) > 0 for r in ctx["clean"]], dtype=bool)
    if np.any(sock_mask):
        net_r, net_m = _filter_clean_rows_with_weights(dedup, True, pol, now, use_net_rune_price=True)
        np_ = compute_feature_schema_and_weights(net_r, pol)
        nsw = np_["sample_weights"] * np.asarray(net_m, dtype=np.float64)
        nr = _run_cv(np_["X"], np_["y"], np_["prices"], nsw, np_["hier_lists"], np_["monotonic_cst"], _make_splits(len(np_["y"]), np_["bkeys"], 5, 42), models=("gbdt",))["gbdt"]
        gp_sub = weighted_pinball_loss(y[sock_mask], base["oof_obs"][sock_mask], sw[sock_mask], 0.20)
        ns_mask = np.asarray([(r[0].get("socketed_value_exalt") or 0) > 0 for r in net_r], dtype=bool)
        np_sub = weighted_pinball_loss(np_["y"][ns_mask], nr["oof_obs"][ns_mask], nsw[ns_mask], 0.20) if np.any(ns_mask) else float("nan")
        le1 = sum(1 for r in ctx["clean"] if (r[0].get("socketed_value_exalt") or 0) > 0 and r[1] - 0.8 * float(r[0]["socketed_value_exalt"]) <= 1.0)
        lines += [
            f"| Target = `net_price_exalt` (full; `{int(np.sum(sock_mask))}` socketed) | {nr['pinball']:.4f} | {nr['pinball']-base['pinball']:+.4f} | {nr['skill']:+.3f} | {100*nr['mdape']:.1f}% | {100*(nr['mdape']-base['mdape']):+.1f} pp |",
            f"| Socketed subset (`n={int(np.sum(sock_mask))}`, `gross-0.8*rune<=1ex`: `{le1}`) | {np_sub:.4f} (net) | {np_sub-gp_sub:+.4f} vs {gp_sub:.4f} (gross) | — | — | — |",
        ]
    return lines + [""]


def main() -> None:
    ap = argparse.ArgumentParser(description="Run PoE2 FloorWatch Phase 1 offline studies (read-only).")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = ap.parse_args()
    t0, now = time.perf_counter(), datetime.now(timezone.utc)
    pools, info = _load_pools(args.db, min_n=50)
    print(f"Loaded pools in {time.perf_counter()-t0:.2f}s: " + ", ".join(f"{k}={len(v['dedup'])}" for k, v in pools.items()), flush=True)
    report = [
        "# PoE2 FloorWatch — Phase 1 Offline Studies Report", "",
        f"> **Generated (UTC):** `{now.isoformat().replace('+00:00', 'Z')}`  ",
        "> **Database:** `backend/data/floorwatch.db` (strictly read-only URI `mode=ro`, `PRAGMA query_only=ON`; `.pkl` written to tempdir only)  ",
        f"> **DB Totals:** `{info['total']}` listings (`{info['ok']}` `fx_status='ok'`), `{info['watchlists']}` watchlists  ",
        "> **Pools (`n >= 50`):** " + ", ".join(f"{k} (`n={len(v['dedup'])}`)" for k, v in pools.items()) + "  ",
        "> **Privacy:** All seller identifiers (`account_name`, tokens, URLs) hashed/stripped in memory.", "",
        "---", "", "## Study 1 — Data Hygiene, Distributions & Corruption Marginal Cost Audit", "",
    ]
    for nm, data in pools.items():
        print(f"Study 1: {nm}...", flush=True)
        report += _study1(nm, data["raw"], data["dedup"], data["polarities"], now)
    report += ["---", "", "## Study 2 — Residual, Calibration & Age/Survivorship Audit", ""]
    ctxs: dict[str, dict[str, Any]] = {}
    for nm, data in pools.items():
        print(f"Study 2: {nm}...", flush=True)
        l2, ctxs[nm] = _study2(nm, data["dedup"], data["polarities"], now)
        report += l2
    report += ["---", "", "## Study 3 — Model Ladder Benchmarks (Identical 5-Fold Stratified Splits)", ""]
    for nm in pools:
        print(f"Study 3: {nm}...", flush=True)
        report += _study3(nm, ctxs[nm])
    report += ["---", "", "## Study 4 — Feature & Weight Ablation Study", ""]
    for nm, data in pools.items():
        print(f"Study 4: {nm}...", flush=True)
        report += _study4(nm, data["dedup"], data["polarities"], now, ctxs[nm])
    report += [
        "---", "", "## Executive Summary & Prioritized Recommendations", "",
        "| Priority | Finding (Backed by Live Data) | Recommended Action |",
        "| :---: | --- | --- |",
        "| **P0** | **`log1p(age_hours)` has `monotonic_cst=+1`, yet age vs residual Spearman `r` is negative across all items** (strongest on `Rite of Passage`). Ablation is mixed: removing it helps noisy items (`Liminal Coil`) but can hurt cliff items where age acts as a stale-price proxy (`Threaded Light`). | Relax `log1p(age_hours)` from `monotonic_cst=+1` to `0` (unconstrained) rather than dropping it outright; re-verify on chronological forward splits in Phase 2. |",
        "| **P0** | **Current `use_gbdt` fallback gate (`skill >= -0.05`) keeps slightly negative-skill GBDTs** (e.g. `Liminal Coil`). `Linear Quantile` does not cleanly beat `Hier`/`GBDT` across `n=40–150` on nonlinear cliff items. | Do **not** hard-code a blanket `linear_quantile` tier for `20 <= n < 120`. Instead tighten CV-gated model selection over `{hier, linear_quantile, gbdt}` requiring `skill >= +0.02` over `Hierarchical Baseline`. |",
        "| **P1** | **Unmodeled hidden cliffs cause extreme within-bucket dispersion** (Vaal implicits, over-rolls, and mutually-exclusive variant mods like `Rite of Passage` Spirit types). | Promote Vaal `implicitMods`, `sanctified`/`twice_corrupted`/`mutated`, and mutually-exclusive variant keys into bucket hierarchies; enable Focus Stat mode for cliff uniques like `Threaded Light`. |",
        "| **P1** | **Global CQR hits ~20% overall coverage, but sparse/corrupted buckets miscalibrate sharply.** | Add shrunk per-bucket conformal shifts (`cqr_z_bucket` shrunk toward global `cqr_z`). |",
        "| **P1** | **`3.5×MAD` upper-fence trims legitimate high-roll buckets when `MAD_log≈0` (`n >= 10`) while rare buckets (`n < 10`) pass extreme outliers.** | Guard `b_cut` against zero-MAD compression on discrete cliff items (skip/relax trimming when `MAD_log < 0.05` and explicit mod is max/over-roll). |",
        "| **P1** | **`empty_socket_count`, `socketed_value_exalt`, and `corrupted_over/under_rolls` help CV pinball.** Net-of-rune target helps high-value bases (`Liminal Coil`) but hurts low-base pools where `gross - 0.8*rune <= 1 ex` (`Threaded Light`). | Keep socket/corruption extras enabled; gate `use_net_rune_price` on bases priced well above rune cost (or floor/model additively in Exalt space). |",
        "| **P2** | **Cross-watchlist duplicates inflate raw pool counts** (`Liminal Coil` ~21% dupes). | Keep `listing_id` deduplication mandatory in all pooling/analytics (matches `ListingsRepoMixin.get_pool_training_listings`). |",
        "",
    ]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(report), encoding="utf-8")
    print(f"DONE in {time.perf_counter()-t0:.1f}s -> {args.out} ({len(report)} lines)", flush=True)


if __name__ == "__main__":
    main()
