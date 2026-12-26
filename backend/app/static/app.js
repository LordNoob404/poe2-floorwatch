(function () {
  "use strict";

  const MAX_FEED_EVENTS = 250;
  const BROWSER_ALERTS_KEY = "poe2_floorwatch_browser_alerts";

  function loadBrowserAlertsPref() {
    try {
      return window.localStorage.getItem(BROWSER_ALERTS_KEY) === "1";
    } catch (_err) {
      return false;
    }
  }

  function saveBrowserAlertsPref(enabled) {
    try {
      window.localStorage.setItem(BROWSER_ALERTS_KEY, enabled ? "1" : "0");
    } catch (_err) {
      // ignore storage errors
    }
  }

  const state = {
    watchlists: [],
    watchlistById: new Map(),
    events: [],
    filterSearchId: "",
    filterMinTier: 0,
    expandedKeys: new Set(),
    expandedBucketIds: new Set(),
    muted: false,
    browserAlerts: loadBrowserAlertsPref(),
    audioCtx: null,
    fx: null,
    sse: null,
    reconnectTimer: null,
    reconnectAttempt: 0,
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) {
      node.className = className;
    }
    if (text !== undefined && text !== null) {
      node.textContent = String(text);
    }
    return node;
  }

  function safeHttpUrl(raw) {
    if (!raw || typeof raw !== "string") {
      return null;
    }
    try {
      const parsed = new URL(raw);
      if (parsed.protocol === "https:" || parsed.protocol === "http:") {
        return parsed.href;
      }
      return null;
    } catch (_err) {
      return null;
    }
  }

  function fmtNum(value, digits) {
    if (typeof value !== "number" || !Number.isFinite(value)) {
      return "—";
    }
    return value.toFixed(digits === undefined ? 1 : digits);
  }

  function fmtExalt(value) {
    if (typeof value !== "number" || !Number.isFinite(value)) {
      return "—";
    }
    return value.toFixed(1) + " ex";
  }

  function fmtPctFraction(value) {
    if (typeof value !== "number" || !Number.isFinite(value)) {
      return "—";
    }
    return (value * 100).toFixed(1) + "%";
  }

  function fmtSigma(value) {
    if (typeof value !== "number" || !Number.isFinite(value)) {
      return "—";
    }
    return value.toFixed(2) + "σ";
  }

  function fmtInt(value) {
    if (typeof value !== "number" || !Number.isFinite(value)) {
      return "—";
    }
    return Math.round(value).toLocaleString();
  }

  function fmtDealScore(value) {
    if (typeof value !== "number" || !Number.isFinite(value)) {
      return "—";
    }
    return Math.round(value) + "/100";
  }

  function dealScoreBadgeClass(value) {
    if (typeof value !== "number" || !Number.isFinite(value)) {
      return "badge-deal-low";
    }
    if (value >= 75) {
      return "badge-deal-high";
    }
    if (value >= 50) {
      return "badge-deal-mid";
    }
    return "badge-deal-low";
  }

  function fmtTopPct(value) {
    if (typeof value !== "number" || !Number.isFinite(value)) {
      return "—";
    }
    return "Top " + value.toFixed(1) + "%";
  }

  function fmtSignedExalt(value) {
    if (typeof value !== "number" || !Number.isFinite(value)) {
      return "—";
    }
    return (value > 0 ? "+" : "") + value.toFixed(1) + " ex";
  }

  function fmtTimeShort(iso) {
    if (!iso) {
      return "—";
    }
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) {
      return String(iso).slice(11, 19) || String(iso);
    }
    return d.toLocaleTimeString([], { hour12: false });
  }

  function fmtTimestamp(iso) {
    if (!iso) {
      return "never";
    }
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) {
      return String(iso);
    }
    return d.toLocaleString([], {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    });
  }

  function hitKey(hit) {
    return `${hit.search_id || ""}:${hit.listing_id || ""}:${hit.listed_raw || ""}`;
  }

  function showToast(message, kind, action) {
    const container = document.getElementById("toast-container");
    if (!container) {
      return;
    }
    const toast = el("div", "toast" + (kind ? " " + kind : ""));
    if (action && action.label && typeof action.onClick === "function") {
      const row = el("div", "toast-row");
      row.appendChild(el("span", "", message));
      const btn = el("button", "toast-action-btn", action.label);
      btn.type = "button";
      btn.addEventListener("click", function () {
        if (toast.parentNode) {
          toast.parentNode.removeChild(toast);
        }
        action.onClick();
      });
      row.appendChild(btn);
      toast.appendChild(row);
    } else {
      toast.textContent = String(message);
    }
    container.appendChild(toast);
    const delayMs = action ? 6500 : 3400;
    window.setTimeout(function () {
      if (toast.parentNode) {
        toast.parentNode.removeChild(toast);
      }
    }, delayMs);
  }

  async function apiJson(url, options) {
    const resp = await fetch(url, options);
    if (!resp.ok) {
      let detail = "";
      try {
        detail = await resp.text();
      } catch (_err) {
        detail = "";
      }
      throw new Error(`HTTP ${resp.status}${detail ? ": " + detail.slice(0, 140) : ""}`);
    }
    return resp.json();
  }

  function setConnectionState(kind, label) {
    const badge = document.getElementById("conn-badge");
    const text = document.getElementById("conn-label");
    if (!badge || !text) {
      return;
    }
    badge.className = "status-pill status-" + kind;
    text.textContent = label;
  }

  /* FX Rates Bar */
  function renderFx(snapshot) {
    state.fx = snapshot || null;
    const leagueEl = document.getElementById("fx-league");
    const divEl = document.getElementById("fx-divine");
    const chaosEl = document.getElementById("fx-chaos");
    const exaltEl = document.getElementById("fx-exalt");
    const providerEl = document.getElementById("fx-provider");
    const staleEl = document.getElementById("fx-stale");

    if (!snapshot) {
      leagueEl.textContent = "—";
      divEl.textContent = "—";
      chaosEl.textContent = "—";
      exaltEl.textContent = "1.0 ex";
      providerEl.textContent = "no provider";
      staleEl.className = "status-pill status-stale";
      staleEl.textContent = "Unavailable";
      return;
    }

    const rates = snapshot.rates || {};
    leagueEl.textContent = snapshot.league || "—";
    divEl.textContent = rates.divine !== undefined ? fmtExalt(rates.divine) : "—";
    chaosEl.textContent = rates.chaos !== undefined ? fmtExalt(rates.chaos) : "—";
    exaltEl.textContent = rates.exalted !== undefined ? fmtExalt(rates.exalted) : "1.0 ex";
    providerEl.textContent = snapshot.provider || "unknown";

    if (snapshot.stale) {
      staleEl.className = "status-pill status-stale";
      staleEl.textContent = "Stale";
    } else {
      staleEl.className = "status-pill status-ok";
      staleEl.textContent = "Fresh";
    }
    staleEl.title = snapshot.fetched_at ? "Fetched: " + snapshot.fetched_at : "";
  }

  async function loadFx() {
    try {
      const league = state.fx && state.fx.league ? state.fx.league : "";
      const url = league ? "/api/fx?league=" + encodeURIComponent(league) : "/api/fx";
      const data = await apiJson(url);
      renderFx(data);
    } catch (err) {
      renderFx(null);
      showToast("Failed to load FX rates: " + err.message, "err");
    }
  }

  async function refreshFx() {
    const btn = document.getElementById("btn-refresh-fx");
    btn.disabled = true;
    btn.textContent = "Refreshing...";
    try {
      const league = state.fx && state.fx.league ? state.fx.league : null;
      const data = await apiJson("/api/fx/refresh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ league: league }),
      });
      renderFx(data);
      showToast("FX rates refreshed (" + (data.provider || "ok") + ")", "ok");
    } catch (err) {
      showToast("FX refresh failed: " + err.message, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "Refresh FX";
    }
  }

  /* Audio Controls */
  function renderMuteButton() {
    const btn = document.getElementById("btn-mute");
    if (!btn) {
      return;
    }
    btn.setAttribute("aria-pressed", state.muted ? "true" : "false");
    if (state.muted) {
      btn.textContent = "Muted";
      btn.classList.add("btn-muted-active");
    } else {
      btn.textContent = "Mute";
      btn.classList.remove("btn-muted-active");
    }
  }

  async function loadAlertStatus() {
    try {
      const data = await apiJson("/api/alerts/status");
      state.muted = Boolean(data.muted);
      renderMuteButton();
    } catch (err) {
      showToast("Failed to load alert status: " + err.message, "err");
    }
  }

  async function toggleMute() {
    const nextMuted = !state.muted;
    const btn = document.getElementById("btn-mute");
    btn.disabled = true;
    try {
      const data = await apiJson("/api/alerts/mute", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ muted: nextMuted }),
      });
      state.muted = Boolean(data.muted);
      renderMuteButton();
      showToast(state.muted ? "Alerts muted" : "Alerts unmuted", "ok");
    } catch (err) {
      showToast("Failed to update mute state: " + err.message, "err");
    } finally {
      btn.disabled = false;
    }
  }

  async function testAlert(tier) {
    try {
      const data = await apiJson("/api/alerts/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tier: tier }),
      });
      showToast(`Played Tier ${tier} alert (${data.sound})`, "ok");
    } catch (err) {
      showToast(`Audio test T${tier} failed: ` + err.message, "err");
    }
  }

  function playBrowserChime(tier) {
    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) {
        return;
      }
      if (!state.audioCtx) {
        state.audioCtx = new AudioCtx();
      }
      const ctx = state.audioCtx;
      if (ctx.state === "suspended" && typeof ctx.resume === "function") {
        ctx.resume().catch(function () {});
      }
      const now = ctx.currentTime;
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      const freqMap = { 1: 523.25, 2: 659.25, 3: 880.0 };
      const durMap = { 1: 0.16, 2: 0.24, 3: 0.4 };
      osc.type = tier >= 3 ? "triangle" : "sine";
      osc.frequency.setValueAtTime(freqMap[tier] || 523.25, now);
      gain.gain.setValueAtTime(0.08, now);
      gain.gain.exponentialRampToValueAtTime(0.001, now + (durMap[tier] || 0.2));
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now);
      osc.stop(now + (durMap[tier] || 0.2));
    } catch (_err) {
      // ignore Web Audio failures (e.g. autoplay policy)
    }
  }

  function maybeTriggerBrowserAlert(hit) {
    if (!state.browserAlerts || !hit) {
      return;
    }
    const tier = Number(hit.tier) || 0;
    if (tier < 1 || !hit.alert_dispatched) {
      return;
    }
    playBrowserChime(tier);
    if (typeof window.Notification !== "undefined" && window.Notification.permission === "granted") {
      try {
        const parts = [];
        if (hit.listed_raw) {
          parts.push(hit.listed_raw);
        }
        if (typeof hit.discount_pct === "number" && Number.isFinite(hit.discount_pct)) {
          parts.push(fmtPctFraction(hit.discount_pct) + " off");
        }
        if (typeof hit.deal_score === "number" && Number.isFinite(hit.deal_score)) {
          parts.push("Score " + fmtDealScore(hit.deal_score));
        }
        new window.Notification(`[T${tier}] ${hit.item_name || "Deal Alert"}`, {
          body: parts.join(" • ") || "New floorwatch alert",
        });
      } catch (_err) {
        // ignore Notification errors
      }
    }
  }

  /* Watchlists */
  function syncWatchlistFilterOptions() {
    const select = document.getElementById("filter-watchlist");
    if (!select) {
      return;
    }
    const current = state.filterSearchId;
    while (select.firstChild) {
      select.removeChild(select.firstChild);
    }
    const allOpt = el("option", "", "All watchlists");
    allOpt.value = "";
    select.appendChild(allOpt);

    state.watchlists.forEach(function (wl) {
      const opt = el("option", "", wl.label || wl.search_id);
      opt.value = wl.search_id;
      select.appendChild(opt);
    });

    const exists = state.watchlists.some(function (wl) {
      return wl.search_id === current;
    });
    select.value = exists ? current : "";
    if (!exists && current) {
      state.filterSearchId = "";
    }
  }

  function makeThresholdInput(labelText, value, step) {
    const wrap = el("label", "input-label");
    wrap.appendChild(el("span", "", labelText));
    const input = el("input", "num-input");
    input.type = "number";
    input.step = step || "0.5";
    input.min = "0";
    input.value = String(value);
    wrap.appendChild(input);
    return { wrap: wrap, input: input };
  }

  function updateWatchlistState(updated) {
    if (!updated || !updated.search_id) {
      return;
    }
    const idx = state.watchlists.findIndex(function (item) {
      return item.search_id === updated.search_id;
    });
    if (idx >= 0) {
      state.watchlists[idx] = updated;
    } else {
      state.watchlists.push(updated);
    }
    state.watchlistById.set(updated.search_id, updated);
  }

  async function retrainWatchlist(searchId, btn) {
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Training...";
    }
    try {
      const res = await apiJson(
        "/api/watchlists/" + encodeURIComponent(searchId) + "/retrain",
        { method: "POST" }
      );
      const mdapeText =
        typeof res.cv_mdape === "number" && Number.isFinite(res.cv_mdape)
          ? `, MdAPE ${fmtPctFraction(res.cv_mdape)}`
          : "";
      showToast(
        `Retrained ${searchId}: ${res.model_mode} (${res.sample_count} samples${mdapeText})`,
        "ok"
      );
      await loadWatchlists();
    } catch (err) {
      showToast("Re-train failed: " + err.message, "err");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "Re-Train";
      }
    }
  }

  async function deleteWatchlist(wl, btn) {
    const label = wl.label || wl.search_id;
    if (!window.confirm(`Delete watchlist "${label}" (${wl.search_id}) and its stored data?`)) {
      return;
    }
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Deleting...";
    }
    try {
      await apiJson("/api/watchlists/" + encodeURIComponent(wl.search_id), {
        method: "DELETE",
      });
      state.watchlists = state.watchlists.filter(function (item) {
        return item.search_id !== wl.search_id;
      });
      state.watchlistById.delete(wl.search_id);
      state.expandedBucketIds.delete(wl.search_id);
      syncWatchlistFilterOptions();
      renderWatchlists();
      await loadEvents();
      showToast("Deleted watchlist " + label, "ok");
    } catch (err) {
      showToast("Delete failed: " + err.message, "err");
      if (btn) {
        btn.disabled = false;
        btn.textContent = "Delete";
      }
    }
  }

  async function toggleModPolarity(hit, mod, btn) {
    const wl = state.watchlistById.get(hit.search_id);
    if (!wl || !mod.stat_hash) {
      return;
    }
    const cfg = wl.config || {};
    const existing = cfg.polarity_overrides || {};
    const current = existing[mod.stat_hash] === "lower" ? "lower" : "higher";
    const nextPolarity = current === "higher" ? "lower" : "higher";
    const merged = Object.assign({}, existing);
    merged[mod.stat_hash] = nextPolarity;

    btn.disabled = true;
    try {
      const updated = await apiJson(
        "/api/watchlists/" + encodeURIComponent(hit.search_id) + "/config",
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ polarity_overrides: merged }),
        }
      );
      updateWatchlistState(updated);
      renderWatchlists();
      renderFeed();
      showToast(
        `Set ${mod.label || mod.stat_hash} polarity to ${nextPolarity}`,
        "ok",
        {
          label: "Retrain now",
          onClick: function () {
            retrainWatchlist(hit.search_id, null);
          },
        }
      );
    } catch (err) {
      showToast("Failed to update polarity: " + err.message, "err");
      btn.disabled = false;
    }
  }

  function renderWatchlists() {
    const grid = document.getElementById("watchlists-grid");
    const countEl = document.getElementById("watchlist-count");
    countEl.textContent =
      state.watchlists.length + (state.watchlists.length === 1 ? " watchlist" : " watchlists");

    while (grid.firstChild) {
      grid.removeChild(grid.firstChild);
    }

    if (state.watchlists.length === 0) {
      grid.appendChild(
        el(
          "div",
          "empty-state",
          "No watchlists bootstrapped yet. Open a PoE2 trade search with the extension to begin."
        )
      );
      return;
    }

    state.watchlists.forEach(function (wl) {
      const card = el("article", "wl-card");
      const cfg = wl.config || {};
      const tiers = cfg.tiers || {};

      // Header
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
      card.appendChild(header);

      // Drift & Negative Mod Polarity warnings
      const hasDrift = Boolean(wl.drift && wl.drift.drifted);
      const negWarnings = Array.isArray(wl.negative_mod_warnings)
        ? wl.negative_mod_warnings
        : [];
      if (hasDrift || negWarnings.length > 0) {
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
        card.appendChild(warnBox);
      }

      // Stats grid
      const stats = el("div", "wl-stats");
      const s1 = el("div", "stat-box");
      s1.appendChild(el("span", "meta-label", "Samples"));
      const sampleCount =
        wl.model_sample_count !== null && wl.model_sample_count !== undefined
          ? wl.model_sample_count
          : wl.listing_count || 0;
      s1.appendChild(el("span", "stat-val mono", String(sampleCount)));
      stats.appendChild(s1);

      const s2 = el("div", "stat-box");
      s2.appendChild(el("span", "meta-label", "CV MdAPE"));
      s2.appendChild(el("span", "stat-val mono", fmtPctFraction(wl.cv_mdape)));
      stats.appendChild(s2);

      const sCov = el("div", "stat-box");
      sCov.appendChild(el("span", "meta-label", "CV Coverage"));
      sCov.appendChild(el("span", "stat-val mono", fmtPctFraction(wl.cv_coverage)));
      stats.appendChild(sCov);

      const sSkill = el("div", "stat-box");
      sSkill.appendChild(el("span", "meta-label", "Skill Score"));
      sSkill.appendChild(el("span", "stat-val mono", fmtNum(wl.cv_skill_score, 3)));
      stats.appendChild(sSkill);

      const sOof = el("div", "stat-box");
      sOof.appendChild(el("span", "meta-label", "OOF σ"));
      sOof.appendChild(el("span", "stat-val mono", fmtNum(wl.oof_sigma, 3)));
      stats.appendChild(sOof);

      const s3 = el("div", "stat-box");
      s3.appendChild(el("span", "meta-label", "Pinball Loss"));
      s3.appendChild(el("span", "stat-val mono", fmtNum(wl.cv_pinball_loss, 2)));
      stats.appendChild(s3);

      const s4 = el("div", "stat-box stat-box-wide");
      s4.appendChild(el("span", "meta-label", "Bootstrapped"));
      s4.appendChild(el("span", "stat-val mono", fmtTimestamp(wl.last_bootstrapped_at)));
      stats.appendChild(s4);
      card.appendChild(stats);

      // Expandable Buckets Breakdown Table
      const buckets = Array.isArray(wl.buckets) ? wl.buckets : [];
      if (buckets.length > 0) {
        const details = el("details", "buckets-details");
        details.open = state.expandedBucketIds.has(wl.search_id);
        details.addEventListener("toggle", function () {
          if (details.open) {
            state.expandedBucketIds.add(wl.search_id);
          } else {
            state.expandedBucketIds.delete(wl.search_id);
          }
        });
        details.appendChild(
          el("summary", "buckets-summary", `Buckets Breakdown (${buckets.length})`)
        );

        const tblWrap = el("div", "buckets-table-wrap");
        const tbl = el("table", "buckets-table");
        const thead = document.createElement("thead");
        const headRow = document.createElement("tr");
        headRow.appendChild(el("th", "", "bucket_key"));
        headRow.appendChild(el("th", "num", "n"));
        headRow.appendChild(el("th", "num", "P20"));
        headRow.appendChild(el("th", "num", "P50"));
        headRow.appendChild(el("th", "num", "σ"));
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
          tbody.appendChild(bRow);
        });
        tbl.appendChild(tbody);
        tblWrap.appendChild(tbl);
        details.appendChild(tblWrap);
        card.appendChild(details);
      }

      // Inline threshold editor
      const form = el("form", "threshold-editor");
      const gridInputs = el("div", "threshold-grid");

      const t3Col = el("div", "tier-col");
      t3Col.appendChild(el("div", "tier-col-title t3", "Tier 3"));
      const t3Disc = makeThresholdInput(
        "Discount %",
        Number(((tiers.t3_discount_pct !== undefined ? tiers.t3_discount_pct : 0.45) * 100).toFixed(1)),
        "1"
      );
      const t3Save = makeThresholdInput(
        "Min Savings (ex)",
        tiers.t3_abs_savings_exalt !== undefined ? tiers.t3_abs_savings_exalt : 60,
        "1"
      );
      t3Col.appendChild(t3Disc.wrap);
      t3Col.appendChild(t3Save.wrap);

      const t2Col = el("div", "tier-col");
      t2Col.appendChild(el("div", "tier-col-title t2", "Tier 2"));
      const t2Disc = makeThresholdInput(
        "Discount %",
        Number(((tiers.t2_discount_pct !== undefined ? tiers.t2_discount_pct : 0.30) * 100).toFixed(1)),
        "1"
      );
      const t2Save = makeThresholdInput(
        "Min Savings (ex)",
        tiers.t2_abs_savings_exalt !== undefined ? tiers.t2_abs_savings_exalt : 30,
        "1"
      );
      t2Col.appendChild(t2Disc.wrap);
      t2Col.appendChild(t2Save.wrap);

      const t1Col = el("div", "tier-col");
      t1Col.appendChild(el("div", "tier-col-title t1", "Tier 1"));
      const t1Disc = makeThresholdInput(
        "Discount %",
        Number(((tiers.t1_discount_pct !== undefined ? tiers.t1_discount_pct : 0.20) * 100).toFixed(1)),
        "1"
      );
      const t1Save = makeThresholdInput(
        "Min Savings (ex)",
        tiers.t1_abs_savings_exalt !== undefined ? tiers.t1_abs_savings_exalt : 10,
        "1"
      );
      t1Col.appendChild(t1Disc.wrap);
      t1Col.appendChild(t1Save.wrap);

      gridInputs.appendChild(t3Col);
      gridInputs.appendChild(t2Col);
      gridInputs.appendChild(t1Col);
      form.appendChild(gridInputs);

      const extraGrid = el("div", "extra-config-grid-v2");
      const minSavingsInput = makeThresholdInput(
        "Min Savings (ex)",
        cfg.min_savings_exalt !== undefined ? cfg.min_savings_exalt : 10,
        "1"
      );
      const minSnrInput = makeThresholdInput(
        "Min SNR (σ)",
        cfg.min_snr_sigma !== undefined ? cfg.min_snr_sigma : 1.5,
        "0.1"
      );
      const cooldownInput = makeThresholdInput(
        "Cooldown (sec)",
        cfg.alert_cooldown_sec !== undefined ? cfg.alert_cooldown_sec : 0,
        "1"
      );

      const checkRow = el("div", "wl-checkbox-row");
      const passiveLabel = el("label", "checkbox-label");
      const passiveCheckbox = document.createElement("input");
      passiveCheckbox.type = "checkbox";
      passiveCheckbox.checked = Boolean(cfg.alert_on_passive);
      passiveLabel.appendChild(passiveCheckbox);
      passiveLabel.appendChild(el("span", "", "Alert on Passive"));

      const muteLabel = el("label", "checkbox-label");
      const muteCheckbox = document.createElement("input");
      muteCheckbox.type = "checkbox";
      muteCheckbox.checked = Boolean(cfg.muted);
      muteLabel.appendChild(muteCheckbox);
      muteLabel.appendChild(el("span", "", "Mute Watchlist"));

      checkRow.appendChild(passiveLabel);
      checkRow.appendChild(muteLabel);

      extraGrid.appendChild(minSavingsInput.wrap);
      extraGrid.appendChild(minSnrInput.wrap);
      extraGrid.appendChild(cooldownInput.wrap);
      extraGrid.appendChild(checkRow);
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
        const t3d = Number(t3Disc.input.value);
        const t3s = Number(t3Save.input.value);
        const t2d = Number(t2Disc.input.value);
        const t2s = Number(t2Save.input.value);
        const t1d = Number(t1Disc.input.value);
        const t1s = Number(t1Save.input.value);
        const minSavings = Number(minSavingsInput.input.value);
        const minSnr = Number(minSnrInput.input.value);
        const cooldownSec = Number(cooldownInput.input.value);

        if (
          [t3d, t3s, t2d, t2s, t1d, t1s, minSavings, minSnr, cooldownSec].some(function (n) {
            return !Number.isFinite(n) || n < 0;
          })
        ) {
          return null;
        }
        return {
          tiers: Object.assign({}, tiers, {
            t3_discount_pct: t3d / 100,
            t3_abs_savings_exalt: t3s,
            t2_discount_pct: t2d / 100,
            t2_abs_savings_exalt: t2s,
            t1_discount_pct: t1d / 100,
            t1_abs_savings_exalt: t1s,
          }),
          min_savings_exalt: minSavings,
          min_snr_sigma: minSnr,
          alert_cooldown_sec: Math.round(cooldownSec),
          alert_on_passive: Boolean(passiveCheckbox.checked),
          muted: Boolean(muteCheckbox.checked),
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
          const updated = await apiJson(
            "/api/watchlists/" + encodeURIComponent(wl.search_id) + "/config",
            {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(draft),
            }
          );
          updateWatchlistState(updated);
          showToast("Saved thresholds for " + (updated.label || updated.search_id), "ok");
          renderWatchlists();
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
        retrainWatchlist(wl.search_id, retrainBtn);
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
          const res = await apiJson(
            "/api/watchlists/" + encodeURIComponent(wl.search_id) + "/simulate",
            {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                tiers: draft.tiers,
                min_savings_exalt: draft.min_savings_exalt,
                min_snr_sigma: draft.min_snr_sigma,
              }),
            }
          );
          const counts = res.tier_counts || {};
          const t3n = counts["3"] !== undefined ? counts["3"] : counts.t3 !== undefined ? counts.t3 : counts.T3 || 0;
          const t2n = counts["2"] !== undefined ? counts["2"] : counts.t2 !== undefined ? counts.t2 : counts.T2 || 0;
          const t1n = counts["1"] !== undefined ? counts["1"] : counts.t1 !== undefined ? counts.t1 : counts.T1 || 0;
          simPreview.hidden = false;
          simPreview.className = "sim-preview mono";
          simPreview.textContent =
            `Would alert ${res.would_alert_total} times (T3: ${t3n}, T2: ${t2n}, T1: ${t1n})`;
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
        deleteWatchlist(wl, deleteBtn);
      });

      actionBar.appendChild(leftActions);
      actionBar.appendChild(deleteBtn);
      form.appendChild(actionBar);

      card.appendChild(form);
      grid.appendChild(card);
    });
  }

  async function loadWatchlists() {
    try {
      const data = await apiJson("/api/watchlists");
      state.watchlists = Array.isArray(data) ? data : [];
      state.watchlistById = new Map();
      state.watchlists.forEach(function (wl) {
        state.watchlistById.set(wl.search_id, wl);
      });
      syncWatchlistFilterOptions();
      renderWatchlists();
    } catch (err) {
      showToast("Failed to load watchlists: " + err.message, "err");
    }
  }

  /* Live Anomaly Feed */
  function eventMatchesFilter(hit) {
    if (state.filterSearchId && hit.search_id !== state.filterSearchId) {
      return false;
    }
    if ((hit.tier || 0) < state.filterMinTier) {
      return false;
    }
    return true;
  }

  function buildModRow(mod, hit) {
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
        if (hi > lo) {
          fillPct = ((Number(mod.value) - lo) / (hi - lo)) * 100;
        } else {
          fillPct = 100;
        }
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

  function buildDiagBox(label, valueText) {
    const box = el("div", "diag-box");
    box.appendChild(el("span", "meta-label", label));
    box.appendChild(el("span", "diag-val mono", valueText));
    return box;
  }

  function buildDetailRow(hit) {
    const tr = el("tr", "detail-row");
    const td = el("td");
    td.colSpan = 11;

    const panel = el("div", "detail-panel");

    // Left: Mod roll bars
    const modCol = el("div");
    modCol.appendChild(el("h4", "detail-section-title", "Mod Rolls"));
    const mods = Array.isArray(hit.mod_summary) ? hit.mod_summary : [];
    if (mods.length === 0) {
      modCol.appendChild(el("div", "item-base", "No mod roll breakdown available for this hit."));
    } else {
      const modList = el("div", "mod-list");
      mods.forEach(function (mod) {
        modList.appendChild(buildModRow(mod, hit));
      });
      modCol.appendChild(modList);
    }
    panel.appendChild(modCol);

    // Right: Bucket & metadata
    const metaCol = el("div", "meta-grid");
    metaCol.appendChild(el("h4", "detail-section-title", "Scoring Metadata"));

    const diagGrid = el("div", "diag-grid");
    diagGrid.appendChild(buildDiagBox("Deal Score", fmtDealScore(hit.deal_score)));
    diagGrid.appendChild(buildDiagBox("Model P50 Fair Value", fmtExalt(hit.model_median_exalt)));
    diagGrid.appendChild(buildDiagBox("Expected Profit (P50)", fmtSignedExalt(hit.expected_profit_exalt)));
    diagGrid.appendChild(buildDiagBox("Gold Fee", fmtInt(hit.fee_gold)));
    diagGrid.appendChild(buildDiagBox("Ex / 10k Gold", fmtExalt(hit.exalt_per_10k_gold)));
    diagGrid.appendChild(buildDiagBox("Weighted Roll Top %", fmtTopPct(hit.weighted_roll_top_pct)));
    diagGrid.appendChild(buildDiagBox("Spread %", fmtPctFraction(hit.spread_ratio)));
    diagGrid.appendChild(buildDiagBox("SNR (σ)", fmtSigma(hit.snr_sigma)));
    diagGrid.appendChild(buildDiagBox("Bucket σ", fmtNum(hit.bucket_sigma, 3)));
    metaCol.appendChild(diagGrid);

    const bucketRow = el("div", "meta-row");
    bucketRow.appendChild(el("span", "meta-label", "Bucket Key"));
    const bucketVal = el("div", "meta-val");
    bucketVal.appendChild(el("span", "chip mono", hit.bucket_key || "—"));
    if (hit.bucket_fallback) {
      bucketVal.appendChild(el("span", "badge badge-warn", "Fallback bucket"));
    }
    if (hit.pareto_soft) {
      bucketVal.appendChild(el("span", "badge badge-warn", "Soft Pareto"));
    }
    if (hit.pareto_outlier_trimmed) {
      bucketVal.appendChild(el("span", "badge badge-info", "Outlier Trimmed"));
    }
    if (hit.new_market_high_roll) {
      bucketVal.appendChild(el("span", "badge badge-high-roll", "New Market High Roll"));
    }
    bucketRow.appendChild(bucketVal);
    metaCol.appendChild(bucketRow);

    const statusRow = el("div", "meta-row");
    statusRow.appendChild(el("span", "meta-label", "Listing & Alert"));
    const statusVal = el("div", "meta-val");
    statusVal.appendChild(el("span", "chip mono", "id: " + (hit.listing_id || "—")));
    const rawSource = String(hit.source || "live");
    const sourceClass =
      rawSource === "passive"
        ? "badge-source-passive"
        : rawSource === "bootstrap"
          ? "badge-source-bootstrap"
          : "badge-source-live";
    statusVal.appendChild(el("span", "badge " + sourceClass, "Source: " + rawSource));
    statusVal.appendChild(
      el(
        "span",
        "badge " + (hit.fx_status === "ok" ? "badge-dual" : "badge-warn"),
        "fx: " + (hit.fx_status || "unknown")
      )
    );
    statusVal.appendChild(
      el(
        "span",
        "badge " + (hit.alert_dispatched ? "badge-tier-1" : "badge-neutral"),
        hit.alert_dispatched ? "Alert Sent" : "No Alert"
      )
    );
    statusRow.appendChild(statusVal);
    metaCol.appendChild(statusRow);

    const compRow = el("div", "meta-row");
    compRow.appendChild(el("span", "meta-label", "Comparable IDs"));
    const comps = Array.isArray(hit.comparable_ids) ? hit.comparable_ids : [];
    if (comps.length === 0) {
      compRow.appendChild(el("span", "item-base", "None"));
    } else {
      const chips = el("div", "chip-list");
      comps.forEach(function (cid) {
        chips.appendChild(el("span", "chip mono", cid));
      });
      compRow.appendChild(chips);
    }
    metaCol.appendChild(compRow);

    const wl = state.watchlistById.get(hit.search_id);
    const safeUrl = wl ? safeHttpUrl(wl.search_url) : null;
    if (safeUrl) {
      const linkRow = el("div", "meta-row");
      const link = el("a", "trade-link", "Open PoE2 Trade Search ↗");
      link.href = safeUrl;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      linkRow.appendChild(link);
      metaCol.appendChild(linkRow);
    }

    panel.appendChild(metaCol);
    td.appendChild(panel);
    tr.appendChild(td);
    return tr;
  }

  function renderFeed() {
    const tbody = document.getElementById("feed-tbody");
    const countEl = document.getElementById("feed-count");
    const filtered = state.events.filter(eventMatchesFilter);

    countEl.textContent = filtered.length + (filtered.length === 1 ? " hit" : " hits");

    while (tbody.firstChild) {
      tbody.removeChild(tbody.firstChild);
    }

    if (filtered.length === 0) {
      const emptyTr = el("tr", "empty-row");
      const emptyTd = el("td", "", "No hits match the current filter.");
      emptyTd.colSpan = 11;
      emptyTr.appendChild(emptyTd);
      tbody.appendChild(emptyTr);
      return;
    }

    filtered.forEach(function (hit) {
      const key = hitKey(hit);
      const tier = Math.max(0, Math.min(3, Number(hit.tier) || 0));
      const isExpanded = state.expandedKeys.has(key);

      const tr = el("tr", `hit-row tier-${tier}${isExpanded ? " expanded" : ""}`);
      tr.addEventListener("click", function () {
        if (state.expandedKeys.has(key)) {
          state.expandedKeys.delete(key);
        } else {
          state.expandedKeys.add(key);
        }
        renderFeed();
      });

      // Time
      tr.appendChild(el("td", "mono", fmtTimeShort(hit.received_at)));

      // Item + Base
      const itemTd = el("td");
      const itemCell = el("div", "item-cell");
      const nameLine = el("div", "item-name-line");
      nameLine.appendChild(el("span", "item-name", hit.item_name || "Unknown Item"));
      if (typeof hit.deal_score === "number" && Number.isFinite(hit.deal_score)) {
        const dsBadge = el(
          "span",
          "badge mono " + dealScoreBadgeClass(hit.deal_score),
          fmtDealScore(hit.deal_score)
        );
        dsBadge.title = "Deal Score";
        nameLine.appendChild(dsBadge);
      }
      if (hit.new_market_high_roll) {
        nameLine.appendChild(el("span", "badge badge-high-roll", "NEW HIGH"));
      }
      if (hit.fx_status && hit.fx_status !== "ok") {
        nameLine.appendChild(el("span", "badge badge-warn", hit.fx_status));
      }
      itemCell.appendChild(nameLine);
      itemCell.appendChild(el("span", "item-base", hit.base_type || ""));
      itemTd.appendChild(itemCell);
      tr.appendChild(itemTd);

      // Listed (raw + ex)
      const listedTd = el("td", "num");
      listedTd.appendChild(el("div", "listed-raw mono", hit.listed_raw || "—"));
      listedTd.appendChild(el("div", "listed-ex mono", fmtExalt(hit.listed_exalt)));
      tr.appendChild(listedTd);

      // Floors
      tr.appendChild(el("td", "num mono", fmtExalt(hit.pareto_floor_exalt)));
      tr.appendChild(el("td", "num mono", fmtExalt(hit.model_floor_exalt)));
      tr.appendChild(el("td", "num mono", fmtExalt(hit.effective_floor_exalt)));

      // Discount %
      const discClass =
        typeof hit.discount_pct === "number"
          ? hit.discount_pct > 0
            ? "num mono discount-pos"
            : hit.discount_pct < 0
              ? "num mono discount-neg"
              : "num mono"
          : "num mono";
      tr.appendChild(el("td", discClass, fmtPctFraction(hit.discount_pct)));

      // Savings
      const savText =
        typeof hit.abs_savings_exalt === "number" && Number.isFinite(hit.abs_savings_exalt)
          ? (hit.abs_savings_exalt > 0 ? "+" : "") + hit.abs_savings_exalt.toFixed(1) + " ex"
          : "—";
      tr.appendChild(el("td", "num mono", savText));

      // Roll Top %
      const rollText =
        typeof hit.roll_top_pct === "number" && Number.isFinite(hit.roll_top_pct)
          ? "Top " + hit.roll_top_pct.toFixed(1) + "%"
          : "—";
      tr.appendChild(el("td", "num mono", rollText));

      // Mode badge
      const modeTd = el("td");
      const mode = hit.mode || "pareto_only";
      modeTd.appendChild(
        el("span", "badge " + (mode === "dual" ? "badge-dual" : "badge-pareto"), mode)
      );
      tr.appendChild(modeTd);

      // Tier badge
      const tierTd = el("td");
      tierTd.appendChild(el("span", "badge badge-tier-" + tier, "T" + tier));
      tr.appendChild(tierTd);

      tbody.appendChild(tr);

      if (isExpanded) {
        tbody.appendChild(buildDetailRow(hit));
      }
    });
  }

  function pruneExpandedKeys() {
    const validKeys = new Set();
    state.events.forEach(function (item) {
      validKeys.add(hitKey(item));
    });
    state.expandedKeys.forEach(function (k) {
      if (!validKeys.has(k)) {
        state.expandedKeys.delete(k);
      }
    });
  }

  function upsertEvent(hit) {
    if (!hit || typeof hit !== "object") {
      return;
    }
    const key = hitKey(hit);
    const existingIdx = state.events.findIndex(function (item) {
      return hitKey(item) === key;
    });
    if (existingIdx >= 0) {
      state.events.splice(existingIdx, 1);
    }
    state.events.unshift(hit);
    if (state.events.length > MAX_FEED_EVENTS) {
      state.events.length = MAX_FEED_EVENTS;
    }
    pruneExpandedKeys();
    renderFeed();
  }

  async function loadEvents() {
    const params = new URLSearchParams();
    if (state.filterSearchId) {
      params.set("search_id", state.filterSearchId);
    }
    params.set("min_tier", String(state.filterMinTier));
    params.set("limit", "100");
    try {
      const data = await apiJson("/api/events?" + params.toString());
      state.events = Array.isArray(data) ? data : [];
      pruneExpandedKeys();
      renderFeed();
    } catch (err) {
      showToast("Failed to load events: " + err.message, "err");
    }
  }

  /* SSE Stream */
  function scheduleReconnect() {
    if (state.reconnectTimer !== null) {
      return;
    }
    state.reconnectAttempt += 1;
    const delayMs = Math.min(10000, 1000 * Math.pow(1.6, Math.min(state.reconnectAttempt, 5)));
    setConnectionState("connecting", "Reconnecting...");
    state.reconnectTimer = window.setTimeout(function () {
      state.reconnectTimer = null;
      connectStream();
    }, delayMs);
  }

  function connectStream() {
    if (state.sse) {
      try {
        state.sse.close();
      } catch (_err) {
        // ignore close errors
      }
      state.sse = null;
    }

    setConnectionState("connecting", "Connecting");
    let source;
    try {
      source = new EventSource("/api/events/stream");
    } catch (_err) {
      scheduleReconnect();
      return;
    }
    state.sse = source;

    source.onopen = function () {
      state.reconnectAttempt = 0;
      setConnectionState("live", "Live");
    };

    source.addEventListener("live_hit", function (ev) {
      try {
        const hit = JSON.parse(ev.data);
        upsertEvent(hit);
        maybeTriggerBrowserAlert(hit);
      } catch (err) {
        console.warn("Invalid live_hit payload:", err);
      }
    });

    source.addEventListener("bootstrap_done", function () {
      loadWatchlists();
      loadEvents();
    });

    source.addEventListener("fx_updated", function (ev) {
      try {
        const snap = JSON.parse(ev.data);
        renderFx(snap);
      } catch (err) {
        console.warn("Invalid fx_updated payload:", err);
      }
    });

    source.onerror = function () {
      if (state.sse) {
        try {
          state.sse.close();
        } catch (_err) {
          // ignore
        }
        state.sse = null;
      }
      scheduleReconnect();
    };
  }

  function bindControls() {
    document.getElementById("btn-refresh-fx").addEventListener("click", refreshFx);
    document.getElementById("btn-test-t1").addEventListener("click", function () {
      testAlert(1);
    });
    document.getElementById("btn-test-t2").addEventListener("click", function () {
      testAlert(2);
    });
    document.getElementById("btn-test-t3").addEventListener("click", function () {
      testAlert(3);
    });
    document.getElementById("btn-mute").addEventListener("click", toggleMute);
    document.getElementById("btn-reload-watchlists").addEventListener("click", loadWatchlists);

    const browserAlertsChk = document.getElementById("chk-browser-alerts");
    if (browserAlertsChk) {
      browserAlertsChk.checked = state.browserAlerts;
      browserAlertsChk.addEventListener("change", function (ev) {
        const enabled = Boolean(ev.target.checked);
        state.browserAlerts = enabled;
        saveBrowserAlertsPref(enabled);
        if (enabled && typeof window.Notification !== "undefined" && window.Notification.permission === "default") {
          try {
            window.Notification.requestPermission().catch(function () {});
          } catch (_err) {
            // ignore permission request errors
          }
        }
        showToast(enabled ? "Browser alerts enabled" : "Browser alerts disabled", "ok");
      });
    }

    document.getElementById("filter-watchlist").addEventListener("change", function (ev) {
      state.filterSearchId = ev.target.value || "";
      loadEvents();
    });

    const tierGroup = document.getElementById("filter-tier-group");
    tierGroup.addEventListener("click", function (ev) {
      const btn = ev.target.closest(".seg-btn");
      if (!btn) {
        return;
      }
      const nextTier = Number(btn.getAttribute("data-min-tier") || "0");
      state.filterMinTier = Number.isFinite(nextTier) ? nextTier : 0;
      tierGroup.querySelectorAll(".seg-btn").forEach(function (node) {
        node.classList.toggle("active", node === btn);
      });
      loadEvents();
    });
  }

  async function init() {
    bindControls();
    await Promise.all([loadFx(), loadAlertStatus(), loadWatchlists(), loadEvents()]);
    connectStream();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
