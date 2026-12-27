import { apiJson, copyText, el, safeHttpUrl, showToast } from "./api.js";
import { buildDesiredEditor, makeInfoTip } from "./desired_editor.js";
import { fmtExalt, fmtInt, fmtNum, fmtPctFraction, fmtTimestamp } from "./format.js";
import { fmtModeLabel, fmtModeTitle, humanizeBucketKey, watchlistHealthVerdict } from "./humanize.js";
import { buildMarketPriorStrip } from "./market_prior.js";
import { state, updateWatchlistState } from "./state.js";

const DRIVERS_TIP = "Spearman rank correlation between each mod and bucket-centered log-price residuals. Higher weight means a stronger price impact signal, not a causal guarantee.";
const MIN_SNR_TIP = "Minimum signal-to-noise ratio in bucket σ units required to alert, filtering noisy discounts in wide-spread markets.";
const MIN_GOLD_EFF_TIP = "Minimum exalt saved per 10k gold buyout fee required to alert (0 disables). Listings without gold fee data are unaffected.";
const ACCURACY_TIP = "Median cross-validated prediction error (CV MdAPE) — lower means tighter price estimates.";

const BUCKET_COLS = [
  { key: "bucket_key", label: "Bucket", cls: "", type: "str" },
  { key: "sample_count", label: "n", cls: "num", type: "num" },
  { key: "p20_exalt", label: "Floor (P20)", cls: "num", type: "num" },
  { key: "p50_exalt", label: "Typical (P50)", cls: "num", type: "num" },
  { key: "sold_24h", label: "Sold 24h", cls: "num", type: "num" },
  { key: "median_time_to_sell_hours", label: "Med TTS", cls: "num", type: "num" },
  { key: "median_clearing_exalt", label: "Clearing", cls: "num", type: "num" },
];

const isNum = (v) => typeof v === "number" && Number.isFinite(v);
const bucketSold24h = (b) => (b && isNum(b.sold_24h) && b.sold_24h > 0 ? b.sold_24h : 0);
const readTierCount = (counts, num) => counts[String(num)] ?? counts["t" + num] ?? counts["T" + num] ?? 0;

function fmtTts(hours) {
  if (!isNum(hours) || hours < 0) return "—";
  if (hours < 1) {
    const mins = Math.round(hours * 60);
    return mins >= 60 ? "1.0h" : mins + "m";
  }
  return (hours < 10 ? hours.toFixed(1) : Math.round(hours)) + "h";
}

function makeBtn(label, cls, onClick, title) {
  const btn = el("button", cls, label);
  btn.type = "button";
  if (title) btn.title = title;
  btn.addEventListener("click", () => onClick(btn));
  return btn;
}

function makeStatBox(label, valueText, titleText) {
  const box = el("div", "stat-box");
  const lbl = el("span", "meta-label", label);
  if (titleText) lbl.title = titleText;
  const valEl = el("span", "stat-val mono", valueText);
  valEl.title = titleText || valueText;
  box.append(lbl, valEl);
  return box;
}

function makeDrawer(summaryText, openByDefault, bodyNode, extraCls) {
  const details = el("details", "wl-drawer" + (extraCls ? " " + extraCls : ""));
  if (openByDefault) details.open = true;
  details.appendChild(el("summary", "wl-drawer-summary", summaryText));
  if (bodyNode) {
    const body = el("div", "wl-drawer-body");
    body.appendChild(bodyNode);
    details.appendChild(body);
  }
  return details;
}

function makeTierCol(makeInput, title, cls, discFrac, saveVal, defDisc, defSave) {
  const col = el("div", "tier-col");
  const disc = makeInput("Discount %", Number(((discFrac !== undefined ? discFrac : defDisc) * 100).toFixed(1)), "1");
  const save = makeInput("Min Savings (ex)", saveVal !== undefined ? saveVal : defSave, "1");
  col.append(el("div", "tier-col-title " + cls, title), disc.wrap, save.wrap);
  return { col, disc, save };
}

