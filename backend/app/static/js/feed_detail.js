import { copyText, el, safeHttpUrl } from "./api.js";
import { toggleDesiredMod, toggleFocusOnlyMod } from "./desired_editor.js";
import {
  fmtDealScore, fmtExalt, fmtInt, fmtListingAge, fmtNum,
  fmtPctFraction, fmtSigma, fmtSignedExalt, fmtTopPct,
} from "./format.js";
import { buildHitVerdict, fmtModeLabel, fmtModeTitle, humanizeBucketKey } from "./humanize.js";
import { state } from "./state.js";
import { toggleModPolarity } from "./watchlists.js";

export const DEAL_SCORE_TIP = "Composite 0–100 score combining discount vs floor, absolute savings, roll quality percentile, and signal strength. Higher is better.";
export const SNR_TIP = "Signal-to-noise ratio in bucket σ (standard deviation) units: how far below the floor a price sits relative to typical market spread.";
export const CONF_TIP = "0–100 reliability of this price floor based on bucket sample depth, comparable count, model/Pareto agreement, spread σ, and listing age.";

export function makeInfoTip(text, extraCls) {
  const tip = el("span", "info-tip" + (extraCls ? " " + extraCls : ""), "?");
  tip.tabIndex = 0;
  tip.setAttribute("role", "note");
  tip.setAttribute("aria-label", text);
  tip.title = text;
  tip.setAttribute("data-tip", text);
  return tip;
}

export function buildModRow(mod, hit) {
  const item = el("div", "mod-item");
  const header = el("div", "mod-header");
  header.appendChild(el("span", "mod-label", mod.label || mod.stat_hash || "Mod"));

  const stats = el("div", "mod-stats mono");
  let rangeText = "";
  let fillPct = null;
  if (Array.isArray(mod.range) && mod.range.length === 2) {
    const lo = Number(mod.range[0]);
    const hi = Number(mod.range[1]);
    rangeText = ` [${lo}, ${hi}]`;
    if (Number.isFinite(lo) && Number.isFinite(hi)) {
      fillPct = hi > lo ? ((Number(mod.value) - lo) / (hi - lo)) * 100 : 100;
    }
  }
  stats.appendChild(el("span", "", `${fmtNum(mod.value, 1)}${rangeText}`));
  if (typeof mod.top_pct === "number" && Number.isFinite(mod.top_pct)) {
    stats.appendChild(el("span", "badge badge-neutral", `Top ${mod.top_pct.toFixed(1)}%`));
  }
  const wl = hit ? state.watchlistById.get(hit.search_id) : null;
  if (mod.stat_hash && wl) {
    const overrides = (wl.config && wl.config.polarity_overrides) || {};
    const polarity = overrides[mod.stat_hash] === "lower" ? "lower" : "higher";
    const polBtn = el(
      "button",
      "polarity-btn " + polarity,
      polarity === "lower" ? "Lower ↓" : "Higher ↑"
    );
    polBtn.type = "button";
    polBtn.title = `Toggle polarity override for ${mod.stat_hash} (currently ${polarity})`;
    polBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      toggleModPolarity(hit, mod, polBtn);
    });
    stats.appendChild(polBtn);
    const prefs = (wl.config && Array.isArray(wl.config.desired_prefs)) ? wl.config.desired_prefs : [];
    const isDes = prefs.some(function (p) { return p && p.target === mod.stat_hash; });
    const desBtn = el("button", "desire-btn" + (isDes ? " active" : ""), isDes ? "★ Desired" : "★ Desire");
    desBtn.type = "button";
    desBtn.setAttribute("aria-pressed", String(isDes));
    desBtn.title = isDes ? `Unpin ${mod.stat_hash} from desired mods` : `Pin ${mod.stat_hash} as desired mod (weight 3x)`;
    desBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      toggleDesiredMod(hit, mod, desBtn);
    });
    stats.appendChild(desBtn);

    const fList = (wl.config && Array.isArray(wl.config.focus_only_targets)) ? wl.config.focus_only_targets : [];
    const isFocused = fList.includes(mod.stat_hash);
    const focusBtn = el("button", "focus-only-btn" + (isFocused ? " active" : ""), isFocused ? "◎ Focused" : "◎ Only");
    focusBtn.type = "button";
    focusBtn.setAttribute("aria-pressed", String(isFocused));
    focusBtn.title = isFocused
      ? `Remove ${mod.stat_hash} from ◎ Only focus`
      : `Focus scoring & ML strictly on this stat (multi-select; excludes other default explicit stats while keeping Vaal & runes)`;
    focusBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      toggleFocusOnlyMod(hit, mod, focusBtn);
    });
    stats.appendChild(focusBtn);
    if (fList.length > 0) {
      if (isFocused) item.classList.add("focused-mod");
      else if (String(mod.stat_hash).startsWith("explicit.")) item.classList.add("muted-mod");
    }
  }
  header.appendChild(stats);
  item.appendChild(header);

  if (fillPct !== null && Number.isFinite(fillPct)) {
    const clamped = Math.max(0, Math.min(100, fillPct));
    const track = el("div", "roll-bar-track");
    const fill = el("div", "roll-bar-fill");
    fill.style.width = clamped.toFixed(1) + "%";
    track.appendChild(fill);
    item.appendChild(track);
  }

  return item;
}

