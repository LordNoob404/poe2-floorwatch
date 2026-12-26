import { apiJson, el, safeHttpUrl, showToast } from "./api.js";
import { buildDesiredEditor, makeInfoTip } from "./desired_editor.js";
import { fmtExalt, fmtNum, fmtPctFraction, fmtTimestamp } from "./format.js";
import { buildMarketPriorStrip } from "./market_prior.js";
import { state, updateWatchlistState } from "./state.js";

const DRIVERS_TIP = "Spearman rank correlation between each mod and bucket-centered log-price residuals. Higher weight means a stronger price impact signal, not a causal guarantee.";
const MIN_SNR_TIP = "Minimum signal-to-noise ratio in bucket σ units required to alert, filtering noisy discounts in wide-spread markets.";
const MIN_GOLD_EFF_TIP = "Minimum exalt saved per 10k gold buyout fee required to alert (0 disables). Listings without gold fee data are unaffected.";

function bucketSold24h(b) {
  const v = b && b.sold_24h;
  return typeof v === "number" && Number.isFinite(v) && v > 0 ? v : 0;
}

function fmtTts(hours) {
  if (typeof hours !== "number" || !Number.isFinite(hours) || hours < 0) return "—";
  if (hours < 1) {
    const mins = Math.round(hours * 60);
    return mins >= 60 ? "1.0h" : mins + "m";
  }
  return (hours < 10 ? hours.toFixed(1) : Math.round(hours)) + "h";
}

function makeStatBox(label, valueText, wide) {
  const box = el("div", wide ? "stat-box stat-box-wide" : "stat-box");
  const valEl = el("span", "stat-val mono", valueText);
  valEl.title = valueText;
  box.append(el("span", "meta-label", label), valEl);
  return box;
}

function makeTierCol(makeInput, title, cls, discFrac, saveVal, defDisc, defSave) {
  const col = el("div", "tier-col");
  const disc = makeInput("Discount %", Number(((discFrac !== undefined ? discFrac : defDisc) * 100).toFixed(1)), "1");
  const save = makeInput("Min Savings (ex)", saveVal !== undefined ? saveVal : defSave, "1");
  col.append(el("div", "tier-col-title " + cls, title), disc.wrap, save.wrap);
  return { col, disc, save };
}

function readTierCount(counts, num) {
  return counts[String(num)] ?? counts["t" + num] ?? counts["T" + num] ?? 0;
}

function buildHeader(wl, cfg) {
  const header = el("div", "wl-header");
  const titleBox = el("div");
  titleBox.appendChild(el("h3", "wl-title", wl.label || wl.search_id));

  const sub = el("div", "wl-sub");
  sub.appendChild(el("span", "", wl.league || "—"));
  sub.appendChild(el("span", "mono", wl.search_id));
  if (wl.instant_buyout_only) {
    sub.appendChild(el("span", "badge badge-neutral", "instant buyout"));
  }
  if (cfg.muted) {
    sub.appendChild(el("span", "badge badge-warn", "muted"));
  }
  const safeUrl = safeHttpUrl(wl.search_url);
  if (safeUrl) {
    const link = el("a", "trade-link", "Trade ↗");
    link.href = safeUrl;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    sub.appendChild(link);
  }
  titleBox.appendChild(sub);
  header.appendChild(titleBox);

  const headerBadges = el("div", "wl-action-group");
  if (wl.drift && wl.drift.drifted) {
    const driftBadge = el("span", "badge badge-drift", "DRIFT");
    if (wl.drift.reason) {
      driftBadge.title = wl.drift.reason;
    }
    headerBadges.appendChild(driftBadge);
  }
  const mode = wl.model_mode || "pareto_only";
  headerBadges.appendChild(
    el("span", "badge " + (mode === "dual" ? "badge-dual" : "badge-pareto"), mode)
  );
  header.appendChild(headerBadges);
  return header;
}

