(function () {
  "use strict";

  const hasModuleExports = typeof module !== "undefined" && module.exports;
  if (!hasModuleExports && globalThis.__floorwatchContentLoaded) return;

  const ext = typeof browser !== "undefined" ? browser : typeof chrome !== "undefined" ? chrome : null;
  const STYLE_ID = "floorwatch-badge-styles";
  const BADGE_CLASS = "floorwatch-pill";
  const MAX_CACHED_HITS = 500;
  const SELECTOR_MISS_DELAY_MS = 2000;
  const SELECTOR_MISS_THROTTLE_MS = 60000;
  const cachedHits = new Map();
  let observer = null;
  let rafPending = false;
  let lastSelectorMissAt = -Infinity;
  let selectorMissTimer = null;

  function ensureStyles() {
    if (typeof document === "undefined" || document.getElementById(STYLE_ID)) return;
    const style = document.createElement("style");
    style.id = STYLE_ID;
    style.textContent = [
      `.${BADGE_CLASS} { display: inline-flex; align-items: center; gap: 4px; padding: 2px 7px; margin: 2px 6px; border-radius: 999px; border: 1px solid #475569; background: #0f172a; color: #cbd5e1; font: 600 11px/1.35 system-ui, -apple-system, sans-serif; letter-spacing: 0.02em; white-space: nowrap; vertical-align: middle; box-shadow: 0 1px 2px rgba(0, 0, 0, 0.45); pointer-events: auto; }`,
      `.${BADGE_CLASS}.fw-t3 { background: #422006; border-color: #f59e0b; color: #fde68a; }`,
      `.${BADGE_CLASS}.fw-t2 { background: #052e16; border-color: #10b981; color: #a7f3d0; }`,
      `.${BADGE_CLASS}.fw-t1 { background: #0c4a6e; border-color: #38bdf8; color: #bae6fd; }`,
      `.${BADGE_CLASS}.fw-t0 { background: #1e293b; border-color: #64748b; color: #cbd5e1; }`,
    ].join("\n");
    (document.head || document.documentElement).appendChild(style);
  }

  function formatNumber(val, decimals = 1) {
    if (typeof val !== "number" || !Number.isFinite(val)) {
      return null;
    }
    return val.toFixed(decimals);
  }

  function formatBadgeText(hit) {
    const tier = typeof hit.tier === "number" ? hit.tier : 0;
    const parts = [`T${tier}`];

    if (hit.fx_status && hit.fx_status !== "ok") {
      parts.push(`FX:${hit.fx_status}`);
      return parts.join(" ");
    }

    if (typeof hit.discount_pct === "number" && Number.isFinite(hit.discount_pct)) {
      const pct = Math.round(hit.discount_pct * 100);
      if (pct > 0) parts[0] = `T${tier} -${pct}%`;
      else if (pct < 0) parts[0] = `T${tier} +${Math.abs(pct)}%`;
    }
    if (typeof hit.deal_score === "number" && Number.isFinite(hit.deal_score) && hit.deal_score > 0) {
      parts.push(`Score ${Math.round(hit.deal_score)}`);
    }
    if (typeof hit.player_fit_score === "number" && Number.isFinite(hit.player_fit_score)) {
      parts.push(`Fit ${Math.round(hit.player_fit_score)}%`);
    }
    if (
      typeof hit.socketed_value_exalt === "number" &&
      Number.isFinite(hit.socketed_value_exalt) &&
      hit.socketed_value_exalt > 0 &&
      typeof hit.net_price_exalt === "number" &&
      Number.isFinite(hit.net_price_exalt)
    ) {
      const netLabel = Math.abs(hit.net_price_exalt) < 10 ? hit.net_price_exalt.toFixed(1) : Math.round(hit.net_price_exalt);
      parts.push(`net ${netLabel} ex`);
    }
    if (typeof hit.roll_top_pct === "number" && Number.isFinite(hit.roll_top_pct)) {
      const rollLabel = hit.roll_top_pct < 1 ? hit.roll_top_pct.toFixed(1) : Math.round(hit.roll_top_pct);
      parts.push(`${hit.focus_mode_active ? "◎ " : ""}Top ${rollLabel}%`);
    } else if (hit.focus_mode_active) {
      parts.push("◎ Focus");
    }
    if (typeof hit.listing_age_hours === "number" && Number.isFinite(hit.listing_age_hours)) {
      const h = Math.max(0, hit.listing_age_hours);
      parts.push(h < 1 ? `${Math.round(h * 60)}m` : h < 48 ? `${Math.round(h)}h` : `${Math.round(h / 24)}d`);
    }

    return parts.join(" | ");
  }

  function formatTooltip(hit) {
    const lines = [
      `PoE2 FloorWatch — Tier ${hit.tier ?? 0} (${hit.mode || "pareto_only"})`,
      `Listed: ${hit.listed_raw || "?"}${hit.listed_exalt != null ? ` (${formatNumber(hit.listed_exalt)} ex)` : ""}`,
    ];
    if (hit.effective_floor_exalt != null) {
      lines.push(`Effective Floor: ${formatNumber(hit.effective_floor_exalt)} ex`);
    }
    if (hit.pareto_floor_exalt != null) {
      lines.push(`Pareto Floor: ${formatNumber(hit.pareto_floor_exalt)} ex`);
    }
    if (hit.pareto_soft) {
      lines.push(`Soft Pareto: yes (utility-ball fallback)`);
    }
    if (hit.pareto_outlier_trimmed) {
      lines.push(`Outlier Trimmed: yes (low outlier excluded)`);
    }
    if (hit.model_floor_exalt != null) {
      lines.push(`Model Floor: ${formatNumber(hit.model_floor_exalt)} ex`);
    }
    if (hit.model_median_exalt != null && Number.isFinite(hit.model_median_exalt)) {
      lines.push(`Fair Value (P50): ${formatNumber(hit.model_median_exalt)} ex`);
    }
    if (typeof hit.spread_ratio === "number" && Number.isFinite(hit.spread_ratio)) {
      lines.push(`Spread: ${formatNumber(hit.spread_ratio * 100)}%`);
    }
    if (typeof hit.snr_sigma === "number" && Number.isFinite(hit.snr_sigma)) {
      lines.push(`SNR: ${formatNumber(hit.snr_sigma)}σ`);
    }
    if (hit.abs_savings_exalt != null) {
      lines.push(`Savings: ${formatNumber(hit.abs_savings_exalt)} ex`);
    }
    if (typeof hit.deal_score === "number" && Number.isFinite(hit.deal_score)) {
      lines.push(`Deal Score: ${formatNumber(hit.deal_score, 0)}/100`);
    }
    if (typeof hit.player_fit_score === "number" && Number.isFinite(hit.player_fit_score)) {
      lines.push(`Player Fit: ${formatNumber(hit.player_fit_score, 0)}%`);
    }
    if (typeof hit.desired_roll_top_pct === "number" && Number.isFinite(hit.desired_roll_top_pct)) {
      lines.push(`Desired Roll Top: ${formatNumber(hit.desired_roll_top_pct)}%`);
    }
    if (typeof hit.meets_desired_mins === "boolean") {
      lines.push(`Meets Desired Mins: ${hit.meets_desired_mins ? "yes" : "no"}`);
    }
    if (hit.focus_mode_active) {
      lines.push("Focus Mode: active (selected stat(s) + Vaal/runes only)");
    }
    if (typeof hit.socketed_value_exalt === "number" && Number.isFinite(hit.socketed_value_exalt) && hit.socketed_value_exalt > 0) {
      lines.push(`Socketed Rune Value: ${formatNumber(hit.socketed_value_exalt)} ex`);
      if (typeof hit.net_price_exalt === "number" && Number.isFinite(hit.net_price_exalt)) {
        lines.push(`Net Price: ${formatNumber(hit.net_price_exalt)} ex`);
      }
    }
    if (typeof hit.expected_profit_exalt === "number" && Number.isFinite(hit.expected_profit_exalt)) {
      lines.push(`Expected Profit (P50): ${formatNumber(hit.expected_profit_exalt)} ex`);
    }
    if (typeof hit.fee_gold === "number" && Number.isFinite(hit.fee_gold)) {
      let feeLine = `Gold Fee: ${hit.fee_gold.toLocaleString()}`;
      if (typeof hit.exalt_per_10k_gold === "number" && Number.isFinite(hit.exalt_per_10k_gold)) {
        feeLine += ` | Ex/10k Gold: ${formatNumber(hit.exalt_per_10k_gold)}`;
      }
      lines.push(feeLine);
    } else if (typeof hit.exalt_per_10k_gold === "number" && Number.isFinite(hit.exalt_per_10k_gold)) {
      lines.push(`Ex/10k Gold: ${formatNumber(hit.exalt_per_10k_gold)}`);
    }
    if (hit.roll_top_pct != null) {
      lines.push(`Roll Rank: Top ${formatNumber(hit.roll_top_pct)}%`);
    }
    if (typeof hit.weighted_roll_top_pct === "number" && Number.isFinite(hit.weighted_roll_top_pct)) {
      lines.push(`Weighted Roll: Top ${formatNumber(hit.weighted_roll_top_pct)}%`);
    }
    if (hit.fx_status && hit.fx_status !== "ok") {
      lines.push(`FX Status: ${hit.fx_status}`);
    }
    if (typeof hit.listing_age_hours === "number" && Number.isFinite(hit.listing_age_hours)) {
      const h = Math.max(0, hit.listing_age_hours);
      const ageStr = h < 1 ? `${Math.round(h * 60)}m ago` : h < 48 ? `${h.toFixed(1)}h ago` : `${(h / 24).toFixed(1)}d ago`;
      lines.push(`Listed: ${ageStr}`);
    }
    const flags = [];
    if (hit.identified === false) flags.push("Unidentified");
    if (hit.corrupted) flags.push("Corrupted");
    if (hit.granted_skill_level > 0) flags.push(`Skill Lv.${hit.granted_skill_level}`);
    if (hit.quality > 0) flags.push(`+${hit.quality}% Qual`);
    if (flags.length > 0) {
      lines.push(flags.join(" | "));
    }
    return lines.join("\n");
  }

  function tierClass(tier) {
    if (tier >= 3) return "fw-t3";
    if (tier === 2) return "fw-t2";
    if (tier === 1) return "fw-t1";
    return "fw-t0";
  }

  function escapeId(id) {
    if (typeof CSS !== "undefined" && typeof CSS.escape === "function") {
      return CSS.escape(id);
    }
    return id.replace(/["\\]/g, "\\$&");
  }

  function cacheHit(hit) {
    if (!hit || typeof hit.listing_id !== "string" || !hit.listing_id) {
      return;
    }
    if (cachedHits.has(hit.listing_id)) {
      cachedHits.delete(hit.listing_id);
    }
    cachedHits.set(hit.listing_id, hit);
    if (cachedHits.size > MAX_CACHED_HITS) {
      const oldestKey = cachedHits.keys().next().value;
      cachedHits.delete(oldestKey);
    }
  }

  function applyBadgeToRow(row, hit) {
    if (!row || !hit || typeof hit.listing_id !== "string" || !hit.listing_id) {
      return false;
    }

    let badge =
      row.querySelector(`[data-floorwatch-id="${escapeId(hit.listing_id)}"]`) ||
      row.querySelector("[data-floorwatch-id]");
    if (!badge) {
      badge = document.createElement("span");
      badge.dataset.floorwatchId = hit.listing_id;

      // Read-only injection: never touch or wrap interactive buttons.
      const mount = row.querySelector(".itemHeader") || row.querySelector(".middle") || row;
      mount.appendChild(badge);
    } else if (badge.dataset.floorwatchId !== hit.listing_id) {
      badge.dataset.floorwatchId = hit.listing_id;
    }

    const tier = typeof hit.tier === "number" ? hit.tier : 0;
    const nextClass = `${BADGE_CLASS} ${tierClass(tier)}`;
    const nextText = formatBadgeText(hit);
    const nextTitle = formatTooltip(hit);

    if (badge.className !== nextClass) {
      badge.className = nextClass;
    }
    if (badge.textContent !== nextText) {
      badge.textContent = nextText;
    }
    if (badge.title !== nextTitle) {
      badge.title = nextTitle;
    }
    return true;
  }

  function applyBadge(hit) {
    if (typeof document === "undefined" || !hit || typeof hit.listing_id !== "string" || !hit.listing_id) {
      return false;
    }

    const row = document.querySelector(`[data-id="${escapeId(hit.listing_id)}"]`);
    if (!row) {
      return false;
    }
    return applyBadgeToRow(row, hit);
  }

  function scheduleReapply() {
    if (rafPending || cachedHits.size === 0) {
      return;
    }
    rafPending = true;
    const run = () => {
      rafPending = false;
      if (cachedHits.size === 0) {
        return;
      }
      ensureStyles();
      const rows = document.querySelectorAll("[data-id]");
      for (const row of rows) {
        const hit = cachedHits.get(row.dataset.id);
        if (hit) {
          applyBadgeToRow(row, hit);
        }
      }
    };
    if (typeof requestAnimationFrame === "function") {
      requestAnimationFrame(run);
    } else {
      setTimeout(run, 16);
    }
  }

  function ensureObserver() {
    if (observer || typeof document === "undefined" || typeof MutationObserver !== "function") {
      return;
    }
    const target = document.body || document.documentElement;
    if (!target) {
      return;
    }
    observer = new MutationObserver((mutations) => {
      if (cachedHits.size === 0) {
        return;
      }
      let relevant = false;
      for (const mutation of mutations) {
        if (mutation.type === "attributes") {
          relevant = true;
          break;
        }
        if (mutation.addedNodes && mutation.addedNodes.length > 0) {
          for (const node of mutation.addedNodes) {
            if (
              node.nodeType === 1 &&
              !node.hasAttribute("data-floorwatch-id") &&
              (node.hasAttribute("data-id") ||
                (typeof node.querySelector === "function" && node.querySelector("[data-id]")))
            ) {
              relevant = true;
              break;
            }
          }
        }
        if (relevant) {
          break;
        }
      }
      if (relevant) {
        scheduleReapply();
      }
    });
    observer.observe(target, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["data-id"],
    });
  }

  function scheduleSelectorMissCheck(results, opts) {
    if (!Array.isArray(results) || results.length === 0) return false;
    const doc = opts && opts.document ? opts.document : typeof document !== "undefined" ? document : null;
    if (!doc || typeof doc.querySelector !== "function") return false;
    const runtime = opts && "runtime" in opts ? opts.runtime : ext && ext.runtime ? ext.runtime : null;
    const warn = opts && typeof opts.warn === "function" ? opts.warn : console.warn.bind(console);
    const nowFn = opts && typeof opts.now === "function" ? opts.now : Date.now;
    const setTimer = opts && typeof opts.setTimeout === "function" ? opts.setTimeout : setTimeout;
    const clearTimer = opts && typeof opts.clearTimeout === "function" ? opts.clearTimeout : typeof clearTimeout === "function" ? clearTimeout : null;
    const delayMs = opts && typeof opts.delayMs === "number" ? opts.delayMs : SELECTOR_MISS_DELAY_MS;
    const throttleMs = opts && typeof opts.throttleMs === "number" ? opts.throttleMs : SELECTOR_MISS_THROTTLE_MS;
    if (opts && opts.reset) {
      lastSelectorMissAt = -Infinity;
      if (selectorMissTimer !== null && typeof selectorMissTimer !== "boolean" && clearTimer) clearTimer(selectorMissTimer);
      selectorMissTimer = null;
    }
    if (selectorMissTimer !== null || nowFn() - lastSelectorMissAt < throttleMs) return false;
    let fired = false;
    selectorMissTimer = true;
    const handle = setTimer(() => {
      fired = true;
      selectorMissTimer = null;
      const matched = results.some(
        (hit) => hit && typeof hit.listing_id === "string" && hit.listing_id && doc.querySelector(`[data-id="${escapeId(hit.listing_id)}"]`)
      );
      if (matched) return;
      const firedAt = nowFn();
      if (firedAt - lastSelectorMissAt < throttleMs) return;
      lastSelectorMissAt = firedAt;
      const sampleId = (results[0] && results[0].listing_id) || "";
      warn(`[FloorWatch] Selector miss: 0 DOM rows matched ${results.length} result(s) (sampleId=${sampleId})`);
      if (runtime && typeof runtime.sendMessage === "function") {
        try {
          const res = runtime.sendMessage({ type: "CONTENT_SELECTOR_MISS", count: results.length, sampleId });
          if (res && typeof res.catch === "function") res.catch(() => {});
        } catch (_err) {
          // Best-effort telemetry must never break the content script.
        }
      }
    }, delayMs);
    if (!fired) selectorMissTimer = handle == null ? true : handle;
    return true;
  }

  function applyBadges(results) {
    if (!Array.isArray(results) || results.length === 0) return 0;
    ensureStyles();
    ensureObserver();
    let matched = 0;
    for (const hit of results) {
      cacheHit(hit);
      if (applyBadge(hit)) matched += 1;
    }
    if (matched === 0) scheduleSelectorMissCheck(results);
    return matched;
  }

  if (!globalThis.__floorwatchContentLoaded) {
    globalThis.__floorwatchContentLoaded = true;
    if (ext && ext.runtime && ext.runtime.onMessage) {
      ext.runtime.onMessage.addListener((message) => {
        if (message && message.type === "SCORE_BADGES" && Array.isArray(message.results)) applyBadges(message.results);
      });
    }
    ensureObserver();
  }

  if (hasModuleExports) {
    module.exports = { formatBadgeText, formatTooltip, tierClass, applyBadges, scheduleSelectorMissCheck };
  }
})();