function withTip(inputPair, tipText) {
  const lbl = inputPair.wrap.querySelector("span");
  if (lbl) { lbl.classList.add("label-with-tip"); lbl.appendChild(makeInfoTip(tipText)); }
  return inputPair.wrap;
}

function estimatePriceSummary(wl, buckets) {
  let best = null, bestCount = -1;
  buckets.forEach((b) => {
    if (!b || (!isNum(b.p20_exalt) && !isNum(b.p50_exalt))) return;
    const cnt = Number(b.sample_count) || 0;
    if (cnt > bestCount) { bestCount = cnt; best = b; }
  });
  if (best) {
    const bLabel = humanizeBucketKey(best.bucket_key).label;
    const has20 = isNum(best.p20_exalt), has50 = isNum(best.p50_exalt);
    const text = has20 && has50 ? `${fmtNum(best.p20_exalt, 1)}–${fmtNum(best.p50_exalt, 1)} ex` : fmtExalt(has20 ? best.p20_exalt : best.p50_exalt);
    return { text, tip: `Largest bucket (${bLabel}, n=${bestCount}): P20 ${fmtExalt(best.p20_exalt)} / P50 ${fmtExalt(best.p50_exalt)}` };
  }
  const prior = wl.market_prior;
  if (prior && isNum(prior.primary_exalt)) {
    return { text: `~${fmtExalt(prior.primary_exalt)}`, tip: `Estimated from external market prior (${prior.source || "market"})` };
  }
  return { text: "—", tip: "No bucket price estimate or market prior available yet." };
}

function buildHeader(wl, cfg, deps) {
  const header = el("div", "wl-header");
  const titleBox = el("div", "wl-title-box");
  titleBox.appendChild(el("h3", "wl-title", wl.label || wl.item_name || wl.search_id));

  const sub = el("div", "wl-sub");
  sub.appendChild(el("span", "", wl.league || "—"));
  if (wl.instant_buyout_only) sub.appendChild(el("span", "badge badge-neutral", "instant buyout"));
  const fOnlyCnt = Array.isArray(cfg.focus_only_targets) ? cfg.focus_only_targets.length : 0;
  if (fOnlyCnt > 0) sub.appendChild(el("span", "badge badge-dual", `◎ Focus (${fOnlyCnt})`));
  else if (cfg.focus_mode === "only_desired") sub.appendChild(el("span", "badge badge-dual", "Focus Mode"));
  if (cfg.muted) sub.appendChild(el("span", "badge badge-warn", "muted"));
  sub.appendChild(makeBtn("Copy ID", "wl-copy-btn", () => copyText(wl.search_id, "search_id"), "Copy search_id: " + (wl.search_id || "")));
  const safeUrl = safeHttpUrl(wl.search_url);
  if (safeUrl) {
    const link = el("a", "trade-link", "Trade ↗");
    link.href = safeUrl; link.target = "_blank"; link.rel = "noopener noreferrer";
    sub.appendChild(link);
  }
  titleBox.appendChild(sub);

  const right = el("div", "wl-header-right");
  const verdict = watchlistHealthVerdict(wl);
  const pill = el("span", `health-pill health-${verdict.tone}`, verdict.label);
  pill.title = verdict.detail;
  right.append(pill, makeBtn("Re-Train", "btn btn-secondary btn-sm", (btn) => deps.retrainWatchlist(wl.search_id, btn), "Re-train pricing model from latest stored listings"));
  header.append(titleBox, right);
  return header;
}

function buildSummaryStrip(wl, buckets) {
  const strip = el("div", "wl-summary-strip");
  const samples = Number(wl.model_sample_count ?? wl.listing_count ?? 0) || 0;
  const priceEst = estimatePriceSummary(wl, buckets);
  const sold24hTotal = buckets.reduce((sum, b) => sum + bucketSold24h(b), 0);
  const accText = isNum(wl.cv_mdape) ? `±${fmtPctFraction(wl.cv_mdape)}` : "—";
  strip.append(
    makeStatBox("Samples", fmtInt(samples), "Listings included in this model/pool"),
    makeStatBox("Est. Price (P20–P50)", priceEst.text, priceEst.tip),
    makeStatBox("Sold 24h", fmtInt(sold24hTotal), "Total sold listings observed across buckets in 24h"),
    makeStatBox("Est. Accuracy", accText, ACCURACY_TIP),
    makeStatBox("Updated", fmtTimestamp(wl.last_bootstrapped_at), "Last bootstrap/refresh timestamp")
  );
  return strip;
}