function buildWarnings(wl) {
  const hasDrift = Boolean(wl.drift && wl.drift.drifted);
  const negWarnings = Array.isArray(wl.negative_mod_warnings) ? wl.negative_mod_warnings : [];
  if (!hasDrift && negWarnings.length === 0) {
    return null;
  }
  const warnBox = el("div", "wl-warnings");
  if (hasDrift) {
    const driftRow = el("div", "wl-drift-row");
    driftRow.appendChild(el("span", "badge badge-drift", "Drift Warning"));
    let driftText = wl.drift.reason || "Live below-P20 rate drifted from expected coverage.";
    if (typeof wl.drift.below_p20_rate === "number" && Number.isFinite(wl.drift.below_p20_rate)) {
      driftText += ` (below-P20: ${fmtPctFraction(wl.drift.below_p20_rate)}, n=${wl.drift.sample_count || 0})`;
    }
    driftRow.appendChild(el("span", "", driftText));
    warnBox.appendChild(driftRow);
  }
  if (negWarnings.length > 0) {
    const negRow = el("div", "wl-neg-chips");
    negRow.appendChild(el("span", "meta-label", "Polarity Warnings"));
    negWarnings.forEach(function (warn) {
      negRow.appendChild(el("span", "badge badge-warn", String(warn)));
    });
    warnBox.appendChild(negRow);
  }
  return warnBox;
}

function buildBucketsSection(wl) {
  const buckets = Array.isArray(wl.buckets) ? wl.buckets : [];
  if (buckets.length === 0) {
    return null;
  }
  const details = el("details", "buckets-details");
  details.open = state.expandedBucketIds.has(wl.search_id);
  details.addEventListener("toggle", function () {
    if (details.open) {
      state.expandedBucketIds.add(wl.search_id);
    } else {
      state.expandedBucketIds.delete(wl.search_id);
    }
  });
  details.appendChild(el("summary", "buckets-summary", `Buckets Breakdown (${buckets.length})`));

  const tblWrap = el("div", "buckets-table-wrap");
  const tbl = el("table", "buckets-table");
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  [
    ["bucket_key", ""],
    ["n", "num"],
    ["P20", "num"],
    ["P50", "num"],
    ["σ", "num"],
    ["Sold 24h", "num"],
    ["Med TTS", "num"],
    ["Clearing", "num"],
  ].forEach(function ([label, cls]) {
    headRow.appendChild(el("th", cls, label));
  });
  thead.appendChild(headRow);
  tbl.appendChild(thead);

  const tbody = document.createElement("tbody");
  buckets.forEach(function (b) {
    const bRow = document.createElement("tr");
    bRow.appendChild(el("td", "mono", b.bucket_key || "—"));
    bRow.appendChild(el("td", "num mono", String(b.sample_count !== undefined ? b.sample_count : 0)));
    bRow.appendChild(el("td", "num mono", fmtExalt(b.p20_exalt)));
    bRow.appendChild(el("td", "num mono", fmtExalt(b.p50_exalt)));
    bRow.appendChild(el("td", "num mono", fmtNum(b.oof_sigma, 3)));
    bRow.appendChild(el("td", "num mono", String(bucketSold24h(b))));
    bRow.appendChild(el("td", "num mono", fmtTts(b.median_time_to_sell_hours)));
    bRow.appendChild(el("td", "num mono", fmtExalt(b.median_clearing_exalt)));
    tbody.appendChild(bRow);
  });
  tbl.appendChild(tbody);
  tblWrap.appendChild(tbl);
  details.appendChild(tblWrap);
  return details;
}

function buildCheckbox(labelText, checked) {
  const label = el("label", "checkbox-label");
  const input = document.createElement("input");
  input.type = "checkbox";
  input.checked = Boolean(checked);
  label.appendChild(input);
  label.appendChild(el("span", "", labelText));
  return { label: label, input: input };
}

