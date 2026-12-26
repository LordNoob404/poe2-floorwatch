import { showToast } from "./api.js";
import { initDiagnostics, loadDiagnostics } from "./diagnostics.js";
import {
  flushPausedQueue,
  loadEvents,
  renderFeed,
  syncLeagueFilterOptions,
  updatePausedPill,
} from "./feed.js";
import {
  applyLayoutPrefs,
  bindFeedSorting,
  bindSidebarControls,
  syncSidebarInputsFromState,
} from "./feed_filters.js";
import { loadAlertStatus, loadFx, refreshFx, testAlert, toggleMute } from "./fx_audio.js";
import { closeGuideModal, initGuideModal, openGuideModal } from "./guide_modal.js";
import { initImportModal, openImportModal } from "./import_modal.js";
import { initItemPicker, openItemPicker } from "./item_picker.js";
import { refreshMarketData } from "./market_prior.js";
import { connectStream } from "./sse.js";
import { loadUiPrefs, saveBrowserAlertsPref, saveUiPrefs, state } from "./state.js";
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

function bindGlobalShortcuts() {
  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape") {
      closeGuideModal();
      const imp = document.getElementById("import-modal");
      if (imp && !imp.hidden) imp.hidden = true;
      const pick = document.getElementById("picker-modal");
      if (pick && !pick.hidden) pick.hidden = true;
      return;
    }
    if (ev.key === "/" && !ev.ctrlKey && !ev.metaKey && !ev.altKey) {
      const target = ev.target;
      const tag = target && target.tagName ? target.tagName.toUpperCase() : "";
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (target && target.isContentEditable)) {
        return;
      }
      const searchInput = document.getElementById("filter-search-text");
      if (searchInput) {
        ev.preventDefault();
        switchView("monitor");
        if (state.sidebarCollapsed) {
          state.sidebarCollapsed = false;
          saveUiPrefs();
          applyLayoutPrefs();
        }
        searchInput.focus();
      }
    }
  });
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
  document.getElementById("btn-test-t1").addEventListener("click", function () { testAlert(1); });
  document.getElementById("btn-test-t2").addEventListener("click", function () { testAlert(2); });
  document.getElementById("btn-test-t3").addEventListener("click", function () { testAlert(3); });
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
  const openGuideBtn = document.getElementById("btn-open-guide");
  if (openGuideBtn) openGuideBtn.addEventListener("click", openGuideModal);

  const toggleSidebarBtn = document.getElementById("btn-toggle-sidebar");
  if (toggleSidebarBtn) {
    toggleSidebarBtn.addEventListener("click", function () {
      state.sidebarCollapsed = !state.sidebarCollapsed;
      saveUiPrefs();
      applyLayoutPrefs();
    });
  }
  const densityBtn = document.getElementById("btn-density");
  if (densityBtn) {
    densityBtn.addEventListener("click", function () {
      state.compactRows = !state.compactRows;
      saveUiPrefs();
      applyLayoutPrefs();
    });
  }
  const pauseBtn = document.getElementById("btn-pause-feed");
  if (pauseBtn) {
    pauseBtn.addEventListener("click", function () {
      state.feedPaused = !state.feedPaused;
      if (!state.feedPaused) {
        flushPausedQueue();
      } else {
        updatePausedPill();
      }
    });
  }
  const pausedPill = document.getElementById("paused-pill");
  if (pausedPill) {
    pausedPill.addEventListener("click", flushPausedQueue);
  }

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

  const watchlistSelect = document.getElementById("filter-watchlist");
  if (watchlistSelect && typeof MutationObserver !== "undefined") {
    const wlObserver = new MutationObserver(function () {
      if (syncLeagueFilterOptions()) {
        loadEvents();
      }
    });
    wlObserver.observe(watchlistSelect, { childList: true });
  }

  bindSidebarControls({
    onFilterChange: function ({ reload } = {}) {
      if (reload) loadEvents();
      else renderFeed();
    },
    onLimitChange: function () {
      loadEvents();
    },
    onReset: function () {
      loadEvents();
    },
  });
  bindFeedSorting(renderFeed);
  bindGlobalShortcuts();
}

export async function init() {
  loadUiPrefs();
  applyLayoutPrefs();
  syncSidebarInputsFromState();
  updatePausedPill();
  bindControls();
  initGuideModal();
  initImportModal();
  initItemPicker();
  await Promise.allSettled([
    loadFx(),
    loadAlertStatus(),
    loadWatchlists(),
    loadEvents(),
    initSuggestions(),
    initDiagnostics(),
  ]);
  syncLeagueFilterOptions();
  syncSidebarInputsFromState();
  connectStream();
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init);
} else {
  init();
}