function buildWarnings(wl) {
  const hasDrift = Boolean(wl.drift && wl.drift.drifted);
  const negWarnings = Array.isArray(wl.negative_mod_warnings) ? wl.negative_mod_warnings : [];
  if (!hasDrift && negWarnings.length === 0) return null;
  const warnBox = el("div", "wl-warnings");
  if (hasDrift) {
    const driftRow = el("div", "wl-drift-row");
    driftRow.appendChild(el("span", "badge badge-drift", "Drift Warning"));
    let driftText = wl.drift.reason || "Live below-P20 rate drifted from expected coverage.";
    if (isNum(wl.drift.below_p20_rate)) driftText += ` (below-P20: ${fmtPctFraction(wl.drift.below_p20_rate)}, n=${wl.drift.sample_count || 0})`;
    driftRow.appendChild(el("span", "", driftText));
    warnBox.appendChild(driftRow);
  }
  if (negWarnings.length > 0) {
    const negRow = el("div", "wl-neg-chips");
    negRow.appendChild(el("span", "meta-label", "Polarity Warnings"));
    negWarnings.forEach((warn) => negRow.appendChild(el("span", "badge badge-warn", String(warn))));
    warnBox.appendChild(negRow);
  }
  return warnBox;
}

function readBucketSortVal(b, key) {
  if (key === "bucket_key") return humanizeBucketKey(b.bucket_key).label.toLowerCase();
  if (key === "sold_24h") return bucketSold24h(b);
  const v = b ? b[key] : null;
  return isNum(v) ? v : null;
}

