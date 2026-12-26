import { showToast } from "./api.js";
import { initDiagnostics, loadDiagnostics } from "./diagnostics.js";
import { loadEvents, syncLeagueFilterOptions } from "./feed.js";
import { loadAlertStatus, loadFx, refreshFx, testAlert, toggleMute } from "./fx_audio.js";
import { initImportModal, openImportModal } from "./import_modal.js";
import { initItemPicker, openItemPicker } from "./item_picker.js";
import { refreshMarketData } from "./market_prior.js";
import { connectStream } from "./sse.js";
import { saveBrowserAlertsPref, state } from "./state.js";
import { initSuggestions, loadSuggestions } from "./suggestions.js";
import { loadWatchlists } from "./watchlists.js";

const VIEWS = [
  ["monitor", "tab-monitor", "view-monitor"],
  ["suggestions", "tab-suggestions", "view-suggestions"],
  ["diagnostics", "tab-diagnostics", "view-diagnostics"],
];

export function switchView(viewName) {
  const activeView = VIEWS.some(([name]) => name === viewName) ? viewName : "monitor";
  VIEWS.forEach(function ([name, tabId, panelId]) {
    const isActive = name === activeView;
    const tab = document.getElementById(tabId);
    const panel = document.getElementById(panelId);
    if (tab) {
      tab.classList.toggle("active", isActive);
      tab.setAttribute("aria-selected", String(isActive));
    }
    if (panel) panel.hidden = !isActive;
  });
  if (activeView === "suggestions") loadSuggestions();
  if (activeView === "diagnostics") loadDiagnostics();
}

export function bindControls() {
  const tabsBar = document.querySelector(".view-tabs");
  if (tabsBar) {
    tabsBar.addEventListener("click", function (ev) {
      const btn = ev.target.closest("[data-view]");
      if (!btn) return;
      switchView(btn.getAttribute("data-view") || "monitor");
    });
  }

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
  document.getElementById("btn-reload-watchlists").addEventListener("click", async function () {
    await loadWatchlists();
    if (syncLeagueFilterOptions()) {
      loadEvents();
    }
  });
  const refreshMarketBtn = document.getElementById("btn-refresh-market");
  if (refreshMarketBtn) refreshMarketBtn.addEventListener("click", () => refreshMarketData(refreshMarketBtn));
  const openPickerBtn = document.getElementById("btn-open-picker");
  if (openPickerBtn) openPickerBtn.addEventListener("click", openItemPicker);
  const openImportBtn = document.getElementById("btn-open-import");
  if (openImportBtn) openImportBtn.addEventListener("click", openImportModal);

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

  const leagueSelect = document.getElementById("filter-league");
  if (leagueSelect) {
    leagueSelect.addEventListener("change", function (ev) {
      state.filterLeague = ev.target.value || "";
      loadEvents();
    });
  }

  const watchlistSelect = document.getElementById("filter-watchlist");
  if (watchlistSelect) {
    watchlistSelect.addEventListener("change", function (ev) {
      const val = ev.target.value || "";
      if (val.startsWith("item:")) {
        state.filterItemName = val.slice(5);
        state.filterSearchId = "";
      } else {
        state.filterItemName = "";
        state.filterSearchId = val;
      }
      loadEvents();
    });
    if (typeof MutationObserver !== "undefined") {
      const wlObserver = new MutationObserver(function () {
        if (syncLeagueFilterOptions()) {
          loadEvents();
        }
      });
      wlObserver.observe(watchlistSelect, { childList: true });
    }
  }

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

export async function init() {
  bindControls();
  initImportModal();
  initItemPicker();
  await Promise.all([loadFx(), loadAlertStatus(), loadWatchlists(), loadEvents(), initSuggestions(), initDiagnostics()]);
  syncLeagueFilterOptions();
  connectStream();
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init);
} else {
  init();
}
