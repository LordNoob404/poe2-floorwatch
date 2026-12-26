"""Automatic mutually-exclusive explicit-mod variant discovery and tagging."""

from __future__ import annotations

from collections import Counter
from typing import Any

from app.schemas import ExtractedItem

_MIN_DISCOVERY_ROWS = 20
_MIN_CAND_FRAC = 0.03
_MAX_CAND_FRAC = 0.65
_MAX_COOCCUR_FRAC = 0.02
_MIN_VARIANTS = 2
_MAX_VARIANTS = 25
_MIN_COVERAGE = 0.70
_MAX_SEEDS = 25


def _row_explicit_hashes(feats_or_item: dict[str, Any] | ExtractedItem) -> set[str]:
    """Return explicit stat hashes from a features dict or ExtractedItem."""
    if isinstance(feats_or_item, ExtractedItem):
        raw_exp = feats_or_item.explicit_stat_hashes
        if raw_exp:
            return {str(h) for h in raw_exp if h}
        return {str(h) for h in (feats_or_item.mod_values or {}) if str(h).startswith("explicit.")}
    if not isinstance(feats_or_item, dict):
        return set()
    raw_exp = feats_or_item.get("explicit_stat_hashes")
    if isinstance(raw_exp, (list, tuple, set)) and raw_exp:
        return {str(h) for h in raw_exp if h}
    mvals = feats_or_item.get("mod_values")
    if isinstance(mvals, dict):
        return {str(h) for h in mvals if str(h).startswith("explicit.")}
    return set()


def _exact_one_coverage(family: list[str], masks: dict[str, int], n_rows: int) -> float:
    """Compute fraction of rows containing strictly one hash from `family`."""
    seen_once = 0
    seen_any = 0
    for h in family:
        m = masks[h]
        seen_once = (seen_once & ~m) | (~seen_any & m)
        seen_any |= m
    return seen_once.bit_count() / float(n_rows)


def discover_mutually_exclusive_variants(
    clean_rows: list[tuple[Any, ...]],
) -> tuple[list[str], dict[str, str]]:
    """Discover a mutually-exclusive explicit-mod family (e.g. Spirit mods on Rite of Passage).

    Returns `(sorted_variant_hashes, labels_map)` when `2 <= len(V) <= 25` and at least 70%
    of rows carry strictly one hash from `V`, otherwise `([], {})`.
    """
    n_rows = len(clean_rows)
    if n_rows < _MIN_DISCOVERY_ROWS:
        return ([], {})

    row_hashes: list[set[str]] = []
    counts: Counter[str] = Counter()
    labels: dict[str, str] = {}
    for row in clean_rows:
        feats = row[0] if isinstance(row, (tuple, list)) and row else row
        hset = _row_explicit_hashes(feats)
        row_hashes.append(hset)
        counts.update(hset)
        if isinstance(feats, dict):
            mlabels = feats.get("mod_labels")
            if isinstance(mlabels, dict):
                for h, lbl in mlabels.items():
                    sh = str(h)
                    if sh not in labels and isinstance(lbl, str) and lbl.strip():
                        labels[sh] = lbl.strip()
        elif isinstance(feats, ExtractedItem) and feats.mod_labels:
            for h, lbl in feats.mod_labels.items():
                sh = str(h)
                if sh not in labels and isinstance(lbl, str) and lbl.strip():
                    labels[sh] = lbl.strip()

    min_cnt = max(3, int(_MIN_CAND_FRAC * n_rows))
    max_cnt = _MAX_CAND_FRAC * n_rows
    candidates = sorted(
        (h for h, c in counts.items() if c >= min_cnt and c <= max_cnt),
        key=lambda h: (-counts[h], h),
    )
    if len(candidates) < _MIN_VARIANTS:
        return ([], {})

    cand_set = set(candidates)
    masks: dict[str, int] = {h: 0 for h in candidates}
    for i, hset in enumerate(row_hashes):
        bit = 1 << i
        for h in hset:
            if h in cand_set:
                masks[h] |= bit

    def _compatible(h: str, v: str) -> bool:
        co = (masks[h] & masks[v]).bit_count()
        tol = max(1, int(_MAX_COOCCUR_FRAC * min(counts[h], counts[v])))
        return co <= tol

    best_family: list[str] = []
    best_cov = 0.0
    for seed in candidates[:_MAX_SEEDS]:
        family = [seed]
        for h in candidates:
            if h == seed:
                continue
            if len(family) >= _MAX_VARIANTS:
                break
            if all(_compatible(h, v) for v in family):
                family.append(h)
        if len(family) < _MIN_VARIANTS:
            continue
        cov = _exact_one_coverage(family, masks, n_rows)
        if (cov > best_cov + 1e-9) or (abs(cov - best_cov) <= 1e-9 and len(family) > len(best_family)):
            best_cov = cov
            best_family = family

    if _MIN_VARIANTS <= len(best_family) <= _MAX_VARIANTS and best_cov >= _MIN_COVERAGE:
        sorted_v = sorted(best_family)
        return (sorted_v, {h: labels.get(h, h) for h in sorted_v})
    return ([], {})


def extract_variant_tag(
    feats_or_item: dict[str, Any] | ExtractedItem,
    variant_hashes: list[str] | set[str],
) -> str | None:
    """Return the matching variant hash (or `'other'`) when `variant_hashes` is active, else `None`."""
    if not variant_hashes:
        return None
    vset = variant_hashes if isinstance(variant_hashes, (set, frozenset)) else set(variant_hashes)
    hset = _row_explicit_hashes(feats_or_item)
    matches = sorted(h for h in hset if h in vset)
    return matches[0] if matches else "other"


def attach_variant_to_rows(
    clean_rows: list[tuple[dict[str, Any], float, float, str, list[str], bool, str | None]],
    variant_hashes: list[str] | set[str],
) -> list[tuple[dict[str, Any], float, float, str, list[str], bool, str | None]]:
    """Prepend `|var:<tag>` to each row's bucket key and hierarchical chain."""
    if not variant_hashes:
        return clean_rows
    vset = set(variant_hashes)
    out: list[tuple[dict[str, Any], float, float, str, list[str], bool, str | None]] = []
    for feats, price, age_h, bkey, hier_chain, est_sold, acct in clean_rows:
        v_tag = extract_variant_tag(feats, vset)
        if v_tag and hier_chain and "|var:" not in hier_chain[0]:
            new_leaf = f"{hier_chain[0]}|var:{v_tag}"
            out.append((feats, price, age_h, new_leaf, [new_leaf, *hier_chain], est_sold, acct))
        else:
            out.append((feats, price, age_h, bkey, hier_chain, est_sold, acct))
    return out