function buildBucketsDrawer(wl, buckets) {
  if (buckets.length === 0) return null;
  const tblWrap = el("div", "buckets-table-wrap");
  const tbl = el("table", "buckets-table");
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  const tbody = document.createElement("tbody");

  function renderTable() {
    const sortSpec = (state.bucketSort && state.bucketSort[wl.search_id]) || null;
    while (headRow.firstChild) headRow.removeChild(headRow.firstChild);
    BUCKET_COLS.forEach((col) => {
      const sorted = Boolean(sortSpec && sortSpec.col === col.key);
      const arrow = sorted ? (sortSpec.dir === "asc" ? " ▲" : " ▼") : "";
      const th = el("th", (col.cls ? col.cls + " " : "") + "sortable" + (sorted ? " sorted" : ""), col.label + arrow);
      th.tabIndex = 0;
      th.setAttribute("role", "button");
      th.setAttribute("aria-sort", sorted ? (sortSpec.dir === "asc" ? "ascending" : "descending") : "none");
      const toggle = () => {
        const cur = state.bucketSort[wl.search_id];
        const dir = cur && cur.col === col.key ? (cur.dir === "asc" ? "desc" : "asc") : (col.type === "str" ? "asc" : "desc");
        state.bucketSort[wl.search_id] = { col: col.key, dir };
        renderTable();
      };
      th.addEventListener("click", toggle);
      th.addEventListener("keydown", (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); toggle(); } });
      headRow.appendChild(th);
    });

    const ordered = buckets.slice();
    if (sortSpec && sortSpec.col) {
      const colMeta = BUCKET_COLS.find((c) => c.key === sortSpec.col);
      const mul = sortSpec.dir === "asc" ? 1 : -1;
      ordered.sort((a, b) => {
        const va = readBucketSortVal(a, sortSpec.col), vb = readBucketSortVal(b, sortSpec.col);
        if (va === null && vb === null) return 0;
        if (va === null) return 1;
        if (vb === null) return -1;
        return colMeta && colMeta.type === "str" ? va.localeCompare(vb) * mul : (va - vb) * mul;
      });
    }

    while (tbody.firstChild) tbody.removeChild(tbody.firstChild);
    ordered.forEach((b) => {
      const bRow = document.createElement("tr");
      const nameTd = el("td", "bucket-label-cell");
      nameTd.appendChild(el("span", "", humanizeBucketKey(b.bucket_key).label));
      if (isNum(b.confidence_score)) {
        const cb = b.confidence_band || (b.confidence_score >= 70 ? "high" : b.confidence_score >= 45 ? "medium" : "low");
        const pill = el("span", "badge mono " + (cb === "high" ? "badge-fit-high" : cb === "medium" ? "badge-fit-mid" : "badge-fit-low"), `${Math.round(b.confidence_score)}%`);
        pill.style.marginLeft = "6px"; pill.title = `Bucket confidence: ${Math.round(b.confidence_score)}% (${cb})`;
        nameTd.appendChild(pill);
      }
      if (b.bucket_key) nameTd.title = String(b.bucket_key);
      const soldText = b.verified_gone_24h > 0 ? `${bucketSold24h(b)} (${b.verified_gone_24h}v)` : String(bucketSold24h(b));
      bRow.append(
        nameTd, el("td", "num mono", fmtInt(Number(b.sample_count) || 0)),
        el("td", "num mono", fmtExalt(b.p20_exalt)), el("td", "num mono", fmtExalt(b.p50_exalt)),
        el("td", "num mono", soldText), el("td", "num mono", fmtTts(b.median_time_to_sell_hours)),
        el("td", "num mono", fmtExalt(b.median_clearing_exalt))
      );
      tbody.appendChild(bRow);
    });
  }

  renderTable();
  thead.appendChild(headRow);
  tbl.append(thead, tbody);
  tblWrap.appendChild(tbl);
  const details = makeDrawer(`Price Tiers & Buckets (${buckets.length})`, state.expandedBucketIds.has(wl.search_id), tblWrap, "buckets-details");
  details.addEventListener("toggle", () => {
    if (details.open) state.expandedBucketIds.add(wl.search_id);
    else state.expandedBucketIds.delete(wl.search_id);
  });
  return details;
}

function buildCheckbox(labelText, checked) {
  const label = el("label", "checkbox-label");
  const input = document.createElement("input");
  input.type = "checkbox";
  input.checked = Boolean(checked);
  label.append(input, el("span", "", labelText));
  return { label, input };
}

