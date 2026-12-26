"""Champion-vs-challenger model evaluation, atomic promotion, and rollback."""

from __future__ import annotations

import json
import logging
import os
import pickle
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.ml.hierarchy import model_artifact_path

logger = logging.getLogger(__name__)
MAX_HISTORY_EVENTS = 10
REGIME_SHIFT_SAMPLE_RATIO, REGIME_SHIFT_MAX_PINBALL_RATIO = 1.25, 1.35
REGIME_SHIFT_MIN_COVERAGE, REGIME_SHIFT_MAX_COVERAGE = 0.08, 0.35
STALE_CHAMPION_DAYS, TARGET_COVERAGE, MAX_COVERAGE_ERR_REGRESSION = 7.0, 0.20, 0.08
STANDARD_MAX_PINBALL_RATIO, STANDARD_STRONG_IMPROVE_RATIO = 1.03, 0.97

__all__ = [
    "MAX_HISTORY_EVENTS", "PromotionDecision", "challenger_path", "champion_path",
    "commit_training_candidate", "evaluate_challenger", "force_promote_challenger",
    "get_lifecycle_status", "lifecycle_meta_path", "previous_champion_path", "rollback_model",
]


@dataclass
class PromotionDecision:
    """Outcome of comparing a challenger candidate against the active champion."""

    promoted: bool
    reason: str
    trigger: str = "standard"
    champion_diag: dict[str, Any] | None = None
    challenger_diag: dict[str, Any] | None = None
    active_path: str | None = None
    previous_path: str | None = None
    challenger_path: str | None = None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not (text := raw.strip()):
        return None
    try:
        dt = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _opt_num(value: Any, as_int: bool = False) -> float | int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value) if as_int else (v if (v := float(value)) == v and abs(v) != float("inf") else None)
    except (TypeError, ValueError):
        return None