function buildThresholdForm(wl, cfg, deps) {
  const tiers = cfg.tiers || {};
  const form = el("form", "threshold-editor");
  const gridInputs = el("div", "threshold-grid");
  const t3 = makeTierCol(deps.makeThresholdInput, "Tier 3", "t3", tiers.t3_discount_pct, tiers.t3_abs_savings_exalt, 0.45, 60);
  const t2 = makeTierCol(deps.makeThresholdInput, "Tier 2", "t2", tiers.t2_discount_pct, tiers.t2_abs_savings_exalt, 0.30, 30);
  const t1 = makeTierCol(deps.makeThresholdInput, "Tier 1", "t1", tiers.t1_discount_pct, tiers.t1_abs_savings_exalt, 0.20, 10);
  gridInputs.append(t3.col, t2.col, t1.col);
  form.appendChild(gridInputs);

  const extraGrid = el("div", "extra-config-grid-v2");
  const minSavingsInput = deps.makeThresholdInput("Min Savings (ex)", cfg.min_savings_exalt ?? 10, "1");
  const minSnrInput = deps.makeThresholdInput("Min SNR (σ)", cfg.min_snr_sigma ?? 1.5, "0.1");
  const snrLbl = minSnrInput.wrap.querySelector("span");
  if (snrLbl) { snrLbl.classList.add("label-with-tip"); snrLbl.appendChild(makeInfoTip(MIN_SNR_TIP)); }
  const cooldownInput = deps.makeThresholdInput("Cooldown (sec)", cfg.alert_cooldown_sec ?? 0, "1");
  const minGoldEffInput = deps.makeThresholdInput("Min Ex / 10k Gold", cfg.min_exalt_per_10k_gold ?? 0, "1");
  const goldLbl = minGoldEffInput.wrap.querySelector("span");
  if (goldLbl) { goldLbl.classList.add("label-with-tip"); goldLbl.appendChild(makeInfoTip(MIN_GOLD_EFF_TIP)); }
  const checkRow = el("div", "wl-checkbox-row");
  const passiveChk = buildCheckbox("Alert on Passive", cfg.alert_on_passive);
  const muteChk = buildCheckbox("Mute Watchlist", cfg.muted);
  checkRow.append(passiveChk.label, muteChk.label);
  extraGrid.append(minSavingsInput.wrap, minSnrInput.wrap, cooldownInput.wrap, minGoldEffInput.wrap, checkRow);
  form.appendChild(extraGrid);

  const simPreview = el("div", "sim-preview mono");
  simPreview.hidden = true;
  form.appendChild(simPreview);

  const actions = el("div", "editor-actions");
  const statusMsg = el("span", "save-status", "Thresholds apply to future live hits");
  const saveBtn = el("button", "btn btn-primary btn-sm", "Save Thresholds");
  saveBtn.type = "submit";
  actions.appendChild(statusMsg);
  actions.appendChild(saveBtn);
  form.appendChild(actions);

  function readDraftConfig() {
    const vals = [
      Number(t3.disc.input.value),
      Number(t3.save.input.value),
      Number(t2.disc.input.value),
      Number(t2.save.input.value),
      Number(t1.disc.input.value),
      Number(t1.save.input.value),
      Number(minSavingsInput.input.value),
      Number(minSnrInput.input.value),
      Number(cooldownInput.input.value),
      Number(minGoldEffInput.input.value),
    ];
    if (vals.some(function (n) { return !Number.isFinite(n) || n < 0; })) {
      return null;
    }
    return {
      tiers: Object.assign({}, tiers, {
        t3_discount_pct: vals[0] / 100,
        t3_abs_savings_exalt: vals[1],
        t2_discount_pct: vals[2] / 100,
        t2_abs_savings_exalt: vals[3],
        t1_discount_pct: vals[4] / 100,
        t1_abs_savings_exalt: vals[5],
      }),
      min_savings_exalt: vals[6],
      min_snr_sigma: vals[7],
      alert_cooldown_sec: Math.round(vals[8]),
      min_exalt_per_10k_gold: vals[9],
      alert_on_passive: Boolean(passiveChk.input.checked),
      muted: Boolean(muteChk.input.checked),
    };
  }

  form.addEventListener("submit", async function (ev) {
    ev.preventDefault();
    const draft = readDraftConfig();
    if (!draft) {
      statusMsg.className = "save-status err";
      statusMsg.textContent = "All values must be non-negative numbers.";
      return;
    }
    saveBtn.disabled = true;
    saveBtn.textContent = "Saving...";
    statusMsg.className = "save-status";
    statusMsg.textContent = "Saving...";
    try {
      const updated = await apiJson("/api/watchlists/" + encodeURIComponent(wl.search_id) + "/config", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(draft),
      });
      updateWatchlistState(updated);
      showToast("Saved thresholds for " + (updated.label || updated.search_id), "ok");
      deps.onSaved();
    } catch (err) {
      statusMsg.className = "save-status err";
      statusMsg.textContent = "Error: " + err.message;
      showToast("Failed to save thresholds: " + err.message, "err");
      saveBtn.disabled = false;
      saveBtn.textContent = "Save Thresholds";
    }
  });

  // Lifecycle Action Bar (Re-Train, Simulate, Delete)
  const actionBar = el("div", "wl-action-bar");
  const leftActions = el("div", "wl-action-group");
  const retrainBtn = el("button", "btn btn-secondary btn-sm", "Re-Train");
  retrainBtn.type = "button";
  retrainBtn.addEventListener("click", function () {
    deps.retrainWatchlist(wl.search_id, retrainBtn);
  });

  const simBtn = el("button", "btn btn-secondary btn-sm", "Simulate");
  simBtn.type = "button";
  simBtn.addEventListener("click", async function () {
    const draft = readDraftConfig();
    if (!draft) {
      simPreview.hidden = false;
      simPreview.className = "sim-preview err mono";
      simPreview.textContent = "All threshold values must be non-negative numbers.";
      return;
    }
    simBtn.disabled = true;
    simBtn.textContent = "Simulating...";
    try {
      const res = await apiJson("/api/watchlists/" + encodeURIComponent(wl.search_id) + "/simulate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          tiers: draft.tiers,
          min_savings_exalt: draft.min_savings_exalt,
          min_snr_sigma: draft.min_snr_sigma,
        }),
      });
      const counts = res.tier_counts || {};
      simPreview.hidden = false;
      simPreview.className = "sim-preview mono";
      simPreview.textContent =
        `Would alert ${res.would_alert_total} times (T3: ${readTierCount(counts, 3)}, T2: ${readTierCount(counts, 2)}, T1: ${readTierCount(counts, 1)})`;
      if (typeof res.evaluated === "number") {
        simPreview.title = `Evaluated ${res.evaluated} stored live_events`;
      }
    } catch (err) {
      simPreview.hidden = false;
      simPreview.className = "sim-preview err mono";
      simPreview.textContent = "Simulation failed: " + err.message;
      showToast("Simulation failed: " + err.message, "err");
    } finally {
      simBtn.disabled = false;
      simBtn.textContent = "Simulate";
    }
  });

  leftActions.appendChild(retrainBtn);
  leftActions.appendChild(simBtn);

  const deleteBtn = el("button", "btn btn-danger btn-sm", "Delete");
  deleteBtn.type = "button";
  deleteBtn.addEventListener("click", function () {
    deps.deleteWatchlist(wl, deleteBtn);
  });

  actionBar.appendChild(leftActions);
  actionBar.appendChild(deleteBtn);
  form.appendChild(actionBar);
  return form;
}

