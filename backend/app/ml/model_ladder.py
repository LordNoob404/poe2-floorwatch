"""Regime-adaptive quantile model ladder (HGBDT, pure-sklearn QRF, and HiGHS Linear QR)."""

from __future__ import annotations

import logging
from typing import Any, Callable

import numpy as np
from sklearn.ensemble import RandomForestRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import QuantileRegressor
from sklearn.preprocessing import StandardScaler

from app.ml.hierarchy import (
    _fit_hierarchical_baselines,
    _lookup_baselines,
    weighted_pinball_loss,
    weighted_quantile,
)

logger = logging.getLogger(__name__)

_QRF_PROMOTE_RATIO = 0.97      # QRF must beat HGBDT by >= 3.0% CV pinball loss to take over.
_LINEAR_PROMOTE_RATIO = 0.985  # LinearQR must beat current best by >= 1.5% CV pinball loss.
_LINEAR_MAX_SAMPLES = 500
_QRF_MIN_SAMPLES = 40
_LINEAR_RESID_CLIP = 2.5


class QuantileForestRegressor:
    """Meinshausen (2006) Quantile Regression Forest in pure sklearn + NumPy.

    Splits trees using variance (L2) so sharp exponential Vaal cliffs (e.g. 15x/pt)
    receive full splitting priority, then computes weighted empirical (q20, q50)
    quantiles across training listings sharing leaves with each query point.
    """

    def __init__(
        self,
        n_estimators: int = 100,
        min_samples_leaf: int = 5,
        max_features: float = 0.75,
        random_state: int = 42,
    ) -> None:
        self.n_estimators = int(n_estimators)
        self.min_samples_leaf = int(min_samples_leaf)
        self.max_features = float(max_features)
        self.random_state = int(random_state)
        self._imputer: SimpleImputer | None = None
        self._rf: RandomForestRegressor | None = None
        self._y_train: np.ndarray = np.empty(0, dtype=np.float64)
        self._w_train: np.ndarray = np.empty(0, dtype=np.float64)
        self._tree_leaves: list[dict[int, tuple[np.ndarray, np.ndarray]]] = []

    def fit(
        self,
        X: np.ndarray,
        y: np.ndarray,
        sample_weight: np.ndarray | None = None,
    ) -> QuantileForestRegressor:
        self._imputer = SimpleImputer(strategy="median", keep_empty_features=True)
        Xi = self._imputer.fit_transform(X)
        leaf_sz = max(3, min(self.min_samples_leaf, max(3, Xi.shape[0] // 20)))
        self._rf = RandomForestRegressor(
            n_estimators=self.n_estimators,
            min_samples_leaf=leaf_sz,
            max_features=self.max_features,
            random_state=self.random_state,
            n_jobs=1,
        )
        self._rf.fit(Xi, y, sample_weight=sample_weight)
        self._y_train = np.asarray(y, dtype=np.float64)
        self._w_train = (
            np.ones(len(y), dtype=np.float64)
            if sample_weight is None
            else np.asarray(sample_weight, dtype=np.float64)
        )
        leaves = self._rf.apply(Xi)
        tree_leaves: list[dict[int, tuple[np.ndarray, np.ndarray]]] = []
        for t in range(leaves.shape[1]):
            col = leaves[:, t]
            buckets: dict[int, list[int]] = {}
            for idx, lf in enumerate(col):
                buckets.setdefault(int(lf), []).append(idx)
            leaf_map: dict[int, tuple[np.ndarray, np.ndarray]] = {}
            for lf, idxs in buckets.items():
                arr = np.asarray(idxs, dtype=np.int32)
                w_sub = self._w_train[arr]
                w_sum = float(np.sum(w_sub))
                norm_w = w_sub / w_sum if w_sum > 1e-12 else np.full(len(arr), 1.0 / len(arr))
                leaf_map[lf] = (arr, norm_w)
            tree_leaves.append(leaf_map)
        self._tree_leaves = tree_leaves
        return self

    def predict_quantiles(
        self, X: np.ndarray, quantiles: tuple[float, ...] = (0.20, 0.50)
    ) -> np.ndarray:
        assert self._imputer is not None and self._rf is not None
        Xi = self._imputer.transform(X)
        q_leaves = self._rf.apply(Xi)
        n_q = Xi.shape[0]
        n_tr = len(self._y_train)
        out = np.empty((n_q, len(quantiles)), dtype=np.float64)
        for i in range(n_q):
            w_acc = np.zeros(n_tr, dtype=np.float64)
            row_l = q_leaves[i]
            for t, leaf_map in enumerate(self._tree_leaves):
                entry = leaf_map.get(int(row_l[t]))
                if entry is not None:
                    idxs, norm_w = entry
                    w_acc[idxs] += norm_w
            nz = w_acc > 0.0
            if np.any(nz):
                ys, ws = self._y_train[nz], w_acc[nz]
                for qi, q in enumerate(quantiles):
                    out[i, qi] = weighted_quantile(ys, ws, q)
            else:
                for qi, q in enumerate(quantiles):
                    out[i, qi] = weighted_quantile(self._y_train, self._w_train, q)
        return out


class LinearQuantileModel:
    """L1-regularized linear quantile regression (HiGHS LP) over bucket residuals."""

    def __init__(self, alpha: float = 0.01) -> None:
        self.alpha = float(alpha)
        self._imputer: SimpleImputer | None = None
        self._scaler: StandardScaler | None = None
        self._reg20: QuantileRegressor | None = None
        self._reg50: QuantileRegressor | None = None

    def fit(
        self,
        X: np.ndarray,
        resid_20: np.ndarray,
        resid_50: np.ndarray,
        sample_weight: np.ndarray | None = None,
    ) -> LinearQuantileModel:
        self._imputer = SimpleImputer(strategy="median", keep_empty_features=True)
        self._scaler = StandardScaler()
        Xs = self._scaler.fit_transform(self._imputer.fit_transform(X))
        self._reg20 = QuantileRegressor(quantile=0.20, alpha=self.alpha, solver="highs")
        self._reg20.fit(Xs, resid_20, sample_weight=sample_weight)
        self._reg50 = QuantileRegressor(quantile=0.50, alpha=self.alpha, solver="highs")
        self._reg50.fit(Xs, resid_50, sample_weight=sample_weight)
        return self

    def predict_residuals(self, X: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        assert self._imputer is not None and self._scaler is not None
        assert self._reg20 is not None and self._reg50 is not None
        Xs = self._scaler.transform(self._imputer.transform(X))
        r20 = np.clip(self._reg20.predict(Xs), -_LINEAR_RESID_CLIP, _LINEAR_RESID_CLIP)
        r50 = np.clip(self._reg50.predict(Xs), -_LINEAR_RESID_CLIP, _LINEAR_RESID_CLIP)
        return r20, r50


def run_cv_ladder(
    X: np.ndarray,
    y: np.ndarray,
    hier_lists: list[list[str]],
    sample_weights: np.ndarray,
    splits: list[tuple[np.ndarray, np.ndarray]],
    monotonic_cst: list[int],
    make_hgbdt_fn: Callable[..., Any],
) -> dict[str, Any]:
    """Evaluate HGBDT, QRF, and LinearQR on identical stratified CV folds and pick winner."""
    n = len(y)
    run_qrf = n >= _QRF_MIN_SAMPLES
    run_lin = n <= _LINEAR_MAX_SAMPLES

    oof_base_20 = np.empty(n, dtype=np.float64)
    oof_base_50 = np.empty(n, dtype=np.float64)
    hgb_20_obs, hgb_20_fr, hgb_50 = np.empty(n), np.empty(n), np.empty(n)
    qrf_20_obs, qrf_20_fr, qrf_50 = np.empty(n), np.empty(n), np.empty(n)
    lin_20_obs, lin_20_fr, lin_50 = np.empty(n), np.empty(n), np.empty(n)
    qrf_ok = run_qrf
    lin_ok = run_lin

    for tr_idx, va_idx in splits:
        tr_h, va_h = [hier_lists[j] for j in tr_idx], [hier_lists[j] for j in va_idx]
        tr_sw = sample_weights[tr_idx]
        g20, g50, h20, h50 = _fit_hierarchical_baselines(tr_h, y[tr_idx], sample_weights=tr_sw)
        tr_b20, tr_b50 = _lookup_baselines(tr_h, g20, g50, h20, h50)
        va_b20, va_b50 = _lookup_baselines(va_h, g20, g50, h20, h50)
        oof_base_20[va_idx] = va_b20
        oof_base_50[va_idx] = va_b50

        X_tr, X_va = X[tr_idx], X[va_idx]
        X_va_fr = X_va.copy()
        X_va_fr[:, -1] = 0.0

        f20 = make_hgbdt_fn(len(tr_idx), quantile=0.20, monotonic_cst=monotonic_cst)
        f20.fit(X_tr, y[tr_idx] - tr_b20, sample_weight=tr_sw)
        f50 = make_hgbdt_fn(len(tr_idx), quantile=0.50, monotonic_cst=monotonic_cst)
        f50.fit(X_tr, y[tr_idx] - tr_b50, sample_weight=tr_sw)
        hgb_20_obs[va_idx] = va_b20 + f20.predict(X_va)
        hgb_20_fr[va_idx] = va_b20 + f20.predict(X_va_fr)
        hgb_50[va_idx] = va_b50 + f50.predict(X_va)

        if qrf_ok:
            try:
                Xtr_aug = np.column_stack([X_tr, tr_b20, tr_b50])
                Xva_aug = np.column_stack([X_va, va_b20, va_b50])
                Xva_fr_aug = np.column_stack([X_va_fr, va_b20, va_b50])
                qrf = QuantileForestRegressor(n_estimators=100, min_samples_leaf=5).fit(Xtr_aug, y[tr_idx], sample_weight=tr_sw)
                p_obs = qrf.predict_quantiles(Xva_aug, (0.20, 0.50))
                p_fr = qrf.predict_quantiles(Xva_fr_aug, (0.20,))
                qrf_20_obs[va_idx], qrf_50[va_idx], qrf_20_fr[va_idx] = p_obs[:, 0], p_obs[:, 1], p_fr[:, 0]
            except Exception as exc:
                logger.debug("QRF CV fold skipped: %s", exc)
                qrf_ok = False

        if lin_ok:
            try:
                lqm = LinearQuantileModel(alpha=0.01).fit(X_tr, y[tr_idx] - tr_b20, y[tr_idx] - tr_b50, sample_weight=tr_sw)
                r20_o, r50_o = lqm.predict_residuals(X_va)
                r20_f, _ = lqm.predict_residuals(X_va_fr)
                lin_20_obs[va_idx], lin_50[va_idx], lin_20_fr[va_idx] = va_b20 + r20_o, va_b50 + r50_o, va_b20 + r20_f
            except Exception as exc:
                logger.debug("LinearQR CV fold skipped: %s", exc)
                lin_ok = False

    base_pb = weighted_pinball_loss(y, oof_base_20, sample_weights, quantile=0.20)
    hgb_pb = weighted_pinball_loss(y, hgb_20_obs, sample_weights, quantile=0.20)
    ladder_pb: dict[str, float] = {"baseline": base_pb, "hgbdt": hgb_pb}

    winner = "hgbdt"
    best_pb = hgb_pb
    win_20_obs, win_20_fr, win_50 = hgb_20_obs, hgb_20_fr, hgb_50

    if qrf_ok:
        qrf_pb = weighted_pinball_loss(y, qrf_20_obs, sample_weights, quantile=0.20)
        ladder_pb["qrf"] = qrf_pb
        if qrf_pb <= best_pb * _QRF_PROMOTE_RATIO:
            winner, best_pb = "qrf", qrf_pb
            win_20_obs, win_20_fr, win_50 = qrf_20_obs, qrf_20_fr, qrf_50

    if lin_ok:
        lin_pb = weighted_pinball_loss(y, lin_20_obs, sample_weights, quantile=0.20)
        ladder_pb["linear_qr"] = lin_pb
        if lin_pb <= best_pb * _LINEAR_PROMOTE_RATIO:
            winner, best_pb = "linear_qr", lin_pb
            win_20_obs, win_20_fr, win_50 = lin_20_obs, lin_20_fr, lin_50

    skill = 1.0 - (best_pb / base_pb) if base_pb > 1e-9 else 0.0
    use_gbdt = skill >= -0.05
    if not use_gbdt:
        winner = "baseline"

    return {
        "model_family": winner,
        "use_gbdt": use_gbdt,
        "cv_pinball": best_pb,
        "base_pinball": base_pb,
        "cv_skill_score": skill,
        "ladder_pinball": ladder_pb,
        "oof_base_20": oof_base_20,
        "oof_base_50": oof_base_50,
        "oof_pred_20_obs": win_20_obs,
        "oof_pred_20_fresh": win_20_fr,
        "oof_pred_50": win_50,
    }


def fit_winner_model(
    model_family: str,
    X: np.ndarray,
    y: np.ndarray,
    base20: np.ndarray,
    base50: np.ndarray,
    sample_weights: np.ndarray,
) -> tuple[QuantileForestRegressor | None, LinearQuantileModel | None]:
    """Fit the winning non-HGBDT ladder model (if any) on the full pool."""
    if model_family == "qrf":
        X_aug = np.column_stack([X, base20, base50])
        return QuantileForestRegressor(n_estimators=100, min_samples_leaf=5).fit(X_aug, y, sample_weight=sample_weights), None
    if model_family == "linear_qr":
        return None, LinearQuantileModel(alpha=0.01).fit(X, y - base20, y - base50, sample_weight=sample_weights)
    return None, None


def predict_ladder_logs(
    bundle: dict[str, Any],
    x_batch: np.ndarray,
    base20: float,
    base50: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Predict `(pred20_logs, pred50_logs)` arrays for a `(k, n_features)` batch."""
    k = x_batch.shape[0]
    fam = str(bundle.get("model_family") or ("hgbdt" if bundle.get("use_gbdt", True) else "baseline"))
    if not bundle.get("use_gbdt", True) or fam == "baseline":
        return np.full(k, base20, dtype=np.float64), np.full(k, base50, dtype=np.float64)
    if fam == "qrf" and bundle.get("qrf_model") is not None:
        b20_col = np.full((k, 1), base20, dtype=np.float64)
        b50_col = np.full((k, 1), base50, dtype=np.float64)
        preds = bundle["qrf_model"].predict_quantiles(np.hstack([x_batch, b20_col, b50_col]), (0.20, 0.50))
        return preds[:, 0], preds[:, 1]
    if fam == "linear_qr" and bundle.get("linear_qr_model") is not None:
        r20, r50 = bundle["linear_qr_model"].predict_residuals(x_batch)
        return base20 + r20, base50 + r50
    p20 = base20 + np.asarray(bundle["model_q20"].predict(x_batch), dtype=np.float64)
    p50 = base50 + np.asarray(bundle["model_q50"].predict(x_batch), dtype=np.float64)
    return p20, p50