export function buildDiagBox(label, valueText, tipText) {
  const box = el("div", "diag-box");
  if (tipText) {
    const lbl = el("span", "meta-label label-with-tip");
    lbl.append(el("span", "", label), makeInfoTip(tipText));
    box.appendChild(lbl);
  } else {
    box.appendChild(el("span", "meta-label", label));
  }
  box.appendChild(el("span", "diag-val mono", valueText));
  return box;
}

function makeExternalLink(href, label) {
  const link = el("a", "trade-link", label);
  link.href = href;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  return link;
}

export function buildDetailRow(hit) {
  const tr = el("tr", "detail-row");
  const td = el("td");
  td.colSpan = 11;

  const panel = el("div", "detail-panel");
  const tier = Math.max(0, Math.min(3, Number(hit.tier) || 0));
  const mode = hit.mode || "pareto_only";
  const bktInfo = humanizeBucketKey(hit.bucket_key);

  // Top: 1-line human-readable Verdict Banner spanning full width
  const banner = el("div", `verdict-banner tier-${tier}`);
  banner.appendChild(el("span", "verdict-text", buildHitVerdict(hit)));
  const bannerTags = el("div", "verdict-tags");
  bktInfo.tags.forEach((t) => bannerTags.appendChild(el("span", "chip mono", t)));
  const modeBadge = el("span", "badge " + (mode === "dual" ? "badge-dual" : "badge-pareto"), fmtModeLabel(mode));
  modeBadge.title = fmtModeTitle(mode);
  bannerTags.appendChild(modeBadge);
  banner.appendChild(bannerTags);
  panel.appendChild(banner);

  // Left: Mod roll bars & socketed runes
  const modCol = el("div");
  modCol.appendChild(el("h4", "detail-section-title", "Mod Rolls"));
  const mods = Array.isArray(hit.mod_summary) ? hit.mod_summary : [];
  if (mods.length === 0) {
    const emptyModText =
      hit.identified === false
        ? "Unidentified item — explicit mods are hidden until identified in-game."
        : "No mod roll breakdown available for this hit.";
    modCol.appendChild(el("div", "item-base", emptyModText));
  } else {
    const modList = el("div", "mod-list");
    mods.forEach(function (mod) {
      modList.appendChild(buildModRow(mod, hit));
    });
    modCol.appendChild(modList);
  }
  const gemDetails = Array.isArray(hit.socketed_gem_details) ? hit.socketed_gem_details : [];
  const runeNames = Array.isArray(hit.socketed_rune_names) ? hit.socketed_rune_names : [];
  if (gemDetails.length > 0 || runeNames.length > 0) {
    const gemTitle = el("h4", "detail-section-title", "Socketed Gems");
    gemTitle.style.marginTop = "10px";
    modCol.appendChild(gemTitle);
    const gemList = el("div", "gem-list");
    gemDetails.forEach(function (g) {
      if (!g || typeof g !== "object") return;
      const isInnate = Boolean(g.is_innate || g.kind === "innate_skill");
      const kindTag = isInnate ? "Innate" : (g.is_support ? "Socketed Support" : "Socketed");
      const lv = g.level > 0 ? ` Lv.${g.level}` : "";
      const gs = g.gem_sockets > 0 ? ` [${g.gem_sockets}s]` : "";
      gemList.appendChild(el("span", "chip mono " + (isInnate ? "chip-gem-innate" : "chip-gem-socketed"), `${kindTag}: ${g.name || "Gem"}${lv}${gs}`));
    });
    runeNames.forEach(function (rn) {
      gemList.appendChild(el("span", "chip chip-rune mono", `Rune: ${rn}`));
    });
    modCol.appendChild(gemList);
  }
  const runeMods = Array.isArray(hit.rune_mods) ? hit.rune_mods : [];
  if (runeMods.length > 0) {
    const runeTitle = el("h4", "detail-section-title", "Socketed Runes");
    runeTitle.style.marginTop = "10px";
    modCol.appendChild(runeTitle);
    const runeList = el("div", "rune-list");
    runeMods.forEach(function (rm) {
      runeList.appendChild(el("div", "chip mono", rm));
    });
    modCol.appendChild(runeList);
  }
  panel.appendChild(modCol);

  // Right: Scoring diagnostics & metadata
  const metaCol = el("div", "meta-grid");
  metaCol.appendChild(el("h4", "detail-section-title", "Scoring Metadata"));

  const ageInfo = fmtListingAge(hit.indexed_at, hit.listing_age_hours);
  const diagGrid = el("div", "diag-grid");
  diagGrid.appendChild(buildDiagBox("Deal Score", fmtDealScore(hit.deal_score), DEAL_SCORE_TIP));
  const confText = typeof hit.confidence_score === "number" && Number.isFinite(hit.confidence_score)
    ? `${Math.round(hit.confidence_score)}% (${hit.confidence_band || "—"})` : "—";
  diagGrid.appendChild(buildDiagBox("Confidence", confText, CONF_TIP));
  diagGrid.appendChild(buildDiagBox("Listed Age", ageInfo.text));
  diagGrid.appendChild(buildDiagBox("Fair Value (P50)", fmtExalt(hit.model_median_exalt)));
  diagGrid.appendChild(buildDiagBox("Est. Profit (P50)", fmtSignedExalt(hit.expected_profit_exalt)));
  diagGrid.appendChild(buildDiagBox("Ex / 10k Gold", fmtExalt(hit.exalt_per_10k_gold)));
  metaCol.appendChild(diagGrid);

  const confReasons = Array.isArray(hit.confidence_reasons) ? hit.confidence_reasons : [];
  if (confReasons.length > 0) {
    const crRow = el("div", "meta-row");
    crRow.appendChild(el("span", "meta-label", "Confidence Factors"));
    const crVal = el("div", "meta-val");
    confReasons.forEach((r) => crVal.appendChild(el("span", "chip", String(r))));
    crRow.appendChild(crVal);
    metaCol.appendChild(crRow);
  }

  const attr = hit.floor_attribution;
  if (attr && typeof attr === "object" && typeof attr.bucket_base_exalt === "number") {
    const attrRow = el("div", "meta-row");
    attrRow.appendChild(el("span", "meta-label", "Why This Floor?"));
    const attrVal = el("div", "meta-val");
    attrVal.appendChild(el("span", "chip mono", `Bucket base: ${fmtExalt(attr.bucket_base_exalt)}`));
    const entries = Array.isArray(attr.entries) ? attr.entries : [];
    entries.forEach((e) => {
      if (!e || typeof e.delta_exalt !== "number") return;
      const sign = e.delta_exalt >= 0 ? "+" : "";
      const valTag = typeof e.value === "number" ? ` (${fmtNum(e.value, 1)})` : "";
      const cls = e.delta_exalt >= 0 ? "badge badge-dual mono" : "badge badge-warn mono";
      attrVal.appendChild(el("span", cls, `${e.label || e.stat_hash || "Mod"}${valTag}: ${sign}${fmtExalt(e.delta_exalt)}`));
    });
    attrVal.appendChild(el("span", "chip mono", `→ Model floor: ${fmtExalt(attr.predicted_floor_exalt)}`));
    attrRow.appendChild(attrVal);
    metaCol.appendChild(attrRow);
  }

  const itemStatsRow = el("div", "meta-row");
  itemStatsRow.appendChild(el("span", "meta-label", "Item Stats"));
  const itemStatsVal = el("div", "meta-val");
  itemStatsVal.appendChild(
    hit.identified === false
      ? el("span", "badge badge-unid", "Unidentified")
      : el("span", "badge badge-neutral", "Identified")
  );
  if (hit.corrupted) {
    itemStatsVal.appendChild(el("span", "badge badge-corr", "Corrupted"));
  }
  if (hit.granted_skill_level > 0) {
    itemStatsVal.appendChild(el("span", "chip mono", "Skill Lv." + hit.granted_skill_level));
  }
  const totalSock = hit.socket_count || 0;
  const emptySock = hit.empty_socket_count || 0;
  const filledSock = hit.filled_socket_count || 0;
  const sockDetail = emptySock > 0 || filledSock > 0 ? ` (${emptySock} empty, ${filledSock} filled)` : "";
  itemStatsVal.appendChild(
    el("span", "chip mono", totalSock + (totalSock === 1 ? " Socket" : " Sockets") + sockDetail)
  );
  if (typeof hit.socketed_value_exalt === "number" && Number.isFinite(hit.socketed_value_exalt) && hit.socketed_value_exalt > 0) {
    itemStatsVal.appendChild(el("span", "chip chip-rune mono", "Rune Val: +" + fmtExalt(hit.socketed_value_exalt)));
  }
  if (typeof hit.net_price_exalt === "number" && Number.isFinite(hit.net_price_exalt)) {
    itemStatsVal.appendChild(el("span", "chip mono", "Net Price: " + fmtExalt(hit.net_price_exalt)));
  }
  if (hit.price_drops_count > 0 && typeof hit.price_cut_pct === "number" && hit.price_cut_pct > 0) {
    const fromTxt = typeof hit.initial_price_exalt === "number" ? ` from ${fmtExalt(hit.initial_price_exalt)}` : "";
    itemStatsVal.appendChild(el("span", "badge badge-price-cut mono", `Price Cut -${Math.round(hit.price_cut_pct)}%${fromTxt}`));
  }
  if (typeof hit.player_fit_score === "number" && Number.isFinite(hit.player_fit_score)) {
    const fitVal = Math.round(hit.player_fit_score);
    const fitCls = fitVal >= 75 ? "badge-fit-high" : fitVal >= 45 ? "badge-fit-mid" : "badge-fit-low";
    itemStatsVal.appendChild(el("span", "badge mono " + fitCls, `Fit: ${fitVal}/100`));
  }
  if (typeof hit.meets_desired_mins === "boolean") {
    const pass = hit.meets_desired_mins;
    itemStatsVal.appendChild(el("span", "badge " + (pass ? "badge-dual" : "badge-drift"), "Min Check: " + (pass ? "Pass" : "Fail")));
  }
  if (hit.quality > 0) {
    itemStatsVal.appendChild(el("span", "chip mono", "Quality +" + hit.quality + "%"));
  }
  if (hit.ilvl > 0) {
    itemStatsVal.appendChild(el("span", "chip mono", "iLvl " + hit.ilvl));
  }
  if (ageInfo.text !== "—") {
    const ageChip = el("span", "chip mono " + ageInfo.cls, "Listed " + ageInfo.text);
    if (hit.indexed_at) {
      ageChip.title = "Indexed at: " + hit.indexed_at;
    }
    itemStatsVal.appendChild(ageChip);
  }
  itemStatsRow.appendChild(itemStatsVal);
  metaCol.appendChild(itemStatsRow);

  // Player-facing Seller & Quick Copy actions
  if (hit.account_name || hit.listing_id) {
    const sellerRow = el("div", "meta-row");
    sellerRow.appendChild(el("span", "meta-label", "Seller & Listing"));
    const sellerVal = el("div", "meta-val");
    if (hit.account_name) {
      sellerVal.appendChild(el("span", "chip mono", "Seller: " + hit.account_name));
      const copySellerBtn = el("button", "copy-btn", "Copy Seller");
      copySellerBtn.type = "button";
      copySellerBtn.addEventListener("click", (ev) => { ev.stopPropagation(); copyText(hit.account_name, "seller"); });
      sellerVal.appendChild(copySellerBtn);
    }
    if (hit.listing_id) {
      const copyIdBtn = el("button", "copy-btn", "Copy ID");
      copyIdBtn.type = "button";
      copyIdBtn.addEventListener("click", (ev) => { ev.stopPropagation(); copyText(hit.listing_id, "listing ID"); });
      sellerVal.appendChild(copyIdBtn);
    }
    sellerRow.appendChild(sellerVal);
    metaCol.appendChild(sellerRow);
  }

  // Collapsible Technical Scoring Details (collapsed by default)
  const tech = document.createElement("details");
  tech.className = "tech-details";
  tech.appendChild(el("summary", "", "Technical Scoring Details"));

  const techGrid = el("div", "diag-grid");
  techGrid.appendChild(buildDiagBox("SNR (σ)", fmtSigma(hit.snr_sigma), SNR_TIP));
  techGrid.appendChild(buildDiagBox("Bucket σ", fmtNum(hit.bucket_sigma, 3)));
  techGrid.appendChild(buildDiagBox("Spread %", fmtPctFraction(hit.spread_ratio)));
  techGrid.appendChild(buildDiagBox("Weighted Roll Top %", fmtTopPct(hit.weighted_roll_top_pct)));
  tech.appendChild(techGrid);

  const bucketRow = el("div", "meta-row");
  bucketRow.style.marginTop = "8px";
  bucketRow.appendChild(el("span", "meta-label", "Bucket Key"));
  const bucketVal = el("div", "meta-val");
  bucketVal.appendChild(el("span", "chip mono", hit.bucket_key || "—"));
  if (hit.bucket_fallback) bucketVal.appendChild(el("span", "badge badge-warn", "Fallback bucket"));
  if (hit.pareto_soft) bucketVal.appendChild(el("span", "badge badge-warn", "Soft Pareto"));
  if (hit.pareto_outlier_trimmed) bucketVal.appendChild(el("span", "badge badge-info", "Outlier Trimmed"));
  if (hit.new_market_high_roll) bucketVal.appendChild(el("span", "badge badge-high-roll", "New Market High Roll"));
  bucketRow.appendChild(bucketVal);
  tech.appendChild(bucketRow);

  const statusRow = el("div", "meta-row");
  statusRow.style.marginTop = "6px";
  statusRow.appendChild(el("span", "meta-label", "Listing & Alert"));
  const statusVal = el("div", "meta-val");
  statusVal.appendChild(el("span", "chip mono", "id: " + (hit.listing_id || "—")));
  const rawSource = String(hit.source || "live");
  const sourceClass = rawSource === "passive" ? "badge-source-passive" : rawSource === "bootstrap" ? "badge-source-bootstrap" : "badge-source-live";
  statusVal.appendChild(el("span", "badge " + sourceClass, "Source: " + rawSource));
  statusVal.appendChild(el("span", "badge " + (hit.fx_status === "ok" ? "badge-dual" : "badge-warn"), "fx: " + (hit.fx_status || "unknown")));
  statusVal.appendChild(el("span", "badge " + (hit.alert_dispatched ? "badge-tier-1" : "badge-neutral"), hit.alert_dispatched ? "Alert Sent" : "No Alert"));
  statusRow.appendChild(statusVal);
  tech.appendChild(statusRow);

  const compRow = el("div", "meta-row");
  compRow.style.marginTop = "6px";
  compRow.appendChild(el("span", "meta-label", "Comparable IDs"));
  const comps = Array.isArray(hit.comparable_ids) ? hit.comparable_ids : [];
  if (comps.length === 0) {
    compRow.appendChild(el("span", "item-base", "None"));
  } else {
    const chips = el("div", "chip-list");
    comps.forEach((cid) => chips.appendChild(el("span", "chip mono", cid)));
    compRow.appendChild(chips);
  }
  tech.appendChild(compRow);
  metaCol.appendChild(tech);

  const wl = state.watchlistById.get(hit.search_id);
  const safeSearchUrl = wl ? safeHttpUrl(wl.search_url) : null;
  const safeDirectUrl = safeHttpUrl(hit.direct_trade_url);
  const safeBroadUrl = safeHttpUrl(hit.broad_seller_url);
  const showBroadUrl = Boolean(safeBroadUrl && safeBroadUrl !== safeDirectUrl);
  if (safeDirectUrl || showBroadUrl || safeSearchUrl) {
    const linkRow = el("div", "detail-links-row");
    if (safeDirectUrl) {
      linkRow.appendChild(makeExternalLink(safeDirectUrl, "Find Exact Listing ↗"));
    }
    if (showBroadUrl) {
      linkRow.appendChild(makeExternalLink(safeBroadUrl, "Broad Seller ↗"));
    }
    if (safeSearchUrl) {
      linkRow.appendChild(makeExternalLink(safeSearchUrl, "Open Watchlist Search ↗"));
    }
    metaCol.appendChild(linkRow);
  }

  panel.appendChild(metaCol);
  td.appendChild(panel);
  tr.appendChild(td);
  return tr;
}
