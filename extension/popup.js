(function () {
  "use strict";

  const ext = typeof browser !== "undefined" ? browser : chrome;
  const BACKEND_BASE_URL = "http://127.0.0.1:8787";

  const healthDot = document.getElementById("health-dot");
  const healthText = document.getElementById("health-text");
  const searchInfo = document.getElementById("search-info");
  const searchEmpty = document.getElementById("search-empty");
  const searchIdEl = document.getElementById("search-id");
  const searchLeagueEl = document.getElementById("search-league");
  const searchCountEl = document.getElementById("search-count");
  const labelInput = document.getElementById("label-input");
  const capInput = document.getElementById("cap-input");
  const bootstrapBtn = document.getElementById("bootstrap-btn");
  const cancelBtn = document.getElementById("cancel-btn");
  const progressCard = document.getElementById("progress-card");
  const progressState = document.getElementById("progress-state");
  const progressCounts = document.getElementById("progress-counts");
  const progressBar = document.getElementById("progress-bar");
  const statusMsg = document.getElementById("status-msg");
  const dashboardBtn = document.getElementById("dashboard-btn");

  let backendOnline = false;
  let currentTabId = null;
  let currentSearch = null;
  let currentBootstrap = null;
  let pollTimer = null;

  function isBootstrapActive(status) {
    return status === "running" || status === "waiting" || status === "uploading";
  }

  function clampCapInput() {
    const raw = Number(capInput.value);
    if (!Number.isFinite(raw)) {
      return 250;
    }
    return Math.max(10, Math.min(400, Math.floor(raw)));
  }

  function updateButtons() {
    const active = Boolean(currentBootstrap && isBootstrapActive(currentBootstrap.status));
    const canStart = backendOnline && Boolean(currentSearch && currentSearch.resultCount > 0) && !active;
    bootstrapBtn.disabled = !canStart;
    cancelBtn.disabled = !active;
  }

  function renderProgress(progress) {
    currentBootstrap = progress;
    if (!progress || progress.status === "idle") {
      progressCard.classList.remove("visible");
      updateButtons();
      return;
    }

    progressCard.classList.add("visible");
    const fetched = typeof progress.fetched === "number" ? progress.fetched : 0;
    const total = typeof progress.total === "number" ? progress.total : 0;
    const pct = total > 0 ? Math.min(100, Math.round((fetched / total) * 100)) : 0;

    progressState.textContent = progress.status.toUpperCase();
    progressCounts.textContent = `${fetched} / ${total}`;
    progressBar.style.width = `${progress.status === "completed" ? 100 : pct}%`;

    progressBar.className = "progress-bar";
    if (progress.status === "waiting") {
      progressBar.classList.add("waiting");
    } else if (progress.status === "error" || progress.status === "aborted") {
      progressBar.classList.add("error");
    }

    statusMsg.className = "status-msg";
    if (progress.status === "error" || progress.status === "aborted") {
      statusMsg.classList.add("error");
    } else if (progress.status === "completed") {
      statusMsg.classList.add("ok");
    }

    if (progress.waitMs > 0 && progress.status === "waiting") {
      const waitSec = (progress.waitMs / 1000).toFixed(1);
      statusMsg.textContent = progress.message || `Waiting ${waitSec}s (${progress.reason || "rate limit"})`;
    } else {
      statusMsg.textContent = progress.message || progress.error || "";
    }

    if (isBootstrapActive(progress.status)) {
      startPolling();
    } else {
      stopPolling();
    }
    updateButtons();
  }

  function startPolling() {
    if (pollTimer !== null) {
      return;
    }
    pollTimer = setInterval(async () => {
      try {
        const status = await ext.runtime.sendMessage({ type: "GET_BOOTSTRAP_STATUS" });
        renderProgress(status);
      } catch (_) {
        stopPolling();
      }
    }, 450);
  }

  function stopPolling() {
    if (pollTimer !== null) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  async function checkHealth() {
    try {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 2500);
      const response = await fetch(`${BACKEND_BASE_URL}/api/health`, {
        signal: controller.signal,
      });
      clearTimeout(timer);

      if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
      }

      const data = await response.json();
      backendOnline = true;
      healthDot.className = data && data.fx_stale ? "dot warn" : "dot ok";
      healthText.textContent = data && data.fx_stale ? "FX Stale" : "Connected";
    } catch (_) {
      backendOnline = false;
      healthDot.className = "dot err";
      healthText.textContent = "Offline";
    }
    updateButtons();
  }

  async function loadTabState() {
    try {
      const state = await ext.runtime.sendMessage({ type: "GET_TAB_STATE" });
      currentTabId = state && state.tabId !== undefined ? state.tabId : null;
      currentSearch = state && state.search ? state.search : null;

      if (currentSearch) {
        searchInfo.style.display = "grid";
        searchEmpty.style.display = "none";
        searchIdEl.textContent = currentSearch.searchId;
        searchIdEl.title = currentSearch.searchId;
        searchLeagueEl.textContent = currentSearch.league || "-";
        searchCountEl.textContent =
          currentSearch.total && currentSearch.total !== currentSearch.resultCount
            ? `${currentSearch.resultCount} (${currentSearch.total} total)`
            : String(currentSearch.resultCount);

        if (!labelInput.value.trim()) {
          labelInput.value = `${currentSearch.league || "PoE2"} - ${currentSearch.searchId}`;
        }
      } else {
        searchInfo.style.display = "none";
        searchEmpty.style.display = "block";
      }

      if (state && state.bootstrap) {
        renderProgress(state.bootstrap);
      }
    } catch (_) {
      searchInfo.style.display = "none";
      searchEmpty.style.display = "block";
    }
    updateButtons();
  }

  bootstrapBtn.addEventListener("click", async () => {
    if (!currentSearch) {
      return;
    }
    const maxItems = clampCapInput();
    capInput.value = String(maxItems);
    const label = labelInput.value.trim() || `${currentSearch.league || "PoE2"} - ${currentSearch.searchId}`;

    bootstrapBtn.disabled = true;
    try {
      const res = await ext.runtime.sendMessage({
        type: "START_BOOTSTRAP",
        tabId: currentTabId,
        searchId: currentSearch.searchId,
        label,
        maxItems,
      });

      if (res && !res.started) {
        renderProgress({
          status: "error",
          fetched: 0,
          total: 0,
          waitMs: 0,
          reason: "start_failed",
          message: res.error || "Could not start bootstrap.",
          error: res.error || "Could not start bootstrap.",
        });
      } else if (res && res.status) {
        renderProgress(res.status);
        startPolling();
      }
    } catch (err) {
      renderProgress({
        status: "error",
        fetched: 0,
        total: 0,
        waitMs: 0,
        reason: "error",
        message: err instanceof Error ? err.message : String(err),
        error: err instanceof Error ? err.message : String(err),
      });
    }
  });

  cancelBtn.addEventListener("click", async () => {
    cancelBtn.disabled = true;
    try {
      const res = await ext.runtime.sendMessage({ type: "CANCEL_BOOTSTRAP" });
      if (res && res.status) {
        renderProgress(res.status);
      }
    } catch (_) {}
  });

  dashboardBtn.addEventListener("click", () => {
    ext.tabs.create({ url: BACKEND_BASE_URL });
  });

  if (ext.runtime && ext.runtime.onMessage) {
    ext.runtime.onMessage.addListener((message) => {
      if (message && message.type === "BOOTSTRAP_PROGRESS" && message.progress) {
        renderProgress(message.progress);
      }
    });
  }

  window.addEventListener("unload", stopPolling);

  checkHealth();
  loadTabState();
})();
