import { apiJson, el, showToast } from "./api.js";
import { renderFeed } from "./feed.js";
import { state, updateWatchlistState } from "./state.js";
import { renderWatchlists } from "./watchlists.js";

const GATE_MODES = [
  ["market_only", "Market Only"],
  ["fit_and_deal", "Fit & Deal"],
  ["require_desired_mins", "Require Desired Mins"],
];
const DESIRED_TIP = "Layer B personal fit score vs objective P20/P50 market floors: ranks listings by your pinned mods without distorting market price estimates.";
const GATE_MODE_TIP = "market_only: alert on objective deals alone. fit_and_deal: also require Min Fit Score. require_desired_mins: block alerts unless every required mod meets its minimum.";
const FOCUS_TIP = "Opt-in: gently up-weights training loss 1.5x on listings matching your desired mods so the model is sharper there without biasing price.";
const FOCUS_ONLY_TIP = "Dominant-Stat Focus Mode: restricts Pareto comparables and roll percentiles strictly to your pinned stats (ideal for single-stat uniques like Threaded Light).";
const NET_RUNE_TIP = "Subtracts 80% of socketed rune/soul-core market value from listing price before training and comparison for fairer item-only valuations.";
const RARE_POOL_TIP = "Pool rare items of the same equipment slot (e.g. Ring, Boots, Wand) across searches using dense composite stats (Res, Life+ES, DPS, Open Affixes).";

export function makeInfoTip(text, extraCls) {
  const tip = el("span", "info-tip" + (extraCls ? " " + extraCls : ""), "?");
  tip.tabIndex = 0;
  tip.setAttribute("role", "note");
  tip.setAttribute("aria-label", text);
  tip.title = text;
  tip.setAttribute("data-tip", text);
  return tip;
}

function fmtWeight(w) {
  const n = Number(w);
  return Number.isFinite(n) ? (Number.isInteger(n) ? String(n) : n.toFixed(1)) + "x" : "2x";
}