function buildTopDriversRow(wl) {
  const row = el("div", "wl-drivers-row");
  const head = el("span", "label-with-tip");
  head.append(el("span", "meta-label", "Top Price Drivers"), makeInfoTip(DRIVERS_TIP));
  row.appendChild(head);
  const drivers = Array.isArray(wl.top_drivers) ? wl.top_drivers : [];
  if (drivers.length === 0) {
    row.appendChild(el("span", "wl-drivers-note", "Spearman weights shown in Suggestions tab."));
  } else {
    drivers.slice(0, 4).forEach((d) => row.appendChild(el("span", "badge badge-neutral mono", (d && (d.label || d.stat_hash)) || String(d))));
  }
  return row;
}

export function buildWatchlistCard(wl, deps) {
  const card = el("article", "wl-card");
  const cfg = wl.config || {};
  card.appendChild(buildHeader(wl, cfg));

  const warnBox = buildWarnings(wl);
  if (warnBox) {
    card.appendChild(warnBox);
  }
  const priorStrip = buildMarketPriorStrip(wl.market_prior);
  if (priorStrip) card.appendChild(priorStrip);

  const stats = el("div", "wl-stats");
  const samples = wl.model_sample_count ?? wl.listing_count ?? 0;
  const buckets = Array.isArray(wl.buckets) ? wl.buckets : [];
  const sold24hTotal = buckets.reduce(function (sum, b) {
    return sum + bucketSold24h(b);
  }, 0);
  [
    ["Samples", String(samples), false],
    ["CV MdAPE", fmtPctFraction(wl.cv_mdape), false],
    ["CV Coverage", fmtPctFraction(wl.cv_coverage), false],
    ["Skill Score", fmtNum(wl.cv_skill_score, 3), false],
    ["OOF σ", fmtNum(wl.oof_sigma, 3), false],
    ["Pinball Loss", fmtNum(wl.cv_pinball_loss, 2), false],
    ["Sold 24h", String(sold24hTotal), false],
    ["Bootstrapped", fmtTimestamp(wl.last_bootstrapped_at), true],
  ].forEach(function ([label, val, wide]) {
    stats.appendChild(makeStatBox(label, val, wide));
  });
  card.appendChild(stats);

  const bucketsSection = buildBucketsSection(wl);
  if (bucketsSection) {
    card.appendChild(bucketsSection);
  }

  card.appendChild(buildTopDriversRow(wl));
  card.appendChild(buildDesiredEditor(wl, deps.onSaved));
  card.appendChild(buildThresholdForm(wl, cfg, deps));
  return card;
}