function buildThresholdForm(wl, cfg, deps) {
  const tiers = cfg.tiers || {};
  const form = el("form", "threshold-editor");
  const gridInputs = el("div", "threshold-grid");
  const t3 = makeTierCol(deps.makeThresholdInput, "Tier 3", "t3", tiers.t3_discount_pct, tiers.t3_abs_savings_exalt, 0.45, 60);
  const t2 = makeTierCol(deps.makeThresholdInput, "Tier 2", "t2", tiers.t2_discount_pct, tiers.t2_abs_savings_exalt, 0.30, 30);
  const t1 = makeTierCol(deps.makeThresholdInput, "Tier 1", "t1", tiers.t1_discount_pct, tiers.t1_abs_savings_exalt, 0.20, 10);
  gridInputs.append(t3.col, t2.col, t1.col);

  const extraGrid = el("div", "extra-config-grid-v2");
  const minSavings = deps.makeThresholdInput("Min Savings (ex)", cfg.min_savings_exalt ?? 10, "1");
  const minSnr = deps.makeThresholdInput("Min SNR (σ)", cfg.min_snr_sigma ?? 1.5, "0.1");
  const cooldown = deps.makeThresholdInput("Cooldown (sec)", cfg.alert_cooldown_sec ?? 0, "1");
  const minGoldEff = deps.makeThresholdInput("Min Ex / 10k Gold", cfg.min_exalt_per_10k_gold ?? 0, "1");
  const checkRow = el("div", "wl-checkbox-row");
  const passiveChk = buildCheckbox("Alert on Passive", cfg.alert_on_passive);
  const muteChk = buildCheckbox("Mute Watchlist", cfg.muted);
  checkRow.append(passiveChk.label, muteChk.label);
  extraGrid.append(minSavings.wrap, withTip(minSnr, MIN_SNR_TIP), cooldown.wrap, withTip(minGoldEff, MIN_GOLD_EFF_TIP), checkRow);

  const simPreview = el("div", "sim-preview mono");
  simPreview.hidden = true;
  const actions = el("div", "editor-actions");
  const statusMsg = el("span", "save-status", "Thresholds apply to future live hits");
  const saveBtn = el("button", "btn btn-primary btn-sm", "Save Thresholds");
  saveBtn.type = "submit";
  actions.append(statusMsg, saveBtn);
  form.append(gridInputs, extraGrid, simPreview, actions);

  const readDraft = () => {
    const vals = [t3.disc, t3.save, t2.disc, t2.save, t1.disc, t1.save, minSavings, minSnr, cooldown, minGoldEff].map((x) => Number(x.input.value));
    if (vals.some((n) => !Number.isFinite(n) || n < 0)) return null;
    return {
      tiers: Object.assign({}, tiers, { t3_discount_pct: vals[0] / 100, t3_abs_savings_exalt: vals[1], t2_discount_pct: vals[2] / 100, t2_abs_savings_exalt: vals[3], t1_discount_pct: vals[4] / 100, t1_abs_savings_exalt: vals[5] }),
      min_savings_exalt: vals[6], min_snr_sigma: vals[7], alert_cooldown_sec: Math.round(vals[8]), min_exalt_per_10k_gold: vals[9],
      alert_on_passive: Boolean(passiveChk.input.checked), muted: Boolean(muteChk.input.checked),
    };
  };

  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const draft = readDraft();
    if (!draft) { statusMsg.className = "save-status err"; statusMsg.textContent = "All values must be non-negative numbers."; return; }
    saveBtn.disabled = true; saveBtn.textContent = "Saving...";
    try {
      const updated = await apiJson("/api/watchlists/" + encodeURIComponent(wl.search_id) + "/config", { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(draft) });
      updateWatchlistState(updated);
      showToast("Saved thresholds for " + (updated.label || updated.search_id), "ok");
      deps.onSaved();
    } catch (err) {
      statusMsg.className = "save-status err"; statusMsg.textContent = "Error: " + err.message;
      showToast("Failed to save thresholds: " + err.message, "err");
      saveBtn.disabled = false; saveBtn.textContent = "Save Thresholds";
    }
  });

  const simBtn = makeBtn("Simulate", "btn btn-secondary btn-sm", async (btn) => {
    const draft = readDraft();
    if (!draft) { simPreview.hidden = false; simPreview.className = "sim-preview err mono"; simPreview.textContent = "All threshold values must be non-negative numbers."; return; }
    btn.disabled = true; btn.textContent = "Simulating...";
    try {
      const res = await apiJson("/api/watchlists/" + encodeURIComponent(wl.search_id) + "/simulate", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ tiers: draft.tiers, min_savings_exalt: draft.min_savings_exalt, min_snr_sigma: draft.min_snr_sigma }) });
      const c = res.tier_counts || {};
      simPreview.hidden = false; simPreview.className = "sim-preview mono";
      simPreview.textContent = `Would alert ${res.would_alert_total} times (T3: ${readTierCount(c, 3)}, T2: ${readTierCount(c, 2)}, T1: ${readTierCount(c, 1)})`;
      if (isNum(res.evaluated)) simPreview.title = `Evaluated ${res.evaluated} stored live_events`;
    } catch (err) {
      simPreview.hidden = false; simPreview.className = "sim-preview err mono"; simPreview.textContent = "Simulation failed: " + err.message;
      showToast("Simulation failed: " + err.message, "err");
    } finally { btn.disabled = false; btn.textContent = "Simulate"; }
  });
  const deleteBtn = makeBtn("Delete", "btn btn-danger btn-sm", (btn) => deps.deleteWatchlist(wl, btn));
  const actionBar = el("div", "wl-action-bar");
  actionBar.append(simBtn, deleteBtn);
  form.appendChild(actionBar);
  return form;
}

