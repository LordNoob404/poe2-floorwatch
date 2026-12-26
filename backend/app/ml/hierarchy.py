"""Hierarchical empirical-Bayes shrinkage, MAD fencing, and artifact paths."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import numpy as np

from app.ml.pareto_parse import canonical_enchant_key, make_bucket_key

_HIER_SHRINK_M = 5.0
_HIER_SHRINK_M_Q50 = 5.0
_HIER_SHRINK_M_Q20 = 8.0
_HIER_SHRINK_M_SIGMA = 10.0
_MIN_SIGMA = 0.03
_SAFE_SHORT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def weighted_quantile(
    values: np.ndarray | list[float],
    weights: np.ndarray | list[float] | None,
    q: float,
) -> float:
    """Compute weighted quantile in [0, 1]; falls back to unweighted on empty/zero weights."""
    vals = np.asarray(values, dtype=np.float64).ravel()
    if vals.size == 0:
        return 0.0
    qf = min(1.0, max(0.0, float(q)))
    if weights is None:
        return float(np.quantile(vals, qf))
    ws = np.asarray(weights, dtype=np.float64).ravel()
    if ws.size != vals.size:
        return float(np.quantile(vals, qf))
    valid = np.isfinite(vals) & np.isfinite(ws) & (ws > 0.0)
    if not np.any(valid):
        finite_vals = vals[np.isfinite(vals)]
        return float(np.quantile(finite_vals, qf)) if finite_vals.size else 0.0
    v_f = vals[valid]
    w_f = ws[valid]
    total_w = float(np.sum(w_f))
    if total_w <= 0.0:
        return float(np.quantile(v_f, qf))
    order = np.argsort(v_f, kind="mergesort")
    v_s = v_f[order]
    w_s = w_f[order]
    cdf = (np.cumsum(w_s) - 0.5 * w_s) / total_w
    return float(np.interp(qf, cdf, v_s))


def weighted_median(
    values: np.ndarray | list[float],
    weights: np.ndarray | list[float] | None,
) -> float:
    """Compute weighted median; falls back to unweighted on empty/zero weights."""
    return weighted_quantile(values, weights, 0.5)


def weighted_pinball_loss(
    y_true: np.ndarray,
    y_pred: np.ndarray,
    weights: np.ndarray | None = None,
    quantile: float = 0.20,
) -> float:
    """Compute (optionally sample-weighted) pinball loss."""
    yt = np.asarray(y_true, dtype=np.float64).ravel()
    yp = np.asarray(y_pred, dtype=np.float64).ravel()
    if yt.size == 0 or yp.size == 0:
        return 0.0
    diff = yt - yp
    losses = np.where(diff >= 0.0, quantile * diff, (quantile - 1.0) * diff)
    if weights is None:
        return float(np.mean(losses))
    ws = np.asarray(weights, dtype=np.float64).ravel()
    if ws.size != losses.size:
        return float(np.mean(losses))
    valid = np.isfinite(losses) & np.isfinite(ws) & (ws > 0.0)
    if not np.any(valid):
        finite_losses = losses[np.isfinite(losses)]
        return float(np.mean(finite_losses)) if finite_losses.size else 0.0
    w_v = ws[valid]
    w_sum = float(np.sum(w_v))
    if w_sum <= 0.0:
        return float(np.mean(losses[valid]))
    return float(np.sum(w_v * losses[valid]) / w_sum)


def weighted_mad_sigma(
    abs_residuals: np.ndarray,
    weights: np.ndarray | None = None,
) -> float:
    """Compute weighted MAD sigma (`1.4826 * weighted_median(|r|)`), floored at `_MIN_SIGMA`."""
    arr = np.asarray(abs_residuals, dtype=np.float64).ravel()
    if arr.size == 0:
        return _MIN_SIGMA
    return max(_MIN_SIGMA, 1.4826 * weighted_median(arr, weights))


def model_artifact_path(models_dir: Path, search_id: str) -> Path:
    """Return a Windows-MAX_PATH-safe pickle artifact path for `search_id`."""
    if _SAFE_SHORT_ID_RE.match(search_id):
        return models_dir / f"{search_id}.pkl"
    digest = hashlib.sha256(search_id.encode("utf-8")).hexdigest()[:24]
    return models_dir / f"wl_{digest}.pkl"


def _bucket_hierarchy(
    skill: int,
    sock: int,
    corr: bool,
    primary_enc: str,
    vaal_regime: str = "clean",
    variant_tag: str | None = None,
) -> list[str]:
    """Return structural bucket hierarchy from most specific to `__global__`."""
    exact = f"skill{int(skill)}|sock{int(sock)}|corr{int(bool(corr))}|enc:{primary_enc}"
    base_chain = [
        exact,
        f"skill{int(skill)}|sock{int(sock)}|corr*|enc:{primary_enc}",
        f"skill{int(skill)}|sock{int(sock)}|corr*|enc:*",
        f"skill{int(skill)}|sock*",
        "__global__",
    ]
    chain = [f"{exact}|vaal:{vaal_regime}", *base_chain] if corr else base_chain
    if variant_tag:
        return [f"{chain[0]}|var:{variant_tag}", *chain]
    return chain


def estimate_pool_shrinkage(
    hier_lists: list[list[str]],
    y: np.ndarray,
) -> tuple[float, float, float]:
    """Henderson Method 3 unbalanced one-way random-effects ANOVA shrinkage `(m_q50, m_q20, m_sigma)`."""
    defaults = (_HIER_SHRINK_M_Q50, _HIER_SHRINK_M_Q20, _HIER_SHRINK_M_SIGMA)
    y_arr = np.asarray(y, dtype=np.float64).ravel()
    if not hier_lists or len(hier_lists) != y_arr.size:
        return defaults
    by_leaf: dict[str, list[float]] = {}
    for chain, val in zip(hier_lists, y_arr):
        if chain and np.isfinite(val):
            by_leaf.setdefault(chain[0], []).append(float(val))
    groups = [np.asarray(vs, dtype=np.float64) for vs in by_leaf.values() if len(vs) >= 3]
    k = len(groups)
    ns = np.asarray([g.size for g in groups], dtype=np.float64)
    n_tot = float(np.sum(ns))
    if k < 3 or n_tot <= k:
        return defaults
    means = np.asarray([float(np.mean(g)) for g in groups], dtype=np.float64)
    grand_mean = float(np.sum(ns * means) / n_tot)
    ssb = float(np.sum(ns * (means - grand_mean) ** 2))
    sse = float(sum(float(np.sum((g - gm) ** 2)) for g, gm in zip(groups, means)))
    msb = ssb / (k - 1)
    sigma2 = max(sse / (n_tot - k), 1e-6)
    n0 = (n_tot - float(np.sum(ns * ns)) / n_tot) / (k - 1)
    tau2 = (msb - sigma2) / n0 if n0 > 0.0 else 0.0
    if tau2 <= 1e-6:
        return defaults
    m_hat = float(np.clip(sigma2 / tau2, 0.3, 10.0))
    return (
        float(np.clip(1.57 * m_hat, 0.8, 6.0)),
        float(np.clip(2.04 * m_hat, 1.2, 8.0)),
        float(np.clip(3.0 * m_hat, 3.0, 12.0)),
    )


def _kish_n_eff(w_arr: np.ndarray) -> float:
    """Compute Kish effective sample size (sum(w)^2 / sum(w^2)) for positive finite weights."""
    valid = np.isfinite(w_arr) & (w_arr > 0.0)
    if not np.any(valid):
        return float(w_arr.size)
    wv = w_arr[valid]
    w_sum = float(np.sum(wv))
    w_sq_sum = float(np.sum(wv * wv))
    if w_sum <= 0.0 or w_sq_sum <= 0.0:
        return float(wv.size)
    return (w_sum * w_sum) / w_sq_sum


def _fit_hierarchical_baselines(
    hier_lists: list[list[str]],
    y: np.ndarray,
    m: float | None = None,
    m_q20: float | None = None,
    m_q50: float | None = None,
    sample_weights: np.ndarray | None = None,
) -> tuple[float, float, dict[str, float], dict[str, float]]:
    """Empirical-Bayes hierarchical shrinkage of q20/q50 log-price baselines."""
    if m is None and m_q20 is None and m_q50 is None:
        eff_m_q50, eff_m_q20, _ = estimate_pool_shrinkage(hier_lists, y)
    else:
        eff_m_q20 = float(m_q20) if m_q20 is not None else (float(m) if m is not None else _HIER_SHRINK_M_Q20)
        eff_m_q50 = float(m_q50) if m_q50 is not None else (float(m) if m is not None else _HIER_SHRINK_M_Q50)

    sw_arr: np.ndarray | None = None
    if sample_weights is not None:
        cand = np.asarray(sample_weights, dtype=np.float64).ravel()
        if cand.size == y.size:
            sw_arr = cand

    if sw_arr is not None:
        global_q20 = weighted_quantile(y, sw_arr, 0.20)
        global_q50 = weighted_quantile(y, sw_arr, 0.50)
    else:
        global_q20 = float(np.quantile(y, 0.20))
        global_q50 = float(np.quantile(y, 0.50))

    max_depth = max((len(ch) for ch in hier_lists), default=1)
    grouped_by_level: dict[int, dict[str, list[tuple[float, float]]]] = {d: {} for d in range(max_depth)}
    parent_map: dict[str, str] = {}

    for idx, (chain, val) in enumerate(zip(hier_lists, y)):
        fval = float(val)
        fw = float(sw_arr[idx]) if sw_arr is not None else 1.0
        clen = len(chain)
        for lvl, node in enumerate(chain):
            depth_from_root = clen - 1 - lvl
            grouped_by_level.setdefault(depth_from_root, {}).setdefault(node, []).append((fval, fw))
            if lvl + 1 < clen:
                parent_map[node] = chain[lvl + 1]

    hier_q20: dict[str, float] = {"__global__": global_q20}
    hier_q50: dict[str, float] = {"__global__": global_q50}

    for depth_from_root in range(1, max_depth):
        for node, pairs in grouped_by_level.get(depth_from_root, {}).items():
            parent = parent_map.get(node, "__global__")
            parent_20 = hier_q20.get(parent, global_q20)
            parent_50 = hier_q50.get(parent, global_q50)
            arr = np.asarray([p[0] for p in pairs], dtype=np.float64)
            if sw_arr is not None:
                w_arr = np.asarray([p[1] for p in pairs], dtype=np.float64)
                n_eff = _kish_n_eff(w_arr)
                nq20 = weighted_quantile(arr, w_arr, 0.20)
                nq50 = weighted_quantile(arr, w_arr, 0.50)
                s = max(0.25, weighted_mad_sigma(np.abs(arr - nq50), w_arr))
            else:
                n_eff = float(len(pairs))
                nq20 = float(np.quantile(arr, 0.20))
                nq50 = float(np.quantile(arr, 0.50))
                s = max(0.25, 1.4826 * float(np.median(np.abs(arr - nq50))))
            if m is None:
                z20 = abs(nq20 - parent_20) / s
                z50 = abs(nq50 - parent_50) / s
                m20_eff = max(0.5, eff_m_q20 / (1.0 + z20 * z20)) if (n_eff >= 5.0 or (n_eff >= 3.0 and z20 > 2.0)) else eff_m_q20
                m50_eff = max(0.5, eff_m_q50 / (1.0 + z50 * z50)) if (n_eff >= 5.0 or (n_eff >= 3.0 and z50 > 2.0)) else eff_m_q50
            else:
                m20_eff, m50_eff = eff_m_q20, eff_m_q50
            w20 = n_eff / (n_eff + m20_eff)
            w50 = n_eff / (n_eff + m50_eff)
            hier_q20[node] = w20 * nq20 + (1.0 - w20) * parent_20
            hier_q50[node] = w50 * nq50 + (1.0 - w50) * parent_50

    return global_q20, global_q50, hier_q20, hier_q50


def _fit_hierarchical_sigmas(
    hier_lists: list[list[str]],
    abs_residuals: np.ndarray,
    global_oof_sigma: float,
    m: float | None = None,
    sample_weights: np.ndarray | None = None,
) -> dict[str, float]:
    """Empirical-Bayes hierarchical shrinkage of per-bucket robust MAD OOF sigma."""
    eff_m = float(m) if m is not None else _HIER_SHRINK_M_SIGMA
    sw_arr: np.ndarray | None = None
    if sample_weights is not None:
        cand = np.asarray(sample_weights, dtype=np.float64).ravel()
        if cand.size == abs_residuals.size:
            sw_arr = cand

    max_depth = max((len(ch) for ch in hier_lists), default=1)
    grouped_by_level: dict[int, dict[str, list[tuple[float, float]]]] = {d: {} for d in range(max_depth)}
    parent_map: dict[str, str] = {}

    for idx, (chain, r) in enumerate(zip(hier_lists, abs_residuals)):
        fr = float(r)
        fw = float(sw_arr[idx]) if sw_arr is not None else 1.0
        clen = len(chain)
        for lvl, node in enumerate(chain):
            depth_from_root = clen - 1 - lvl
            grouped_by_level.setdefault(depth_from_root, {}).setdefault(node, []).append((fr, fw))
            if lvl + 1 < clen:
                parent_map[node] = chain[lvl + 1]

    hier_sigma: dict[str, float] = {"__global__": max(_MIN_SIGMA, global_oof_sigma)}
    for depth_from_root in range(1, max_depth):
        for node, pairs in grouped_by_level.get(depth_from_root, {}).items():
            parent = parent_map.get(node, "__global__")
            p_sigma = hier_sigma.get(parent, global_oof_sigma)
            arr = np.asarray([p[0] for p in pairs], dtype=np.float64)
            if sw_arr is not None:
                w_arr = np.asarray([p[1] for p in pairs], dtype=np.float64)
                n_eff = _kish_n_eff(w_arr)
                node_sigma = weighted_mad_sigma(arr, w_arr)
            else:
                n_eff = float(len(pairs))
                node_sigma = max(_MIN_SIGMA, 1.4826 * float(np.median(arr)))
            w = n_eff / (n_eff + eff_m)
            hier_sigma[node] = max(_MIN_SIGMA, w * node_sigma + (1.0 - w) * p_sigma)
    return hier_sigma


def _lookup_hierarchical(
    chain: list[str],
    hier_map: dict[str, float],
    fallback: float,
) -> float:
    for node in chain:
        val = hier_map.get(node)
        if val is not None:
            return float(val)
    return float(fallback)


def _lookup_baselines(
    hier_lists: list[list[str]],
    global_q20: float,
    global_q50: float,
    hier_q20: dict[str, float],
    hier_q50: dict[str, float],
) -> tuple[np.ndarray, np.ndarray]:
    b20 = np.asarray([_lookup_hierarchical(ch, hier_q20, global_q20) for ch in hier_lists], dtype=np.float64)
    b50 = np.asarray([_lookup_hierarchical(ch, hier_q50, global_q50) for ch in hier_lists], dtype=np.float64)
    return b20, b50


def _build_mad_upper_cutoff(log_ps: list[float]) -> float:
    arr = np.asarray(log_ps, dtype=np.float64)
    med = float(np.median(arr))
    mad = float(np.median(np.abs(arr - med)))
    scale = min(max(1.4826 * mad, 0.15), 0.90)
    return max(float(np.quantile(arr, 0.95)), med + 3.5 * scale)