def _compact_diag(diag: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(diag, dict):
        return None
    schema = diag.get("feature_schema")
    extra = schema.get("diagnostics_extra") if isinstance(schema, dict) and isinstance(schema.get("diagnostics_extra"), dict) else {}
    pick = lambda k: diag[k] if diag.get(k) is not None else extra.get(k)
    return {
        "sample_count": _opt_num(diag.get("sample_count"), as_int=True), "mode": diag.get("mode"),
        "cv_pinball_loss": _opt_num(diag.get("cv_pinball_loss")), "cv_mdape": _opt_num(diag.get("cv_mdape")),
        "cv_coverage": _opt_num(pick("cv_coverage")), "cv_skill_score": _opt_num(pick("cv_skill_score")),
        "oof_sigma": _opt_num(pick("oof_sigma")), "trained_at": diag.get("trained_at"),
    }


def champion_path(models_dir: Path | str, model_key: str) -> Path:
    return model_artifact_path(Path(models_dir), model_key)


def _paths(models_dir: Path | str, model_key: str) -> tuple[Path, Path, Path, Path]:
    b = champion_path(models_dir, model_key)
    return b, b.with_name(f"{b.stem}.prev.pkl"), b.with_name(f"{b.stem}.challenger.pkl"), b.with_name(f"{b.stem}.lifecycle.json")


def previous_champion_path(models_dir: Path | str, model_key: str) -> Path:
    return _paths(models_dir, model_key)[1]


def challenger_path(models_dir: Path | str, model_key: str) -> Path:
    return _paths(models_dir, model_key)[2]


def lifecycle_meta_path(models_dir: Path | str, model_key: str) -> Path:
    return _paths(models_dir, model_key)[3]


def _write_temp(dest: Path, data: bytes) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp", delete=False) as fh:
            tmp = Path(fh.name)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        return tmp
    except Exception:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        raise


def _atomic_write(dest: Path, data: bytes) -> None:
    tmp = _write_temp(dest, data)
    try:
        os.replace(tmp, dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_json(dest: Path, payload: dict[str, Any]) -> None:
    _atomic_write(dest, json.dumps(payload, indent=2, sort_keys=True).encode("utf-8"))


def _read_meta(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"history": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data["history"] = data["history"] if isinstance(data.get("history"), list) else []
            return data
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to read lifecycle metadata %s: %s", path, exc)
    return {"history": []}


def _read_bundle_diag(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        with path.open("rb") as fh:
            bundle = pickle.load(fh)
        return _compact_diag({**bundle, "mode": bundle.get("mode", "dual")}) if isinstance(bundle, dict) else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to read model bundle metadata from %s: %s", path, exc)
        return None


def _append_history(meta: dict[str, Any], action: str, trigger: str, reason: str, champ: dict[str, Any] | None, chall: dict[str, Any] | None) -> None:
    entry = {
        "timestamp": _utc_now().isoformat().replace("+00:00", "Z"), "action": action, "trigger": trigger, "reason": reason,
        "champion_pinball": champ.get("cv_pinball_loss") if isinstance(champ, dict) else None,
        "challenger_pinball": chall.get("cv_pinball_loss") if isinstance(chall, dict) else None,
        "sample_count": chall.get("sample_count") if isinstance(chall, dict) else None,
    }
    meta["history"] = [*list(meta.get("history") or []), entry][-MAX_HISTORY_EVENTS:]


def evaluate_challenger(
    champion_diag: dict[str, Any] | None, challenger_diag: dict[str, Any], force: bool = False, now: datetime | None = None
) -> PromotionDecision:
    """Decide whether a newly trained challenger should replace the active champion."""
    champ, chall = _compact_diag(champion_diag), _compact_diag(challenger_diag)
    if force:
        return PromotionDecision(True, "Force-promoted challenger (gate bypassed)", "force", champ, chall)
    if champ is None:
        return PromotionDecision(True, "Initial champion model promoted (no existing champion)", "initial", None, chall)
    c_pb, x_pb = champ["cv_pinball_loss"], chall["cv_pinball_loss"] if chall else None
    c_n, x_n = champ["sample_count"], chall["sample_count"] if chall else None
    c_cov, x_cov = champ["cv_coverage"], chall["cv_coverage"] if chall else None
    if x_pb is None:
        return PromotionDecision(False, "Challenger missing cv_pinball_loss metric", "invalid", champ, chall)
    if c_pb is None or c_pb <= 0.0:
        return PromotionDecision(True, "Promoted challenger (champion missing valid cv_pinball_loss)", "missing_baseline", champ, chall)
    ref_now = now.astimezone(timezone.utc) if now is not None else _utc_now()
    champ_dt = _parse_iso_utc(champ.get("trained_at"))
    if champ_dt is not None and (age_d := (ref_now - champ_dt).total_seconds() / 86400.0) > STALE_CHAMPION_DAYS:
        return PromotionDecision(True, f"Promoted challenger because active champion is stale ({age_d:.1f}d > {STALE_CHAMPION_DAYS:.0f}d)", "stale_champion", champ, chall)
    has_growth = bool(c_n and x_n and x_n >= REGIME_SHIFT_SAMPLE_RATIO * c_n)
    cov_ok = x_cov is None or (REGIME_SHIFT_MIN_COVERAGE <= x_cov <= REGIME_SHIFT_MAX_COVERAGE)
    delta_pct = ((x_pb - c_pb) / c_pb) * 100.0
    if has_growth and x_pb <= c_pb * REGIME_SHIFT_MAX_PINBALL_RATIO and cov_ok:
        return PromotionDecision(True, f"Promoted under regime-shift sample growth (+{((x_n - c_n) / c_n) * 100.0:.0f}% samples: {c_n} -> {x_n}, pinball {delta_pct:+.1f}%)", "regime_shift", champ, chall)
    if x_pb <= c_pb * STANDARD_STRONG_IMPROVE_RATIO:
        return PromotionDecision(True, f"Challenger strictly improved pinball loss ({delta_pct:+.1f}%: {c_pb:.3f} -> {x_pb:.3f})", "standard", champ, chall)
    cov_delta = (abs(x_cov - TARGET_COVERAGE) - abs(c_cov - TARGET_COVERAGE)) if (c_cov is not None and x_cov is not None) else 0.0
    if x_pb <= c_pb * STANDARD_MAX_PINBALL_RATIO and cov_delta <= MAX_COVERAGE_ERR_REGRESSION:
        return PromotionDecision(True, f"Challenger passed standard gate (pinball {delta_pct:+.1f}%: {c_pb:.3f} -> {x_pb:.3f})", "standard", champ, chall)
    if x_pb > c_pb * STANDARD_MAX_PINBALL_RATIO:
        tail = "and failed regime-shift safety check" if has_growth else "without regime-shift sample growth"
        return PromotionDecision(False, f"Challenger pinball loss regressed {delta_pct:+.1f}% ({c_pb:.3f} -> {x_pb:.3f}) {tail}", "standard", champ, chall)
    return PromotionDecision(False, f"Challenger coverage error regressed +{cov_delta:.3f} (coverage {c_cov:.3f} -> {x_cov:.3f}) without >=3% pinball improvement", "standard", champ, chall)


def commit_training_candidate(
    models_dir: Path | str, model_key: str, candidate_bundle: dict[str, Any], candidate_diag: dict[str, Any], force: bool = False
) -> PromotionDecision:
    """Atomically promote or stage a newly trained candidate bundle."""
    champ_p, prev_p, chall_p, meta_p = _paths(models_dir, model_key)
    meta = _read_meta(meta_p)
    curr = (_compact_diag(meta.get("champion")) or _read_bundle_diag(champ_p)) if champ_p.is_file() else None
    decision = evaluate_challenger(curr, candidate_diag, force=force)
    chall, raw = _compact_diag(candidate_diag), pickle.dumps(candidate_bundle, protocol=pickle.HIGHEST_PROTOCOL)
    if decision.promoted:
        tmp_p = _write_temp(champ_p, raw)
        try:
            if champ_p.is_file():
                os.replace(champ_p, prev_p)
            os.replace(tmp_p, champ_p)
        except Exception:
            tmp_p.unlink(missing_ok=True)
            raise
        chall_p.unlink(missing_ok=True)
        meta.update({"champion": chall, "previous": curr if prev_p.is_file() else None, "challenger": None})
        _append_history(meta, "promoted", decision.trigger, decision.reason, curr, chall)
        decision.active_path, decision.previous_path, decision.challenger_path = str(champ_p), (str(prev_p) if prev_p.is_file() else None), None
    else:
        _atomic_write(chall_p, raw)
        meta.update({"champion": curr, "challenger": chall})
        _append_history(meta, "rejected", decision.trigger, decision.reason, curr, chall)
        decision.active_path, decision.previous_path, decision.challenger_path = (str(champ_p) if champ_p.is_file() else None), (str(prev_p) if prev_p.is_file() else None), str(chall_p)
    _atomic_json(meta_p, meta)
    return decision


def rollback_model(models_dir: Path | str, model_key: str) -> dict[str, Any]:
    """Swap `*.prev.pkl` back into `*.pkl` and preserve current `*.pkl` as `*.challenger.pkl`."""
    champ_p, prev_p, chall_p, meta_p = _paths(models_dir, model_key)
    if not prev_p.is_file():
        raise FileNotFoundError(f"No previous champion model backup found for '{model_key}'")
    meta = _read_meta(meta_p)
    old_active = _compact_diag(meta.get("champion")) or _read_bundle_diag(champ_p)
    restored = _compact_diag(meta.get("previous")) or _read_bundle_diag(prev_p)
    tmp_old: Path | None = champ_p.with_name(f".{champ_p.name}.rollback.tmp") if champ_p.is_file() else None
    try:
        if tmp_old is not None:
            os.replace(champ_p, tmp_old)
        os.replace(prev_p, champ_p)
        if tmp_old is not None:
            os.replace(tmp_old, chall_p)
            tmp_old = None
    finally:
        if tmp_old is not None and tmp_old.is_file():
            os.replace(tmp_old, champ_p)
    meta.update({"champion": restored, "previous": None, "challenger": old_active})
    _append_history(meta, "rolled_back", "manual_rollback", "Rolled back active model to previous champion backup", old_active, restored)
    _atomic_json(meta_p, meta)
    return {"rolled_back": True, "active_diag": restored, "previous_diag": old_active}


def force_promote_challenger(models_dir: Path | str, model_key: str) -> dict[str, Any]:
    """Rotate active champion to `*.prev.pkl` and promote pending `*.challenger.pkl`."""
    champ_p, prev_p, chall_p, meta_p = _paths(models_dir, model_key)
    if not chall_p.is_file():
        raise FileNotFoundError(f"No pending challenger model found for '{model_key}'")
    meta = _read_meta(meta_p)
    old_c = _compact_diag(meta.get("champion")) or _read_bundle_diag(champ_p)
    new_c = _compact_diag(meta.get("challenger")) or _read_bundle_diag(chall_p)
    if champ_p.is_file():
        os.replace(champ_p, prev_p)
    os.replace(chall_p, champ_p)
    meta.update({"champion": new_c, "previous": old_c if prev_p.is_file() else None, "challenger": None})
    _append_history(meta, "force_promoted", "manual_promote", "Manually force-promoted pending challenger model", old_c, new_c)
    _atomic_json(meta_p, meta)
    return {"promoted": True, "active_diag": new_c, "previous_diag": old_c}


def get_lifecycle_status(models_dir: Path | str, model_key: str) -> dict[str, Any]:
    """Return champion, previous backup, pending challenger metadata, and recent history."""
    champ_p, prev_p, chall_p, meta_p = _paths(models_dir, model_key)
    meta = _read_meta(meta_p)
    has_c, has_p, has_ch = champ_p.is_file(), prev_p.is_file(), chall_p.is_file()
    return {
        "model_key": model_key, "has_champion": has_c, "has_previous": has_p, "has_challenger": has_ch,
        "champion": (_compact_diag(meta.get("champion")) or _read_bundle_diag(champ_p)) if has_c else None,
        "previous": (_compact_diag(meta.get("previous")) or _read_bundle_diag(prev_p)) if has_p else None,
        "challenger": (_compact_diag(meta.get("challenger")) or _read_bundle_diag(chall_p)) if has_ch else None,
        "history": list(meta.get("history") or [])[-MAX_HISTORY_EVENTS:],
    }