function buildAdvancedStats(wl) {
  const mode = wl.model_mode || "pareto_only";
  const wrap = el("div", "wl-adv-wrap");
  const grid = el("div", "wl-adv-grid");
  grid.append(
    makeStatBox("CV MdAPE", fmtPctFraction(wl.cv_mdape)), makeStatBox("CV Coverage", fmtPctFraction(wl.cv_coverage)),
    makeStatBox("Skill Score", fmtNum(wl.cv_skill_score, 3)), makeStatBox("OOF σ", fmtNum(wl.oof_sigma, 3)),
    makeStatBox("Pinball Loss", fmtNum(wl.cv_pinball_loss, 2)), makeStatBox("Model Mode", `${fmtModeLabel(mode)} (${mode})`, fmtModeTitle(mode))
  );
  const idRow = el("div", "wl-adv-id-row");
  const idVal = el("code", "wl-adv-id mono", wl.search_id || "—");
  idVal.title = wl.search_id || "";
  const rbBtn = makeBtn("Rollback Model", "wl-copy-btn", async (btn) => {
    btn.disabled = true;
    try {
      await apiJson("/api/watchlists/" + encodeURIComponent(wl.search_id) + "/model/rollback", { method: "POST" });
      showToast("Rolled back to previous champion model", "ok");
    } catch (err) { showToast("Rollback unavailable: " + err.message, "err"); } finally { btn.disabled = false; }
  }, "Restore previous champion .pkl model if available");
  idRow.append(el("span", "meta-label", "Raw Search ID"), idVal, makeBtn("Copy", "wl-copy-btn", () => copyText(wl.search_id, "search_id")), rbBtn);
  wrap.append(grid, idRow);
  return wrap;
}

function buildTopDriversRow(wl) {
  const row = el("div", "wl-drivers-row");
  const head = el("span", "label-with-tip");
  head.append(el("span", "meta-label", "Top Price Drivers"), makeInfoTip(DRIVERS_TIP));
  row.appendChild(head);
  const drivers = Array.isArray(wl.top_drivers) ? wl.top_drivers : [];
  if (drivers.length === 0) row.appendChild(el("span", "wl-drivers-note", "Spearman weights shown in Suggestions tab."));
  else drivers.slice(0, 4).forEach((d) => row.appendChild(el("span", "badge badge-neutral mono", (d && (d.label || d.stat_hash)) || String(d))));
  return row;
}

export function buildWatchlistCard(wl, deps) {
  const card = el("article", "wl-card");
  const cfg = wl.config || {};
  const buckets = Array.isArray(wl.buckets) ? wl.buckets : [];
  card.appendChild(buildHeader(wl, cfg, deps));
  const warnBox = buildWarnings(wl);
  if (warnBox) card.appendChild(warnBox);
  const priorStrip = buildMarketPriorStrip(wl.market_prior);
  if (priorStrip) card.appendChild(priorStrip);
  card.append(buildSummaryStrip(wl, buckets), buildTopDriversRow(wl));

  const drawers = el("div", "wl-drawers");
  const bucketsDrawer = buildBucketsDrawer(wl, buckets);
  if (bucketsDrawer) drawers.appendChild(bucketsDrawer);
  const prefsCount = Array.isArray(cfg.desired_prefs) ? cfg.desired_prefs.length : 0;
  drawers.append(
    makeDrawer(prefsCount > 0 ? `Desired Mods & Fit Rules (${prefsCount})` : "Desired Mods & Fit Rules", false, buildDesiredEditor(wl, deps.onSaved)),
    makeDrawer("Alert Thresholds & Actions", false, buildThresholdForm(wl, cfg, deps)),
    makeDrawer("Advanced Model Stats", false, buildAdvancedStats(wl))
  );
  card.appendChild(drawers);
  return card;
}