function patchConfig(searchId, patch) {
  return apiJson("/api/watchlists/" + encodeURIComponent(searchId) + "/config", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
}

function makeCheckbox(text, checked, tooltip, onChange) {
  const label = el("label", "checkbox-label");
  const input = document.createElement("input");
  input.type = "checkbox";
  input.checked = Boolean(checked);
  input.addEventListener("change", () => onChange(Boolean(input.checked), input));
  label.append(input, el("span", "", text));
  if (tooltip) label.appendChild(makeInfoTip(tooltip));
  return label;
}

export async function toggleFocusOnlyMod(hit, mod, btn) {
  if (!hit || !mod || !mod.stat_hash) return;
  const wl = state.watchlistById.get(hit.search_id);
  if (!wl) return;
  const cfg = wl.config || {};
  const existing = Array.isArray(cfg.focus_only_targets) ? cfg.focus_only_targets : [];
  const has = existing.includes(mod.stat_hash);
  const nextTargets = has ? existing.filter((t) => t !== mod.stat_hash) : existing.concat([mod.stat_hash]);
  if (btn) btn.disabled = true;
  try {
    const updated = await patchConfig(hit.search_id, { focus_only_targets: nextTargets });
    updateWatchlistState(updated);
    if (updated.item_group && (String(updated.item_group).startsWith("unique:") || String(updated.item_group).startsWith("rare_slot:"))) {
      state.watchlists.forEach((sib) => {
        if (sib && sib.search_id !== updated.search_id && sib.item_group === updated.item_group && sib.league === updated.league) {
          sib.config = Object.assign({}, sib.config || {}, { focus_only_targets: nextTargets.slice() });
        }
      });
    }
    renderWatchlists();
    renderFeed();
    const name = mod.label || mod.stat_hash;
    showToast(
      !has
        ? `◎ Focused on "${name}" (other default mods excluded; Vaal & runes kept) — click Re-Train to rebuild ML model`
        : `Removed "${name}" from ◎ Only focus`,
      "ok"
    );
  } catch (err) {
    showToast("Failed to update focused stat: " + err.message, "err");
    if (btn) btn.disabled = false;
  }
}

export async function toggleDesiredMod(hit, mod, btn) {
  if (!hit || !mod || !mod.stat_hash) return;
  const wl = state.watchlistById.get(hit.search_id);
  if (!wl) return;
  const cfg = wl.config || {};
  const existing = Array.isArray(cfg.desired_prefs) ? cfg.desired_prefs : [];
  const idx = existing.findIndex((p) => p && p.target === mod.stat_hash);
  let nextPrefs;
  const added = idx < 0;
  if (!added) {
    nextPrefs = existing.filter((_p, i) => i !== idx);
  } else {
    const polarity = (cfg.polarity_overrides || {})[mod.stat_hash] === "lower" ? "lower" : "higher";
    nextPrefs = existing.concat([{ target: mod.stat_hash, weight: 3.0, required: false, polarity, label: mod.label || mod.stat_hash }]);
  }
  if (btn) btn.disabled = true;
  try {
    const updated = await patchConfig(hit.search_id, { desired_prefs: nextPrefs });
    updateWatchlistState(updated);
    renderWatchlists();
    renderFeed();
    const name = mod.label || mod.stat_hash;
    showToast(added ? `Pinned desired mod "${name}" (3x)` : `Removed desired mod "${name}"`, "ok");
  } catch (err) {
    showToast("Failed to update desired mod: " + err.message, "err");
    if (btn) btn.disabled = false;
  }
}

export function buildDesiredEditor(wl, onUpdated) {
  const cfg = wl.config || {};
  const prefs = Array.isArray(cfg.desired_prefs) ? cfg.desired_prefs : [];
  const box = el("section", "desired-editor");
  const head = el("div", "desired-head");
  const titleWrap = el("span", "label-with-tip");
  titleWrap.append(el("span", "desired-title", "Desired Mods & Fit Gate"), makeInfoTip(DESIRED_TIP));
  head.appendChild(titleWrap);
  if (prefs.length > 0) head.appendChild(el("span", "count-pill mono", `${prefs.length} pinned`));
  box.appendChild(head);

  async function applyPatch(patch, control, okMsg) {
    if (control) control.disabled = true;
    try {
      const updated = await patchConfig(wl.search_id, patch);
      updateWatchlistState(updated);
      if (typeof onUpdated === "function") onUpdated(updated);
      renderFeed();
      if (okMsg) showToast(okMsg, "ok");
    } catch (err) {
      showToast("Failed to update fit config: " + err.message, "err");
      if (control) control.disabled = false;
    }
  }

  const controls = el("div", "desired-controls");
  const modeWrap = el("label", "input-label");
  const modeLabel = el("span", "label-with-tip");
  modeLabel.append(el("span", "", "Alert Gate Mode"), makeInfoTip(GATE_MODE_TIP));
  modeWrap.appendChild(modeLabel);
  const modeSel = el("select", "select-input");
  GATE_MODES.forEach(([val, label]) => {
    const opt = el("option", "", label);
    opt.value = val;
    modeSel.appendChild(opt);
  });
  modeSel.value = cfg.alert_gate_mode || "market_only";
  modeSel.addEventListener("change", () => applyPatch({ alert_gate_mode: modeSel.value }, modeSel, `Gate mode set to ${modeSel.value}`));
  modeWrap.appendChild(modeSel);

  const fitWrap = el("label", "input-label");
  fitWrap.appendChild(el("span", "", "Min Fit Score"));
  const fitInput = el("input", "num-input");
  fitInput.type = "number"; fitInput.min = "0"; fitInput.max = "100"; fitInput.step = "1";
  fitInput.value = String(cfg.min_fit_score ?? 0);
  fitInput.addEventListener("change", () => {
    const n = Number(fitInput.value);
    if (!Number.isFinite(n) || n < 0 || n > 100) {
      showToast("Min Fit Score must be between 0 and 100", "err");
      fitInput.value = String(cfg.min_fit_score ?? 0);
      return;
    }
    applyPatch({ min_fit_score: n }, fitInput, `Min Fit Score set to ${n}`);
  });
  fitWrap.appendChild(fitInput);
  controls.append(modeWrap, fitWrap);
  box.appendChild(controls);

  const checkRow = el("div", "desired-check-row");
  checkRow.append(
    makeCheckbox("Only pinned stats matter (Focus Mode)", cfg.focus_mode === "only_desired", FOCUS_ONLY_TIP, (c, i) =>
      applyPatch({ focus_mode: c ? "only_desired" : "normal" }, i, c ? "Focus Mode enabled (only pinned stats matter)" : "Focus Mode disabled")),
    makeCheckbox("Focus training on desired", cfg.focus_training_on_desired, FOCUS_TIP, (c, i) =>
      applyPatch({ focus_training_on_desired: c }, i, c ? "Desired focus weighting enabled" : "Desired focus weighting disabled")),
    makeCheckbox("Use net rune price", cfg.use_net_rune_price, NET_RUNE_TIP, (c, i) =>
      applyPatch({ use_net_rune_price: c }, i, c ? "Net rune pricing enabled" : "Net rune pricing disabled")),
  );
  if (!wl.item_group || !String(wl.item_group).startsWith("unique:")) {
    checkRow.appendChild(
      makeCheckbox("Pool rares by item slot", cfg.pool_rare_by_slot, RARE_POOL_TIP, (c, i) =>
        applyPatch({ pool_rare_by_slot: c }, i, c ? "Rare slot-level pooling enabled" : "Rare slot-level pooling disabled"))
    );
  }
  box.appendChild(checkRow);

  const focusTargets = Array.isArray(cfg.focus_only_targets) ? cfg.focus_only_targets : [];
  if (focusTargets.length > 0) {
    const fWrap = el("div", "desired-chips");
    fWrap.style.marginTop = "6px";
    const fTitle = el("span", "badge badge-dual mono", `◎ Only (${focusTargets.length})`);
    fTitle.title = "Unselected default explicit.* stats are excluded from ML training, Pareto, and Roll %; Vaal enchants, corruption, and runes stay active.";
    fWrap.appendChild(fTitle);
    focusTargets.forEach((hash) => {
      const chip = el("span", "desired-chip");
      const matchedPref = prefs.find((p) => p && p.target === hash);
      const lblText = (matchedPref && matchedPref.label) || hash;
      chip.appendChild(el("span", "desired-chip-label mono", lblText));
      const rm = el("button", "desired-chip-remove", "×");
      rm.type = "button"; rm.title = `Remove ${lblText} from ◎ Only focus`;
      rm.addEventListener("click", () =>
        applyPatch({ focus_only_targets: focusTargets.filter((t) => t !== hash) }, rm, `Removed "${lblText}" from ◎ Only focus`)
      );
      chip.appendChild(rm);
      fWrap.appendChild(chip);
    });
    box.appendChild(fWrap);
  }

  if (prefs.length === 0) {
    box.appendChild(el("div", "desired-empty", "No desired mods pinned — click ★ Desire on any hit mod row."));
    return box;
  }

  const chips = el("div", "desired-chips");
  prefs.forEach((pref, idx) => {
    const chip = el("span", "desired-chip");
    const labelText = pref.label || pref.target;
    const lbl = el("span", "desired-chip-label", labelText);
    lbl.title = pref.target || labelText;
    chip.append(lbl, el("span", "desired-chip-meta mono", fmtWeight(pref.weight)));
    if (typeof pref.min_value === "number" && Number.isFinite(pref.min_value)) {
      chip.appendChild(el("span", "desired-chip-meta mono", `min ${pref.min_value}`));
    }
    if (pref.required) chip.appendChild(el("span", "desired-chip-req", "req"));
    const overOn = Boolean(pref.prefer_over_roll);
    const vaalBtn = el("button", "desired-chip-vaal mono", "Vaal+");
    vaalBtn.type = "button";
    vaalBtn.setAttribute("aria-pressed", String(overOn));
    vaalBtn.title = "Boost Vaal corrupted over-range rolls above the normal max (clean max = 75%, Vaal over-roll = 75–100%).";
    vaalBtn.style.cssText = overOn
      ? "padding:0 5px;border-radius:3px;font-size:9.5px;font-weight:700;cursor:pointer;background:rgba(244,63,94,0.22);color:#fda4af;border:1px solid rgba(244,63,94,0.55);"
      : "padding:0 5px;border-radius:3px;font-size:9.5px;font-weight:600;cursor:pointer;background:transparent;color:var(--text-dim);border:1px solid var(--border-strong);";
    vaalBtn.addEventListener("click", () => {
      const nextPrefs = prefs.map((p, i) => (i === idx ? Object.assign({}, p, { prefer_over_roll: !overOn }) : p));
      applyPatch({ desired_prefs: nextPrefs }, vaalBtn, !overOn ? `Vaal+ over-roll boost enabled for "${labelText}"` : `Vaal+ over-roll boost disabled for "${labelText}"`);
    });
    chip.appendChild(vaalBtn);
    const rmBtn = el("button", "desired-chip-remove", "×");
    rmBtn.type = "button";
    rmBtn.title = `Remove ${labelText}`;
    rmBtn.setAttribute("aria-label", `Remove ${labelText}`);
    rmBtn.addEventListener("click", () => applyPatch({ desired_prefs: prefs.filter((_p, i) => i !== idx) }, rmBtn, `Removed desired mod "${labelText}"`));
    chip.appendChild(rmBtn);
    chips.appendChild(chip);
  });
  box.appendChild(chips);
  return box;
}
