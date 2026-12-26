"""Hierarchical empirical-Bayes shrinkage, MAD fencing, and artifact paths."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import numpy as np

from app.ml.pareto_parse import make_bucket_key

_HIER_SHRINK_M = 5.0
_MIN_SIGMA = 0.03
_SAFE_SHORT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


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
) -> list[str]:
    """Return structural bucket hierarchy from most specific to `__global__`."""
    exact = make_bucket_key(skill, sock, corr, [primary_enc] if primary_enc != "none" else [])
    base_chain = [
        exact,
        f"skill{int(skill)}|sock{int(sock)}|corr*|enc:{primary_enc}",
        f"skill{int(skill)}|sock{int(sock)}|corr*|enc:*",
        f"skill{int(skill)}|sock*",
        "__global__",
    ]
    if corr:
        return [f"{exact}|vaal:{vaal_regime}", *base_chain]
    return base_chain


def _fit_hierarchical_baselines(
    hier_lists: list[list[str]],
    y: np.ndarray,
    m: float = _HIER_SHRINK_M,
) -> tuple[float, float, dict[str, float], dict[str, float]]:
    """Empirical-Bayes hierarchical shrinkage of q20/q50 log-price baselines."""
    global_q20 = float(np.quantile(y, 0.20))
    global_q50 = float(np.quantile(y, 0.50))

    max_depth = max((len(ch) for ch in hier_lists), default=1)
    grouped_by_level: dict[int, dict[str, list[float]]] = {d: {} for d in range(max_depth)}
    parent_map: dict[str, str] = {}

    for chain, val in zip(hier_lists, y):
        fval = float(val)
        clen = len(chain)
        for lvl, node in enumerate(chain):
            depth_from_root = clen - 1 - lvl
            grouped_by_level.setdefault(depth_from_root, {}).setdefault(node, []).append(fval)
            if lvl + 1 < clen:
                parent_map[node] = chain[lvl + 1]

    hier_q20: dict[str, float] = {"__global__": global_q20}
    hier_q50: dict[str, float] = {"__global__": global_q50}

    for depth_from_root in range(1, max_depth):
        for node, vals in grouped_by_level.get(depth_from_root, {}).items():
            parent = parent_map.get(node, "__global__")
            parent_20 = hier_q20.get(parent, global_q20)
            parent_50 = hier_q50.get(parent, global_q50)
            n = len(vals)
            w = n / (n + m)
            arr = np.asarray(vals, dtype=np.float64)
            hier_q20[node] = w * float(np.quantile(arr, 0.20)) + (1.0 - w) * parent_20
            hier_q50[node] = w * float(np.quantile(arr, 0.50)) + (1.0 - w) * parent_50

    return global_q20, global_q50, hier_q20, hier_q50


def _fit_hierarchical_sigmas(
    hier_lists: list[list[str]],
    abs_residuals: np.ndarray,
    global_oof_sigma: float,
    m: float = _HIER_SHRINK_M,
) -> dict[str, float]:
    """Empirical-Bayes hierarchical shrinkage of per-bucket robust MAD OOF sigma."""
    max_depth = max((len(ch) for ch in hier_lists), default=1)
    grouped_by_level: dict[int, dict[str, list[float]]] = {d: {} for d in range(max_depth)}
    parent_map: dict[str, str] = {}

    for chain, r in zip(hier_lists, abs_residuals):
        fr = float(r)
        clen = len(chain)
        for lvl, node in enumerate(chain):
            depth_from_root = clen - 1 - lvl
            grouped_by_level.setdefault(depth_from_root, {}).setdefault(node, []).append(fr)
            if lvl + 1 < clen:
                parent_map[node] = chain[lvl + 1]

    hier_sigma: dict[str, float] = {"__global__": max(_MIN_SIGMA, global_oof_sigma)}
    for depth_from_root in range(1, max_depth):
        for node, vals in grouped_by_level.get(depth_from_root, {}).items():
            parent = parent_map.get(node, "__global__")
            p_sigma = hier_sigma.get(parent, global_oof_sigma)
            n = len(vals)
            w = n / (n + m)
            node_sigma = max(_MIN_SIGMA, 1.4826 * float(np.median(np.asarray(vals, dtype=np.float64))))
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
    return med + 3.5 * scale
