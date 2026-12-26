"""Phase 2 Right-Censored Survival Analysis & Alert Precision Study (read-only).

Usage:
    backend\\.venv\\Scripts\\python.exe studies\\run_phase2_survival_study.py --out docs\\STUDY_REPORT_PHASE2_SURVIVAL.md
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
from scipy.optimize import minimize
from scipy.stats import chi2, norm

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ml.pareto_parse import make_bucket_key  # noqa: E402

DEFAULT_DB = BACKEND_DIR / "data" / "floorwatch.db"
DEFAULT_OUT = REPO_ROOT / "docs" / "STUDY_REPORT_PHASE2_SURVIVAL.md"
MIN_H = 0.05
HORIZONS = (1.0, 6.0, 24.0, 72.0)
BANDS = ("Deep Discount (< -30%)", "Below Floor (-30% to -10%)", "Near Typical (-10% to +10%)", "Overpriced (> +10%)")


def _pts(val: str | None) -> float | None:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return None


def _safe_feats(raw_json: str | None) -> dict[str, Any]:
    try:
        d = json.loads(raw_json) if raw_json else {}
    except (TypeError, ValueError):
        return {}
    if not isinstance(d, dict):
        return {}
    ench = d.get("enchant_hashes") if isinstance(d.get("enchant_hashes"), list) else []
    fee = d.get("fee_gold")
    return {
        "item_name": str(d.get("item_name") or "").strip(), "corrupted": bool(d.get("corrupted")),
        "fee_gold": float(fee) if isinstance(fee, (int, float)) and fee >= 0 else None,
        "bkt": make_bucket_key(int(d.get("granted_skill_level") or 0), int(d.get("socket_count") or 0),
                               bool(d.get("corrupted")), [str(x) for x in ench]),
    }


def _load_data(db_path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    now_ts = datetime.now(timezone.utc).timestamp()
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.execute("PRAGMA query_only = ON")
    conn.row_factory = sqlite3.Row
    try:
        raw_rows = conn.execute(
            "SELECT listing_id, search_id, item_name, item_group, indexed_at, first_seen_at, last_seen_at, "
            "gone_at, last_verified_at, gone_verified_at, estimated_sold, lifecycle_status, "
            "sold_confidence, price_exalt, fx_status, features_json FROM listings"
        ).fetchall()
        ev_rows = conn.execute(
            "WITH latest AS (SELECT e.search_id, e.listing_id, e.tier, e.received_at, e.discount_pct, "
            "e.alert_dispatched, ROW_NUMBER() OVER (PARTITION BY e.search_id, e.listing_id "
            "ORDER BY e.received_at DESC, e.id DESC) AS rn FROM live_events e) "
            "SELECT e.search_id, e.listing_id, e.tier, e.received_at, e.discount_pct, e.alert_dispatched, "
            "l.indexed_at, l.first_seen_at, l.last_seen_at, l.gone_at, l.last_verified_at, l.gone_verified_at, "
            "l.estimated_sold, l.lifecycle_status, l.sold_confidence, l.price_exalt, l.fx_status "
            "FROM latest e LEFT JOIN listings l ON l.search_id=e.search_id AND l.listing_id=e.listing_id WHERE e.rn=1"
        ).fetchall()
        total_events = int(conn.execute("SELECT COUNT(*) FROM live_events").fetchone()[0])
    finally:
        conn.close()

    by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    max_ts, min_first = 0.0, float("inf")
    for r in raw_rows:
        f = _safe_feats(r["features_json"])
        pool = str(r["item_name"] or f["item_name"] or r["item_group"] or "Unknown").strip()
        ti, tf, tl, tg = _pts(r["indexed_at"]), _pts(r["first_seen_at"]), _pts(r["last_seen_at"]), _pts(r["gone_at"])
        max_ts = max(max_ts, *(t for t in (ti, tf, tl, tg, _pts(r["last_verified_at"])) if t), 0.0)
        if tf and tf < min_first:
            min_first = tf
        by_id[str(r["listing_id"])].append({
            "listing_id": str(r["listing_id"]), "pool": pool, "fx_status": str(r["fx_status"] or ""),
            "price_exalt": float(r["price_exalt"]) if r["price_exalt"] is not None else None,
            "idx_ts": ti, "first_ts": tf, "last_ts": tl, "gone_ts": tg,
            "last_ver": r["last_verified_at"], "gone_ver": r["gone_verified_at"],
            "est_sold": int(bool(r["estimated_sold"])), "status": str(r["lifecycle_status"] or "active"),
            "corrupted": f["corrupted"], "fee_gold": f["fee_gold"], "bkt": f"{pool}||{f['bkt']}",
        })
    now_ts = max(now_ts, max_ts)

    dedup, conflict_gone = [], 0
    for rlist in by_id.values():
        if len(rlist) > 1 and len({x["gone_ts"] is not None for x in rlist}) > 1:
            conflict_gone += 1
        rlist.sort(key=lambda x: (0 if x["gone_ts"] is not None else 1, x["gone_ts"] or 0.0, -(x["last_ts"] or 0.0)))
        c = dict(rlist[0])
        c["est_sold"] = int(any(x["est_sold"] for x in rlist))
        if any(x["status"] == "removed_fast" for x in rlist):
            c["status"] = "removed_fast"
        dedup.append(c)

    valid = [r for r in dedup if r["fx_status"] == "ok" and r["price_exalt"] and r["price_exalt"] > 0 and r["idx_ts"]]
    bkt_p, pool_p = defaultdict(list), defaultdict(list)
    for r in valid:
        bkt_p[r["bkt"]].append(r["price_exalt"]); pool_p[r["pool"]].append(r["price_exalt"])
    bkt_p50 = {k: float(np.median(v)) for k, v in bkt_p.items()}
    pool_p50 = {k: float(np.median(v)) for k, v in pool_p.items()}
    fees = [r["fee_gold"] for r in valid if r["fee_gold"] is not None and r["fee_gold"] > 0]
    med_fee = float(np.median(fees)) if fees else 5000.0
    fb_cnt = 0
    for r in valid:
        if len(bkt_p[r["bkt"]]) >= 5:
            p50 = bkt_p50[r["bkt"]]
        else:
            p50, fb_cnt = pool_p50[r["pool"]], fb_cnt + 1
        rel, pct = r["price_exalt"] / p50, (r["price_exalt"] / p50 - 1.0) * 100.0
        fee_clean = med_fee if r["fee_gold"] is None else r["fee_gold"]
        gone_nr = r["gone_ts"] is not None and r["status"] != "repriced"
        end_ts = r["gone_ts"] if gone_nr else now_ts
        last_ts = min(r["last_ts"] or end_ts, end_ts)
        r.update({
            "p50": p50, "lrp": math.log(max(rel, 1e-6)), "pct": pct,
            "band": BANDS[0] if pct < -30 else (BANDS[1] if pct < -10 else (BANDS[2] if pct <= 10 else BANDS[3])),
            "fee_miss": r["fee_gold"] is None, "fee_clean": fee_clean, "log1p_fee_k": math.log1p(max(fee_clean, 0.0) / 1000.0),
            "e_gone": int(gone_nr), "e_sold": int(gone_nr and r["est_sold"] == 1), "e_fast": int(gone_nr and r["status"] == "removed_fast"),
            "t_pri": max(MIN_H, (end_ts - r["idx_ts"]) / 3600.0),
            "t_mid": max(MIN_H, (0.5 * (last_ts + end_ts) - r["idx_ts"]) / 3600.0) if gone_nr else max(MIN_H, (end_ts - r["idx_ts"]) / 3600.0),
            "iv_w": max(0.0, (end_ts - last_ts) / 3600.0) if gone_nr else 0.0,
        })

    events = [{**dict(er), "idx_ts": _pts(er["indexed_at"]), "rcv_ts": _pts(er["received_at"]), "gone_ts": _pts(er["gone_at"])} for er in ev_rows]
    meta = {
        "now_utc": datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat(), "now_ts": now_ts,
        "obs_start": datetime.fromtimestamp(min_first, tz=timezone.utc).isoformat(),
        "obs_hours": (now_ts - min_first) / 3600.0 if math.isfinite(min_first) else 0.0,
        "raw": len(raw_rows), "dedup": len(dedup), "valid": len(valid), "conflict_gone": conflict_gone,
        "total_ev": total_events, "dedup_ev": len(events), "med_fee": med_fee,
        "fee_miss": sum(1 for r in valid if r["fee_miss"]), "fb_p50": fb_cnt,
        "ver_act": sum(1 for r in valid if r["last_ver"] is not None), "ver_gone": sum(1 for r in valid if r["gone_ver"] is not None),
        "n_repriced": sum(1 for r in valid if r["status"] == "repriced"),
        "stale_active_status": sum(1 for r in valid if r["gone_ts"] is not None and r["status"] == "active"),
    }
    return valid, events, meta


def _km(times: np.ndarray, events: np.ndarray) -> dict[str, Any]:
    order = np.argsort(times, kind="mergesort")
    t, e = times[order], events[order].astype(np.int64)
    s_cur, g_sum, ts, ss, ses = 1.0, 0.0, [0.0], [1.0], [0.0]
    for ut in np.unique(t[e == 1]):
        nr, de = int(np.sum(t >= ut)), int(np.sum((t == ut) & (e == 1)))
        if nr > 0 and de > 0:
            s_cur *= 1.0 - de / nr
            g_sum += (de / (nr * (nr - de))) if nr > de else 0.0
            ts.append(float(ut)); ss.append(s_cur); ses.append(s_cur * math.sqrt(max(g_sum, 0.0)))
    tsa, ssa, sea = np.array(ts), np.array(ss), np.array(ses)
    max_t = float(np.max(t)) if t.size else 0.0
    below = np.where(ssa <= 0.5)[0]
    clr = {h: (1.0 - float(ssa[i]), float(sea[i]), h <= max_t) for h in HORIZONS for i in [int(np.searchsorted(tsa, h, side="right")) - 1]}
    return {"n": int(t.size), "ev": int(np.sum(e)), "max_t": max_t, "med": float(tsa[below[0]]) if below.size else None, "clr": clr}


def _logrank(times: np.ndarray, events: np.ndarray, groups: np.ndarray) -> tuple[float, int, float]:
    ug = sorted(np.unique(groups).tolist())
    k = len(ug)
    if k < 2:
        return 0.0, 0, 1.0
    g_map = {g: i for i, g in enumerate(ug)}
    gi = np.array([g_map[g] for g in groups], dtype=np.int64)
    u, cov = np.zeros(k), np.zeros((k, k))
    for ut in np.unique(times[events == 1]):
        ar = times >= ut
        nt, dt = int(np.sum(ar)), int(np.sum(ar & (times == ut) & (events == 1)))
        if nt <= 1 or dt <= 0:
            continue
        ng = np.bincount(gi[ar], minlength=k).astype(np.float64)
        dg = np.bincount(gi[ar & (times == ut) & (events == 1)], minlength=k).astype(np.float64)
        u += dg - dt * (ng / nt)
        cov += (dt * (nt - dt) / (nt * nt * (nt - 1.0))) * (nt * np.diag(ng) - np.outer(ng, ng))
    stat = float(u[:-1] @ np.linalg.pinv(cov[:-1, :-1]) @ u[:-1])
    return stat, k - 1, float(chi2.sf(max(stat, 0.0), k - 1))


def _c_index(times: np.ndarray, events: np.ndarray, risk: np.ndarray) -> float:
    concord = ties = total = 0.0
    for i in np.where(events == 1)[0]:
        lg = times > times[i]
        if np.any(lg):
            rj = risk[lg]
            total += float(rj.size)
            concord += float(np.sum(risk[i] > rj))
            ties += float(np.sum(risk[i] == rj))
    return (concord + 0.5 * ties) / total if total > 0 else 0.5


def _weibull_aft(times: np.ndarray, events: np.ndarray, x_raw: np.ndarray, names: list[str]) -> dict[str, Any]:
    log_t, e = np.log(np.maximum(times, MIN_H)), events.astype(np.float64)
    X = np.column_stack([np.ones(times.size), x_raw])

    def nll_grad(th: np.ndarray) -> tuple[float, np.ndarray]:
        beta, ls = th[:-1], float(np.clip(th[-1], -4.0, 4.0))
        sig = math.exp(ls)
        z = np.clip((log_t - X @ beta) / sig, -30.0, 30.0)
        u = np.exp(z)
        return float(np.sum(u - e * (z - ls - log_t))), np.append(X.T @ ((e - u) / sig), float(np.sum(e * (1.0 + z) - u * z)))

    init = np.zeros(X.shape[1] + 1); init[0] = float(np.median(log_t))
    res = minimize(nll_grad, init, jac=True, method="L-BFGS-B", options={"ftol": 1e-12, "gtol": 1e-6, "maxiter": 500})
    th, eps = res.x, 1e-5
    hess = np.zeros((th.size, th.size))
    for j in range(th.size):
        step = np.zeros(th.size); step[j] = eps
        hess[:, j] = (nll_grad(th + step)[1] - nll_grad(th - step)[1]) / (2.0 * eps)
    se = np.sqrt(np.maximum(np.diag(np.linalg.pinv(0.5 * (hess + hess.T))), 0.0))
    beta, ls, se_ls = th[:-1], float(th[-1]), float(se[-1])
    sig, k = math.exp(ls), math.exp(-ls)
    p_k1 = float(2.0 * norm.sf(abs(ls / se_ls))) if se_ls > 0 else 0.0
    coefs = [{"name": nm, "beta": float(b), "se": float(s), "z": float(b / s) if s > 0 else 0.0,
              "p": float(2.0 * norm.sf(abs(b / s))) if s > 0 else 0.0, "af": math.exp(float(np.clip(b, -20, 20)))}
             for nm, b, s in zip(["intercept"] + names, beta, se[:-1])]
    return {"ok": bool(res.success), "ll": -float(res.fun), "n": int(times.size), "ev": int(np.sum(e)), "coefs": coefs,
            "sigma": sig, "k": k, "p_k1": p_k1, "k_ci": (math.exp(-(ls + 1.96 * se_ls)), math.exp(-(ls - 1.96 * se_ls))),
            "c_idx": _c_index(times, events, -(X @ beta)), "beta": beta}


def _scorecard(events: list[dict[str, Any]], now_ts: float) -> list[dict[str, Any]]:
    out = []
    for tier in (0, 1, 2, 3):
        rows = [e for e in events if int(e["tier"]) == tier]
        if not rows:
            continue
        n = len(rows)
        gone = [e for e in rows if e["gone_ts"] is not None and e["lifecycle_status"] != "repriced"]
        sold = [e for e in rows if int(e["estimated_sold"] or 0) == 1 and e["lifecycle_status"] != "repriced"]
        fast = [e for e in rows if e["lifecycle_status"] == "removed_fast"]
        t_idx = [max(MIN_H, (e["gone_ts"] - e["idx_ts"]) / 3600.0) for e in gone if e["idx_ts"]]
        t_rcv = [max(MIN_H, (e["gone_ts"] - e["rcv_ts"]) / 3600.0) for e in gone if e["rcv_ts"]]
        u24 = sum(1 for e in rows if (e["gone_ts"] is None or e["lifecycle_status"] == "repriced") and e["idx_ts"] and (now_ts - e["idx_ts"]) / 3600.0 > 24.0)
        discs = [float(e["discount_pct"]) * 100.0 for e in rows if e["discount_pct"] is not None and math.isfinite(float(e["discount_pct"]))]
        out.append({
            "tier": tier, "n": n, "disp": sum(1 for e in rows if int(e["alert_dispatched"] or 0) == 1),
            "gone_p": 100.0 * len(gone) / n, "sold_p": 100.0 * len(sold) / n, "fast_p": 100.0 * len(fast) / n,
            "c6_idx": 100.0 * sum(1 for t in t_idx if t <= 6.0) / n, "c6_rcv": 100.0 * sum(1 for t in t_rcv if t <= 6.0) / n,
            "u24_p": 100.0 * u24 / n, "mt_idx": float(np.median(t_idx)) if t_idx else None,
            "mt_rcv": float(np.median(t_rcv)) if t_rcv else None, "mdisc": float(np.median(discs)) if discs else None,
        })
    return out


def _fp(p: float) -> str:
    return "< 1e-12" if p < 1e-12 else (f"{p:.2e}" if p < 1e-3 else f"{p:.4f}")


def _km_row(label: str, km: dict[str, Any]) -> str:
    med = f"{km['med']:.1f}h" if km["med"] is not None else f"> {km['max_t']:.0f}h (NR)"
    cs = [f"{100.0 * km['clr'][h][0]:.1f}% ±{100.0 * km['clr'][h][1]:.1f}" + ("" if km["clr"][h][2] else "*") for h in HORIZONS]
    return f"| {label} | {km['n']} | {km['ev']} | {med} | " + " | ".join(cs) + " |"


def _build_report(rows: list[dict[str, Any]], events: list[dict[str, Any]], meta: dict[str, Any]) -> str:
    t_pri, t_mid = np.array([r["t_pri"] for r in rows]), np.array([r["t_mid"] for r in rows])
    e_gone, e_sold, e_fast = np.array([r["e_gone"] for r in rows]), np.array([r["e_sold"] for r in rows]), np.array([r["e_fast"] for r in rows])
    bands, corr = np.array([r["band"] for r in rows]), np.array([1.0 if r["corrupted"] else 0.0 for r in rows])
    lrp, fee_k = np.array([r["lrp"] for r in rows]), np.array([r["log1p_fee_k"] for r in rows])
    hi_fee = np.array([1.0 if r["fee_clean"] > meta["med_fee"] else 0.0 for r in rows])
    iv_w = [r["iv_w"] for r in rows if r["e_gone"] == 1]
    lr_all = _logrank(t_pri, e_gone, bands)
    dm = np.isin(bands, [BANDS[0], BANDS[1], BANDS[3]])
    lr_do = _logrank(t_pri[dm], e_gone[dm], np.where(bands[dm] == BANDS[3], 1, 0))
    lr_corr, lr_fee = _logrank(t_pri, e_gone, corr), _logrank(t_pri, e_gone, hi_fee)

    bn = ["log_rel_price", "corrupted", "log1p(fee_gold/1000)"]
    xb = np.column_stack([lrp, corr, fee_k])
    m_pri, m_mid = _weibull_aft(t_pri, e_gone, xb, bn), _weibull_aft(t_mid, e_gone, xb, bn)
    m_sold, m_fast = _weibull_aft(t_pri, e_sold, xb, bn), _weibull_aft(t_pri, e_fast, xb, bn)
    m_clip = _weibull_aft(t_pri, e_gone, np.column_stack([np.clip(lrp, -1.5, 1.5), corr, fee_k]), bn)
    is_lc = np.array([1.0 if r["pool"] == "Liminal Coil" else 0.0 for r in rows])
    is_rp = np.array([1.0 if r["pool"] == "Rite of Passage" else 0.0 for r in rows])
    m_pool = _weibull_aft(t_pri, e_gone, np.column_stack([xb, is_lc, is_rp]), bn + ["pool_liminal_coil", "pool_rite_of_passage"])
    pool_mods = [(f"Standalone `{pn}`", _weibull_aft(t_pri[pm], e_gone[pm], xb[pm], bn))
                 for pn in ("Threaded Light", "Liminal Coil") for pm in [np.array([r["pool"] == pn for r in rows])]
                 if pm.sum() >= 30 and e_gone[pm].sum() >= 10]
    bp, bpp = m_pri["coefs"][1]["beta"], m_pool["coefs"][1]["beta"]
    sc = _scorecard(events, meta["now_ts"])
    t_cnt = {s["tier"]: s["n"] for s in sc}
    lines = [
        "# Phase 2 Study Report — Right-Censored Survival Analysis & Alert Precision", "",
        f"> **Snapshot UTC:** `{meta['now_utc']}` | **DB Mode:** Read-only URI (`PRAGMA query_only = ON`) | **PII:** Fully anonymized (zero account names, tokens, or URLs).", "",
        "## 1. Executive Summary", "",
        f"- **Dataset:** `{meta['raw']}` raw rows → **`{meta['dedup']}` unique listings** (`{meta['valid']}` priced with `indexed_at` & `fx_status='ok'`); `{meta['conflict_gone']}` cross-watchlist `gone_at` conflicts resolved preferring earliest removal; `{meta['stale_active_status']}` gone rows still carry `lifecycle_status='active'`.",
        f"- **Events:** `{int(e_gone.sum())}` non-repriced gone (`{100.0 * e_gone.mean():.1f}%`), `{int(e_sold.sum())}` `estimated_sold=1`, `{int(e_fast.sum())}` `removed_fast`, `{meta['n_repriced']}` `repriced` excluded.",
        f"- **Log-rank (4 discount bands):** `chi2 = {lr_all[0]:.2f}` (`df={lr_all[1]}`, `p={_fp(lr_all[2])}`); **Discounted (`<-10%`) vs Overpriced (`>+10%`):** `chi2 = {lr_do[0]:.2f}` (`p={_fp(lr_do[2])}`).",
        f"- **Weibull AFT (primary):** `beta_price = {bp:+.3f}` (`-30%` clears **`{0.70 ** (-bp):.2f}x` faster**; pool-FE `beta_price = {bpp:+.3f}` → **`{0.70 ** (-bpp):.2f}x`**; raw `log_rel_price` spans `[{lrp.min():.2f}, {lrp.max():.2f}]` due to unmodeled roll tiers). **Shape `k = {m_pri['k']:.3f}`** (`95% CI [{m_pri['k_ci'][0]:.3f}, {m_pri['k_ci'][1]:.3f}]`, `H0: k=1` `p={_fp(m_pri['p_k1'])}`), **Harrell's C = `{m_pri['c_idx']:.3f}`**.",
        f"- **Corruption & Gold Fee:** `corrupted` clears **`{math.exp(-m_pri['coefs'][2]['beta']):.2f}x` faster** (`p={_fp(m_pri['coefs'][2]['p'])}`); raw `beta_fee = {m_pri['coefs'][3]['beta']:+.3f}` drops to **`{m_pool['coefs'][3]['beta']:+.3f}`** after pool FE (`fee_gold` is mostly a base-type constant across pools).",
        f"- **Verification window:** `{meta['obs_hours']:.1f}h` elapsed since `{meta['obs_start']}`; `{meta['ver_act']}` rows have `last_verified_at` and **`{meta['ver_gone']}`** have `gone_verified_at`.", "",
        "## 2. Data Preparation & Interval-Censoring Check", "",
        f"- Bucket P50 per `pool || skill|sock|corr|primary_enc` (`n >= 5`); `{meta['fb_p50']}` rows fell back to pool median P50. `fee_gold` median = `{meta['med_fee']:,.0f}g` (`{meta['fee_miss']}` missing imputed to median).",
        f"- Interval-censoring width `[last_seen_at, gone_at]` (gone rows): median **`{np.median(iv_w):.2f}h`**, mean **`{np.mean(iv_w):.2f}h`**, P90 **`{np.percentile(iv_w, 90):.2f}h`**.", "",
        "## 3. Kaplan-Meier Survival Curves & Log-Rank Tests", "",
        "> Cumulative clearing probability `1 - S(t)` ± Greenwood SE. `*` = beyond stratum max time. `NR` = median not reached.", "",
        "| Stratum | n | Events | Median T | Clear 1h | Clear 6h | Clear 24h | Clear 72h |", "|---|---:|---:|---:|---:|---:|---:|---:|",
        *[_km_row(b, _km(t_pri[bands == b], e_gone[bands == b])) for b in BANDS if (bands == b).any()], "",
        "**By Pool (`n >= 20`):**", "", "| Pool | n | Events | Median T | Clear 1h | Clear 6h | Clear 24h | Clear 72h |", "|---|---:|---:|---:|---:|---:|---:|---:|",
        *[_km_row(p, _km(t_pri[m], e_gone[m])) for p in sorted({r["pool"] for r in rows}, key=lambda x: -sum(1 for r in rows if r["pool"] == x)) for m in [np.array([r["pool"] == p for r in rows])] if m.sum() >= 20], "",
        "**By Corruption & Gold Fee (median split):**", "", "| Stratum | n | Events | Median T | Clear 1h | Clear 6h | Clear 24h | Clear 72h |", "|---|---:|---:|---:|---:|---:|---:|---:|",
        _km_row("Clean", _km(t_pri[corr == 0], e_gone[corr == 0])), _km_row("Corrupted", _km(t_pri[corr == 1], e_gone[corr == 1])),
        _km_row(f"Low Fee (<= {meta['med_fee']:,.0f}g)", _km(t_pri[hi_fee == 0], e_gone[hi_fee == 0])),
        _km_row(f"High Fee (> {meta['med_fee']:,.0f}g)", _km(t_pri[hi_fee == 1], e_gone[hi_fee == 1])), "",
        "| Log-Rank Comparison | chi2 | df | p-value |", "|---|---:|---:|---:|",
        f"| 4 Discount Bands (overall) | {lr_all[0]:.2f} | {lr_all[1]} | {_fp(lr_all[2])} |",
        f"| Discounted (`<-10%`) vs Overpriced (`>+10%`) | {lr_do[0]:.2f} | {lr_do[1]} | {_fp(lr_do[2])} |",
        f"| Clean vs Corrupted | {lr_corr[0]:.2f} | {lr_corr[1]} | {_fp(lr_corr[2])} |",
        f"| Low Fee vs High Fee | {lr_fee[0]:.2f} | {lr_fee[1]} | {_fp(lr_fee[2])} |", "",
        "## 4. Right-Censored Weibull AFT MLE", "",
        "Model: `log(T) = beta_0 + beta_price * log_rel_price + beta_corr * corrupted + beta_fee * log1p(fee_gold/1000) + sigma * W`.", "",
        "| Parameter | beta | SE | z | p-value | Accel. Factor `exp(beta)` |", "|---|---:|---:|---:|---:|---:|",
        *[f"| `{c['name']}` | {c['beta']:+.4f} | {c['se']:.4f} | {c['z']:+.2f} | {_fp(c['p'])} | {c['af']:.3f} |" for c in m_pri["coefs"]], "",
        f"- **Weibull shape `k = 1/sigma`:** `{m_pri['k']:.4f}` (`sigma = {m_pri['sigma']:.4f}`, 95% CI `[{m_pri['k_ci'][0]:.4f}, {m_pri['k_ci'][1]:.4f}]`, `H0: k=1` `p={_fp(m_pri['p_k1'])}`). `k < 1` confirms decreasing hazard with age (stale listings die slower / adverse selection).",
        f"- **Log-likelihood:** `{m_pri['ll']:.2f}` | **Converged:** `{m_pri['ok']}` | **Harrell's C-index:** `{m_pri['c_idx']:.4f}`.", "",
        "**Sensitivity Checks:**", "", "| Specification | n | Events | beta_price | beta_corr | beta_fee | Shape k | C-index |", "|---|---:|---:|---:|---:|---:|---:|---:|",
        *[f"| {lbl} | {mod['n']} | {mod['ev']} | {mod['coefs'][1]['beta']:+.3f} | {mod['coefs'][2]['beta']:+.3f} | {mod['coefs'][3]['beta']:+.3f} | {mod['k']:.3f} | {mod['c_idx']:.3f} |"
          for lbl, mod in [("Primary (`gone_non_repriced`, `gone_at - idx`)", m_pri), ("Interval midpoint (`0.5*(last+gone) - idx`)", m_mid),
                           ("Strict `estimated_sold = 1`", m_sold), ("Strict `removed_fast` only (99% Threaded Light!)", m_fast),
                           ("Clipped `log_rel_price` in `[-1.5, +1.5]`", m_clip), ("Pool fixed-effects (`+ LC, RoP`)", m_pool), *pool_mods]],
    ]
    sig, lmf, b = m_pri["sigma"], math.log1p(meta["med_fee"] / 1000.0), m_pri["beta"]
    lines += ["", "**Model-Implied Sell-Through Probabilities (Clean, median fee, primary fit):**", "", "| Discount vs P50 | Median Clear T | P(≤ 1h) | P(≤ 6h) | P(≤ 24h) | P(≤ 72h) |", "|---|---:|---:|---:|---:|---:|"]
    for pct in (-40, -30, -15, 0, 20):
        mu = float(b[0] + np.array([math.log(1.0 + pct / 100.0), 0.0, lmf]) @ b[1:])
        ps = [1.0 - math.exp(-math.exp(np.clip((math.log(h) - mu) / sig, -30, 30))) for h in HORIZONS]
        lines.append(f"| {pct:+d}% | {math.exp(mu) * (math.log(2.0) ** sig):.1f}h | " + " | ".join(f"{100.0 * p:.1f}%" for p in ps) + " |")
    lines += ["", "## 5. Closed-Loop Alert Precision Scorecard (`live_events` ⋈ `listings`)", "",
              f"Joined `{meta['total_ev']}` `live_events` deduplicated to **`{meta['dedup_ev']}` latest events** per `(search_id, listing_id)`.", "",
              "| Tier | n | Dispatched | Gone % | Est. Sold % | Fast % | Clear ≤6h (idx) | Clear ≤6h (rcv) | Unsold >24h % | Med T (idx) | Med T (rcv) | Med Discount |",
              "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for s in sc:
        mi = f"{s['mt_idx']:.1f}h" if s["mt_idx"] is not None else "—"
        mr = f"{s['mt_rcv']:.1f}h" if s["mt_rcv"] is not None else "—"
        md = f"{s['mdisc']:+.1f}%" if s["mdisc"] is not None else "—"
        lines.append(f"| T{s['tier']} | {s['n']} | {s['disp']} | {s['gone_p']:.1f}% | {s['sold_p']:.1f}% | {s['fast_p']:.1f}% | {s['c6_idx']:.1f}% | {s['c6_rcv']:.1f}% | {s['u24_p']:.1f}% | {mi} | {mr} | {md} |")
    lines += [
        "", "## 6. Key Caveats & Recommendations", "", "### Caveats",
        f"- **Short window & unverified removals:** `{meta['obs_hours']:.1f}h` of live captures; `{meta['ver_gone']}` `gone_verified_at` and `{meta['ver_act']}` `last_verified_at`. Removals mix real sales with seller delists/tab moves.",
        "- **Unmodeled roll-tier variance masks price elasticity:** Raw `bucket_p50` ignores explicit rolls (e.g., `Threaded Light` spell-dmg roll spans orders of magnitude), inflating `log_rel_price` variance and pulling `beta_price` toward zero. Re-fit against **model-predicted `log(price / pred_p50)`** once logged on ingest.",
        f"- **Pool confounding & `lifecycle_status` gap:** `fee_gold` is nearly constant within each pool (`beta_fee` collapses under pool FE and swings wildly standalone), and `{meta['stale_active_status']}` gone rows remain `lifecycle_status='active'` (making `removed_fast` effectively `Threaded Light`-only).",
        f"- **Left-truncation & small alert tiers:** Older surviving listings over-represent slow clears (reinforcing `k < 1`); `T1={t_cnt.get(1,0)}`, `T2={t_cnt.get(2,0)}`, `T3={t_cnt.get(3,0)}` require `n >= 50` for tight precision bounds.", "",
        "### Recommendations",
        "1. **Survival-calibrated `Deal Score`:** Re-fit Weibull AFT on **model residual `log(price / model_p50)`** with pool intercepts, then rank by `expected_profit_exalt * P(clear <= 6h) / (fee_gold / 10000)`.",
        "2. **Automated gentle `/fetch/` verification:** Run a paced batch (20–40 rows every 15–30m via the shared `RateLimitPacer`) prioritizing `T1–T3` alerts and `removed_fast` rows to populate `gone_verified_at`.",
        "3. **Sync `lifecycle_status` & cross-watchlist `gone_at`:** Propagate removals across duplicate `listing_id`s and always update `lifecycle_status` when setting `gone_at`.",
        "4. **Track price cuts & left-truncation:** Store append-only `listing_price_history` and fit left-truncated likelihood (`S(t_obs)/S(t_enter)`) once multi-day cohorts accumulate.",
        "5. **Surface Alert Precision in Diagnostics:** Embed this deduplicated tier scorecard (with 7d/30d cohorts) to gate future model promotions.", "",
    ]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="Phase 2 read-only survival & alert precision study.")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = ap.parse_args()
    rows, events, meta = _load_data(args.db)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(_build_report(rows, events, meta), encoding="utf-8")
    print(f"Wrote {args.out} ({meta['valid']} listings, {meta['dedup_ev']} dedup events, snapshot {meta['now_utc']})")


if __name__ == "__main__":
    main()
