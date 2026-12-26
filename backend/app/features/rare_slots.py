"""PoE2 rare-item slot classification and dense composite feature helpers (P3 #23)."""

from __future__ import annotations

import math
from typing import Any, Mapping

_SLOT_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ring", ("ring", "band", "loop")),
    ("amulet", ("amulet", "talisman", "locket", "pendant")),
    ("belt", ("belt", "sash", "obi", "strap")),
    ("charm", ("charm",)),
    ("jewel", ("jewel", "diamond", "emerald", "ruby", "sapphire", "timeless")),
    ("quiver", ("quiver",)),
    ("focus", ("focus",)),
    ("buckler", ("buckler",)),
    ("shield", ("shield", "targe", "crest", "tower", "aegis")),
    ("boots", ("boots", "greaves", "shoes", "slippers", "sabaton", "sandals", "leggings")),
    ("gloves", ("gloves", "gauntlets", "mitts", "bracers", "wraps", "cuffs")),
    ("helmet", ("helmet", "helm", "hood", "cap", "crown", "circlet", "mask", "visage", "tiara", "coif", "burgonet", "greathelm", "sallet")),
    ("body_armour", ("robe", "vest", "vestment", "plate", "coat", "jacket", "armour", "armor", "brigandine", "cuirass", "doublet", "garb", "hauberk", "jerkin", "mail", "mantle", "raiment", "regalia", "shroud", "tunic", "wraps")),
    ("crossbow", ("crossbow", "arbalest")),
    ("quarterstaff", ("quarterstaff",)),
    ("bow", ("bow",)),
    ("wand", ("wand",)),
    ("staff", ("staff", "stave")),
    ("sceptre", ("sceptre", "scepter")),
    ("spear", ("spear", "lance", "pike", "glaive", "halberd")),
    ("flail", ("flail",)),
    ("dagger", ("dagger", "kris", "stiletto", "shank", "dirk")),
    ("claw", ("claw", "talon", "ripper")),
    ("sword", ("sword", "blade", "rapier", "sabre", "saber", "cutlass", "claymore", "greatsword", "falchion")),
    ("axe", ("axe", "cleaver", "chopper", "hatchet", "tomahawk")),
    ("mace", ("mace", "hammer", "maul", "club", "mallet", "morningstar", "sledge")),
)


def classify_item_slot(
    base_type: str | None,
    local_stats: Mapping[str, float] | None = None,
    item_name: str | None = None,
) -> str | None:
    """Classify a PoE2 item into a canonical slot class for rare-item pooling."""
    text = f"{base_type or ''} {item_name or ''}".strip().lower()
    if text:
        tokens = set(text.replace("-", " ").replace("'", " ").split())
        for slot, keywords in _SLOT_KEYWORDS:
            for kw in keywords:
                if kw in tokens or (len(kw) >= 5 and kw in text):
                    return slot

    if isinstance(local_stats, Mapping):
        if any(float(local_stats.get(k) or 0.0) > 0.0 for k in ("dps", "pdps", "edps")):
            return "weapon"
        if any(float(local_stats.get(k) or 0.0) > 0.0 for k in ("ar", "ev", "es")):
            return "armour"
    return None


def is_rare_slot_group(item_group: str | None) -> bool:
    """True when `item_group` is a slot-level pooled rare group (`rare_slot:<slot>`)."""
    return bool(item_group and item_group.startswith("rare_slot:"))


def _finite_pos(val: Any) -> float:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)) and float(val) > 0.0:
        return float(val)
    return 0.0


def compute_rare_composites(
    local_stats: Mapping[str, float] | None,
    base_pseudo: Mapping[str, float] | None,
    mod_values: Mapping[str, float] | None,
    mod_labels: Mapping[str, str] | None,
) -> dict[str, float]:
    """Augment pseudo-stats with dense rare-item composites (`effective_life_es`, `total_life`, `move_speed`, `defense_total`)."""
    out: dict[str, float] = {}
    if isinstance(base_pseudo, Mapping):
        for k, v in base_pseudo.items():
            fv = _finite_pos(v)
            if fv > 0.0:
                out[str(k)] = fv

    total_life = 0.0
    move_speed = 0.0
    if isinstance(mod_values, Mapping) and isinstance(mod_labels, Mapping):
        for h, raw_v in mod_values.items():
            fv = _finite_pos(raw_v)
            if fv <= 0.0:
                continue
            lbl = str(mod_labels.get(h) or "").lower()
            if not lbl:
                continue
            if "maximum life" in lbl and "%" not in lbl and "reduced" not in lbl and "less" not in lbl:
                total_life += fv
            elif "movement speed" in lbl and "reduced" not in lbl and "less" not in lbl:
                move_speed += fv

    ar = _finite_pos((local_stats or {}).get("ar"))
    ev = _finite_pos((local_stats or {}).get("ev"))
    es = _finite_pos((local_stats or {}).get("es"))
    defense_total = ar + ev + es
    effective_life_es = total_life + es

    if total_life > 0.0:
        out["total_life"] = round(total_life, 2)
    if effective_life_es > 0.0:
        out["effective_life_es"] = round(effective_life_es, 2)
    if move_speed > 0.0:
        out["move_speed"] = round(move_speed, 2)
    if defense_total > 0.0:
        out["defense_total"] = round(defense_total, 2)
    return out


def sync_rare_slot_group_conn(conn: Any, search_id: str, pool_by_slot: bool) -> None:
    """Update rare watchlist and listing `item_group` when toggling `pool_rare_by_slot`."""
    import json

    wl_row = conn.execute(
        "SELECT item_name, item_group FROM watchlists WHERE search_id = ?", (search_id,)
    ).fetchone()
    if wl_row is None:
        return
    cur_group = str(wl_row["item_group"] or "")
    if cur_group.startswith("unique:"):
        return

    if not pool_by_slot:
        target_group = f"search:{search_id}"
        conn.execute("UPDATE watchlists SET item_group = ? WHERE search_id = ?", (target_group, search_id))
        conn.execute(
            "UPDATE listings SET item_group = ? WHERE search_id = ? AND item_group LIKE 'rare_slot:%'",
            (target_group, search_id),
        )
        return

    rows = conn.execute(
        "SELECT features_json FROM listings WHERE search_id = ? LIMIT 40", (search_id,)
    ).fetchall()
    slot_counts: dict[str, int] = {}
    for r in rows:
        try:
            feats = json.loads(r["features_json"]) if isinstance(r["features_json"], str) else {}
        except (TypeError, ValueError):
            feats = {}
        if str(feats.get("rarity") or "").lower() != "rare":
            continue
        sl = classify_item_slot(feats.get("base_type"), feats.get("local_stats"), feats.get("item_name"))
        if sl:
            slot_counts[sl] = slot_counts.get(sl, 0) + 1
    if not slot_counts:
        sl = classify_item_slot(wl_row["item_name"])
        if not sl:
            return
        best_slot = sl
    else:
        best_slot = max(slot_counts.items(), key=lambda kv: kv[1])[0]

    target_group = f"rare_slot:{best_slot}"
    disp_name = f"Rare {best_slot.replace('_', ' ').title()}"
    conn.execute(
        "UPDATE watchlists SET item_group = ?, item_name = COALESCE(item_name, ?) WHERE search_id = ?",
        (target_group, disp_name, search_id),
    )
    conn.execute("UPDATE listings SET item_group = ? WHERE search_id = ?", (target_group, search_id))
